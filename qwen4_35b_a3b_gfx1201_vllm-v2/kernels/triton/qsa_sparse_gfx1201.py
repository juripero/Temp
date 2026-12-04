# SPDX-License-Identifier: Apache-2.0
"""
Qwen4 Sparse Attention (QSA) & Replicated Indexer Kernels for AMD RDNA4 (gfx1201) — v2
Supports:
  - Both Full BF16 KV cache (--kv-cache-dtype auto) and NVFP4 E2M1 KV cache (--kv-cache-dtype nvfp4)
  - Dynamic num_kv_heads & GQA_RATIO:
      * TP=1 / DP=4 Attn: 16 Q heads, 2 KV heads (GQA_RATIO=8)
      * TP=2:              8 Q heads, 1 KV head  (GQA_RATIO=8)
      * TP=4 (2x KV repl): 4 Q heads, 1 KV head  (GQA_RATIO=4)
  - Both Sparse Decode and Chunked Sparse Prefill (variable query length with causal mask)
  - Replicated QSA Indexer scoring (4 Q heads, 1 shared K head, head_dim=128, BF16 or FP8 K)
  - Strict LDS cap <= 32 KB (num_warps=4, num_stages=1) for gfx1201 (64 KB hardware ceiling)
"""

from typing import Optional
import torch
import triton
import triton.language as tl


@triton.jit
def _decode_e2m1_nibbles(packed_byte, block_scale):
    """Decode 2 packed E2M1 (4-bit) values from 1 uint8 byte into two float32 values."""
    lo = packed_byte & 0x0F
    hi = (packed_byte >> 4) & 0x0F

    lo_sign = tl.where((lo & 0x08) != 0, -1.0, 1.0)
    lo_mag = lo & 0x07
    lo_val = tl.where(lo_mag == 0, 0.0,
             tl.where(lo_mag == 1, 0.5,
             tl.where(lo_mag == 2, 1.0,
             tl.where(lo_mag == 3, 1.5,
             tl.where(lo_mag == 4, 2.0,
             tl.where(lo_mag == 5, 3.0,
             tl.where(lo_mag == 6, 4.0, 6.0)))))))

    hi_sign = tl.where((hi & 0x08) != 0, -1.0, 1.0)
    hi_mag = hi & 0x07
    hi_val = tl.where(hi_mag == 0, 0.0,
             tl.where(hi_mag == 1, 0.5,
             tl.where(hi_mag == 2, 1.0,
             tl.where(hi_mag == 3, 1.5,
             tl.where(hi_mag == 4, 2.0,
             tl.where(hi_mag == 5, 3.0,
             tl.where(hi_mag == 6, 4.0, 6.0)))))))

    return lo_sign * lo_val * block_scale, hi_sign * hi_val * block_scale


@triton.jit
def qwen4_qsa_sparse_bf16_gfx1201_kernel(
    Q_ptr,              # [num_tokens, num_q_heads_local, head_dim (256)] bf16
    K_cache_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim (256)] bf16
    V_cache_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim (256)] bf16
    Sparse_idx_ptr,     # [num_tokens, max_selected_blocks (512)] int32 (physical block ids)
    Block_pos_ptr,      # [num_tokens, max_selected_blocks (512)] int32 (starting logical token pos of block)
    Query_pos_ptr,      # [num_tokens] int32 (logical token position for causal masking)
    Num_sel_blocks_ptr, # [num_tokens] int32
    Out_ptr,            # [num_tokens, num_q_heads_local, head_dim (256)] bf16
    sm_scale,
    stride_q_tok, stride_q_head,
    stride_k_blk, stride_k_tok, stride_k_head,
    stride_idx_tok,
    stride_o_tok, stride_o_head,
    HEAD_DIM: tl.constexpr,        # 256
    BLOCK_SIZE: tl.constexpr,      # 4 (Qwen4 QSA group size = 4 tokens/block)
    GQA_RATIO: tl.constexpr,       # 4 (TP=4 w/ KV repl) or 8 (TP=1/2, DP=4)
    MAX_BLOCKS: tl.constexpr,      # 512
    CAUSAL: tl.constexpr,
):
    tok_id = tl.program_id(0)
    kv_head_id = tl.program_id(1)

    num_blocks = tl.load(Num_sel_blocks_ptr + tok_id)
    q_pos = tl.load(Query_pos_ptr + tok_id)

    q_head_offsets = kv_head_id * GQA_RATIO + tl.arange(0, GQA_RATIO)
    d_offsets = tl.arange(0, HEAD_DIM)

    q_ptr = Q_ptr + tok_id * stride_q_tok + q_head_offsets[:, None] * stride_q_head + d_offsets[None, :]
    q = tl.load(q_ptr).to(tl.float32)  # [GQA_RATIO, 256]

    m_i = tl.full([GQA_RATIO], float("-inf"), dtype=tl.float32)
    l_i = tl.zeros([GQA_RATIO], dtype=tl.float32)
    acc = tl.zeros([GQA_RATIO, HEAD_DIM], dtype=tl.float32)

    for b_step in range(0, MAX_BLOCKS):
        if b_step < num_blocks:
            phys_block = tl.load(Sparse_idx_ptr + tok_id * stride_idx_tok + b_step)
            blk_pos_base = tl.load(Block_pos_ptr + tok_id * stride_idx_tok + b_step)
            if phys_block >= 0:
                for tok_in_blk in range(0, BLOCK_SIZE):
                    k_pos = blk_pos_base + tok_in_blk
                    valid_tok = (not CAUSAL) or (k_pos <= q_pos)
                    if valid_tok:
                        k_ptr = (K_cache_ptr + phys_block * stride_k_blk +
                                 tok_in_blk * stride_k_tok + kv_head_id * stride_k_head + d_offsets)
                        v_ptr = (V_cache_ptr + phys_block * stride_k_blk +
                                 tok_in_blk * stride_k_tok + kv_head_id * stride_k_head + d_offsets)

                        k_vec = tl.load(k_ptr).to(tl.float32)
                        v_vec = tl.load(v_ptr).to(tl.float32)

                        qk = tl.sum(q * k_vec[None, :], axis=1) * sm_scale
                        m_new = tl.maximum(m_i, qk)
                        alpha = tl.exp(m_i - m_new)
                        p = tl.exp(qk - m_new)

                        acc = acc * alpha[:, None] + p[:, None] * v_vec[None, :]
                        l_i = l_i * alpha + p
                        m_i = m_new

    inv_l = 1.0 / tl.maximum(l_i, 1e-6)
    out = (acc * inv_l[:, None]).to(tl.bfloat16)
    o_ptr = Out_ptr + tok_id * stride_o_tok + q_head_offsets[:, None] * stride_o_head + d_offsets[None, :]
    tl.store(o_ptr, out)


@triton.jit
def qwen4_qsa_sparse_nvfp4_gfx1201_kernel(
    Q_ptr,              # [num_tokens, num_q_heads_local, head_dim (256)] bf16
    K_cache_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim // 2 (128)] uint8
    V_cache_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim // 2 (128)] uint8
    K_scale_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim // 16 (16)] fp16
    V_scale_ptr,        # [num_blocks, block_size (4), num_kv_heads_local, head_dim // 16 (16)] fp16
    Sparse_idx_ptr,     # [num_tokens, max_selected_blocks (512)] int32
    Block_pos_ptr,      # [num_tokens, max_selected_blocks (512)] int32
    Query_pos_ptr,      # [num_tokens] int32
    Num_sel_blocks_ptr, # [num_tokens] int32
    Out_ptr,            # [num_tokens, num_q_heads_local, head_dim (256)] bf16
    sm_scale,
    stride_q_tok, stride_q_head,
    stride_k_blk, stride_k_tok, stride_k_head,
    stride_s_blk, stride_s_tok, stride_s_head,
    stride_idx_tok,
    stride_o_tok, stride_o_head,
    HEAD_DIM: tl.constexpr,        # 256
    HALF_HEAD_DIM: tl.constexpr,   # 128
    BLOCK_SIZE: tl.constexpr,      # 4
    GQA_RATIO: tl.constexpr,       # 4 or 8
    MAX_BLOCKS: tl.constexpr,      # 512
    CAUSAL: tl.constexpr,
):
    tok_id = tl.program_id(0)
    kv_head_id = tl.program_id(1)

    num_blocks = tl.load(Num_sel_blocks_ptr + tok_id)
    q_pos = tl.load(Query_pos_ptr + tok_id)

    q_head_offsets = kv_head_id * GQA_RATIO + tl.arange(0, GQA_RATIO)
    d_even = tl.arange(0, HALF_HEAD_DIM) * 2
    d_odd = d_even + 1

    q_base = Q_ptr + tok_id * stride_q_tok + q_head_offsets[:, None] * stride_q_head
    q_even = tl.load(q_base + d_even[None, :]).to(tl.float32)
    q_odd = tl.load(q_base + d_odd[None, :]).to(tl.float32)

    m_i = tl.full([GQA_RATIO], float("-inf"), dtype=tl.float32)
    l_i = tl.zeros([GQA_RATIO], dtype=tl.float32)
    acc_even = tl.zeros([GQA_RATIO, HALF_HEAD_DIM], dtype=tl.float32)
    acc_odd = tl.zeros([GQA_RATIO, HALF_HEAD_DIM], dtype=tl.float32)

    half_d_idx = tl.arange(0, HALF_HEAD_DIM)
    scale_grp_idx = half_d_idx // 8

    for b_step in range(0, MAX_BLOCKS):
        if b_step < num_blocks:
            phys_block = tl.load(Sparse_idx_ptr + tok_id * stride_idx_tok + b_step)
            blk_pos_base = tl.load(Block_pos_ptr + tok_id * stride_idx_tok + b_step)
            if phys_block >= 0:
                for tok_in_blk in range(0, BLOCK_SIZE):
                    k_pos = blk_pos_base + tok_in_blk
                    valid_tok = (not CAUSAL) or (k_pos <= q_pos)
                    if valid_tok:
                        k_s_ptr = (K_scale_ptr + phys_block * stride_s_blk +
                                   tok_in_blk * stride_s_tok + kv_head_id * stride_s_head + scale_grp_idx)
                        k_scale = tl.load(k_s_ptr).to(tl.float32)
                        k_b_ptr = (K_cache_ptr + phys_block * stride_k_blk +
                                   tok_in_blk * stride_k_tok + kv_head_id * stride_k_head + half_d_idx)
                        k_even, k_odd = _decode_e2m1_nibbles(tl.load(k_b_ptr), k_scale)

                        qk = (tl.sum(q_even * k_even[None, :], axis=1) +
                              tl.sum(q_odd * k_odd[None, :], axis=1)) * sm_scale

                        m_new = tl.maximum(m_i, qk)
                        alpha = tl.exp(m_i - m_new)
                        p = tl.exp(qk - m_new)

                        v_s_ptr = (V_scale_ptr + phys_block * stride_s_blk +
                                   tok_in_blk * stride_s_tok + kv_head_id * stride_s_head + scale_grp_idx)
                        v_scale = tl.load(v_s_ptr).to(tl.float32)
                        v_b_ptr = (V_cache_ptr + phys_block * stride_k_blk +
                                   tok_in_blk * stride_k_tok + kv_head_id * stride_k_head + half_d_idx)
                        v_even, v_odd = _decode_e2m1_nibbles(tl.load(v_b_ptr), v_scale)

                        acc_even = acc_even * alpha[:, None] + p[:, None] * v_even[None, :]
                        acc_odd = acc_odd * alpha[:, None] + p[:, None] * v_odd[None, :]
                        l_i = l_i * alpha + p
                        m_i = m_new

    inv_l = 1.0 / tl.maximum(l_i, 1e-6)
    o_base = Out_ptr + tok_id * stride_o_tok + q_head_offsets[:, None] * stride_o_head
    tl.store(o_base + d_even[None, :], (acc_even * inv_l[:, None]).to(tl.bfloat16))
    tl.store(o_base + d_odd[None, :], (acc_odd * inv_l[:, None]).to(tl.bfloat16))


@triton.jit
def qwen4_qsa_indexer_score_gfx1201_kernel(
    Q_idx_ptr,          # [num_tokens, 4, 128] bf16 (replicated across ranks in TP=4)
    K_idx_cache_ptr,    # [num_blocks, 4, 128] bf16 or fp8
    Block_table_ptr,    # [num_tokens, max_num_blocks] int32
    Num_blocks_ptr,     # [num_tokens] int32
    Scores_out_ptr,     # [num_tokens, max_num_blocks] fp32
    stride_q_tok, stride_q_head,
    stride_k_blk, stride_k_tok,
    stride_bt_tok,
    stride_sc_tok,
    D_IDX: tl.constexpr,        # 128
    BLOCK_SIZE: tl.constexpr,   # 4
    NUM_Q_IDX: tl.constexpr,    # 4
):
    """
    Computes block-level ReLU-pooled QSA Indexer importance scores for each physical KV block.
    Executed identically on every GPU under TP=4 (26 MB replicated weights) -> zero cross-rank sync.
    """
    tok_id = tl.program_id(0)
    blk_logical = tl.program_id(1)

    num_blks = tl.load(Num_blocks_ptr + tok_id)
    if blk_logical >= num_blks:
        tl.store(Scores_out_ptr + tok_id * stride_sc_tok + blk_logical, float("-inf"))
        return

    phys_blk = tl.load(Block_table_ptr + tok_id * stride_bt_tok + blk_logical)
    d = tl.arange(0, D_IDX)
    qh = tl.arange(0, NUM_Q_IDX)

    q_idx = tl.load(
        Q_idx_ptr + tok_id * stride_q_tok + qh[:, None] * stride_q_head + d[None, :]
    ).to(tl.float32)  # [4, 128]

    blk_score = 0.0
    for t in range(0, BLOCK_SIZE):
        k_vec = tl.load(
            K_idx_cache_ptr + phys_blk * stride_k_blk + t * stride_k_tok + d
        ).to(tl.float32)  # [128]
        # Sum ReLU(q_h . k_t) across the 4 indexer Q heads
        dots = tl.sum(q_idx * k_vec[None, :], axis=1)
        relu_dots = tl.maximum(dots, 0.0)
        blk_score += tl.sum(relu_dots, axis=0)

    tl.store(Scores_out_ptr + tok_id * stride_sc_tok + blk_logical, blk_score)


def qwen4_qsa_indexer_topk_gfx1201(
    q_indexer: torch.Tensor,
    k_indexer_cache: torch.Tensor,
    block_table: torch.Tensor,
    num_blocks_per_tok: torch.Tensor,
    top_k_blocks: int = 512,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """
    Runs replicated QSA Indexer scoring + deterministic top-k block selection on gfx1201.
    Returns (selected_phys_blocks, selected_block_start_pos, num_selected_blocks).
    """
    num_tokens = q_indexer.shape[0]
    max_num_blocks = block_table.shape[1]
    scores = torch.empty((num_tokens, max_num_blocks), dtype=torch.float32, device=q_indexer.device)

    grid = (num_tokens, max_num_blocks)
    qwen4_qsa_indexer_score_gfx1201_kernel[grid](
        q_indexer, k_indexer_cache, block_table, num_blocks_per_tok, scores,
        q_indexer.stride(0), q_indexer.stride(1),
        k_indexer_cache.stride(0), k_indexer_cache.stride(1),
        block_table.stride(0),
        scores.stride(0),
        D_IDX=128,
        BLOCK_SIZE=4,
        NUM_Q_IDX=4,
        num_warps=4,
        num_stages=1,
    )

    k_eff = min(top_k_blocks, max_num_blocks)
    _, topk_logical = torch.topk(scores, k=k_eff, dim=-1, largest=True, sorted=True)
    # Pad to top_k_blocks if sequence is shorter than 512 blocks
    if k_eff < top_k_blocks:
        pad = torch.full((num_tokens, top_k_blocks - k_eff), -1, dtype=torch.int32, device=q_indexer.device)
        sel_phys = torch.cat([torch.gather(block_table, 1, topk_logical).to(torch.int32), pad], dim=1)
        sel_pos = torch.cat([(topk_logical * 4).to(torch.int32), pad], dim=1)
    else:
        sel_phys = torch.gather(block_table, 1, topk_logical).to(torch.int32)
        sel_pos = (topk_logical * 4).to(torch.int32)

    num_sel = torch.clamp(num_blocks_per_tok, max=top_k_blocks).to(torch.int32)
    return sel_phys, sel_pos, num_sel


def qwen4_qsa_sparse_attention_gfx1201(
    query: torch.Tensor,
    k_cache: torch.Tensor,
    v_cache: torch.Tensor,
    sparse_block_indices: torch.Tensor,
    num_selected_blocks: torch.Tensor,
    block_start_positions: Optional[torch.Tensor] = None,
    query_positions: Optional[torch.Tensor] = None,
    k_scales: Optional[torch.Tensor] = None,
    v_scales: Optional[torch.Tensor] = None,
    sm_scale: float = 1.0 / 16.0,
    causal: bool = True,
) -> torch.Tensor:
    """
    Unified dtype-aware & topology-aware QSA entrypoint for gfx1201:
      - Automatically dispatches BF16 KV cache vs NVFP4 (uint8 E2M1) KV cache
      - Automatically derives num_kv_heads_local and GQA_RATIO (supports TP=1, TP=2, TP=4 w/ KV repl, DP=4)
      - Supports both sparse decode (num_tokens == batch_size) and chunked prefill
    """
    num_tokens, num_q_heads_local, head_dim = query.shape
    assert head_dim == 256, f"Expected QSA head_dim=256, got {head_dim}"

    num_kv_heads_local = k_cache.shape[2]
    assert num_q_heads_local % num_kv_heads_local == 0, (
        f"num_q_heads_local ({num_q_heads_local}) must be divisible by num_kv_heads_local ({num_kv_heads_local})"
    )
    gqa_ratio = num_q_heads_local // num_kv_heads_local
    assert gqa_ratio in (4, 8), f"Unsupported QSA GQA_RATIO={gqa_ratio}; expected 4 (TP=4 KV repl) or 8 (TP=1/2, DP=4)"

    if block_start_positions is None:
        # Pure decode fast-path: disable causal masking when all cached blocks precede query
        causal = False
        block_start_positions = torch.zeros_like(sparse_block_indices)
    if query_positions is None:
        query_positions = torch.full((num_tokens,), 1 << 30, dtype=torch.int32, device=query.device)

    out = torch.empty_like(query)
    grid = (num_tokens, num_kv_heads_local)
    max_blocks = sparse_block_indices.shape[1]

    if k_cache.dtype == torch.bfloat16:
        qwen4_qsa_sparse_bf16_gfx1201_kernel[grid](
            query, k_cache, v_cache,
            sparse_block_indices, block_start_positions, query_positions, num_selected_blocks,
            out, sm_scale,
            query.stride(0), query.stride(1),
            k_cache.stride(0), k_cache.stride(1), k_cache.stride(2),
            sparse_block_indices.stride(0),
            out.stride(0), out.stride(1),
            HEAD_DIM=256,
            BLOCK_SIZE=4,
            GQA_RATIO=gqa_ratio,
            MAX_BLOCKS=max_blocks,
            CAUSAL=causal,
            num_warps=4,
            num_stages=1,
        )
    elif k_cache.dtype == torch.uint8:
        assert k_scales is not None and v_scales is not None, "NVFP4 KV cache requires k_scales and v_scales"
        qwen4_qsa_sparse_nvfp4_gfx1201_kernel[grid](
            query, k_cache, v_cache, k_scales, v_scales,
            sparse_block_indices, block_start_positions, query_positions, num_selected_blocks,
            out, sm_scale,
            query.stride(0), query.stride(1),
            k_cache.stride(0), k_cache.stride(1), k_cache.stride(2),
            k_scales.stride(0), k_scales.stride(1), k_scales.stride(2),
            sparse_block_indices.stride(0),
            out.stride(0), out.stride(1),
            HEAD_DIM=256,
            HALF_HEAD_DIM=128,
            BLOCK_SIZE=4,
            GQA_RATIO=gqa_ratio,
            MAX_BLOCKS=max_blocks,
            CAUSAL=causal,
            num_warps=4,
            num_stages=1,
        )
    else:
        raise ValueError(f"Unsupported QSA KV cache dtype on gfx1201: {k_cache.dtype}")

    return out
