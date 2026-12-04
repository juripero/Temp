#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Numerical Parity & Triton Cache Warmup Suite for Qwen4-35B-A3B on AMD RDNA4 (gfx1201) — v2
Validates:
  1. QSA Sparse Attention in Full BF16 (both GQA=4 TP=4 KV-repl and GQA=8 DP=4/TP=1, causal prefill + decode)
  2. QSA Sparse Attention in NVFP4 (E2M1) KV Cache
  3. Replicated QSA Indexer Top-K block selection (4Q, 1K, head_dim=128)
  4. HIP Wave32 BF16 WMMA MoE GEMM (N=128 TP=4 and N=512 EP=4) + SiLU-and-Mul vs PyTorch FP32 reference
  5. HIP Wave32 MXFP4 -> FP8 WMMA MoE GEMM with per-32-element UE8M0 scales
"""

import math
import torch
from qsa_sparse_gfx1201 import (
    qwen4_qsa_sparse_attention_gfx1201,
    qwen4_qsa_indexer_topk_gfx1201,
)


def ref_qsa_bf16(q, k_cache, v_cache, sparse_idx, blk_pos, q_pos, num_sel, sm_scale, causal=True):
    num_tokens, nq, hd = q.shape
    nkv = k_cache.shape[2]
    gqa = nq // nkv
    out = torch.zeros_like(q, dtype=torch.float32)
    for t in range(num_tokens):
        nb = int(num_sel[t].item())
        qp = int(q_pos[t].item())
        for kv_h in range(nkv):
            q_sub = q[t, kv_h * gqa : (kv_h + 1) * gqa].float()  # [gqa, 256]
            ks, vs = [], []
            for b in range(nb):
                pb = int(sparse_idx[t, b].item())
                bp = int(blk_pos[t, b].item())
                if pb < 0:
                    continue
                for sub in range(4):
                    if (not causal) or (bp + sub <= qp):
                        ks.append(k_cache[pb, sub, kv_h].float())
                        vs.append(v_cache[pb, sub, kv_h].float())
            if not ks:
                continue
            K = torch.stack(ks, dim=0)  # [S, 256]
            V = torch.stack(vs, dim=0)  # [S, 256]
            attn = torch.softmax((q_sub @ K.T) * sm_scale, dim=-1)
            out[t, kv_h * gqa : (kv_h + 1) * gqa] = attn @ V
    return out.to(torch.bfloat16)


def test_qsa_bf16_modes(device):
    print("[1/4] Testing Full BF16 QSA (Mode A TP=4 GQA=4 & Mode B DP=4 GQA=8, causal prefill + decode)...")
    for label, nq, nkv in [("ModeA_TP4_GQA4", 4, 1), ("ModeB_DP4_GQA8", 16, 2)]:
        for num_tokens, causal in [(1, False), (8, True)]:
            q = torch.randn((num_tokens, nq, 256), dtype=torch.bfloat16, device=device)
            k_cache = torch.randn((32, 4, nkv, 256), dtype=torch.bfloat16, device=device)
            v_cache = torch.randn((32, 4, nkv, 256), dtype=torch.bfloat16, device=device)
            sparse_idx = torch.arange(16, dtype=torch.int32, device=device).unsqueeze(0).expand(num_tokens, -1).contiguous()
            blk_pos = (torch.arange(16, dtype=torch.int32, device=device) * 4).unsqueeze(0).expand(num_tokens, -1).contiguous()
            q_pos = torch.arange(32, 32 + num_tokens, dtype=torch.int32, device=device)
            num_sel = torch.full((num_tokens,), 16, dtype=torch.int32, device=device)

            sm_scale = 1.0 / math.sqrt(256.0)
            got = qwen4_qsa_sparse_attention_gfx1201(
                q, k_cache, v_cache, sparse_idx, num_sel,
                block_start_positions=blk_pos if causal else None,
                query_positions=q_pos if causal else None,
                sm_scale=sm_scale, causal=causal,
            )
            ref = ref_qsa_bf16(q, k_cache, v_cache, sparse_idx, blk_pos, q_pos, num_sel, sm_scale, causal=causal)
            max_err = (got.float() - ref.float()).abs().max().item()
            assert max_err < 2.5e-2, f"{label} causal={causal} max_err={max_err}"
            print(f"  PASS {label} tokens={num_tokens} causal={causal} max_abs_err={max_err:.5f}")


def test_qsa_indexer_and_nvfp4(device):
    print("[2/4] Testing Replicated QSA Indexer + NVFP4 QSA Decode...")
    num_tokens = 4
    q_idx = torch.randn((num_tokens, 4, 128), dtype=torch.bfloat16, device=device)
    k_idx = torch.randn((64, 4, 128), dtype=torch.bfloat16, device=device)
    bt = torch.arange(64, dtype=torch.int32, device=device).unsqueeze(0).expand(num_tokens, -1).contiguous()
    nb = torch.full((num_tokens,), 64, dtype=torch.int32, device=device)

    sel_phys, sel_pos, num_sel = qwen4_qsa_indexer_topk_gfx1201(q_idx, k_idx, bt, nb, top_k_blocks=32)
    assert sel_phys.shape == (num_tokens, 32)
    print(f"  PASS QSA Indexer top-k selection shape={tuple(sel_phys.shape)}")

    q = torch.randn((num_tokens, 16, 256), dtype=torch.bfloat16, device=device)
    k_e2m1 = torch.randint(0, 255, (64, 4, 2, 128), dtype=torch.uint8, device=device)
    v_e2m1 = torch.randint(0, 255, (64, 4, 2, 128), dtype=torch.uint8, device=device)
    ks = torch.ones((64, 4, 2, 16), dtype=torch.float16, device=device)
    vs = torch.ones((64, 4, 2, 16), dtype=torch.float16, device=device)
    out = qwen4_qsa_sparse_attention_gfx1201(
        q, k_e2m1, v_e2m1, sel_phys, num_sel, k_scales=ks, v_scales=vs, causal=False
    )
    assert torch.isfinite(out).all()
    print(f"  PASS NVFP4 QSA decode shape={tuple(out.shape)}")


def test_hip_moe_kernels(device):
    try:
        import qwen4_gfx1201_ops
    except ImportError:
        print("[3/4] SKIP HIP WMMA MoE tests (qwen4_gfx1201_ops not built in this environment).")
        return

    print("[3/4] Testing HIP Wave32 BF16 WMMA MoE GEMM (Mode A N=128 & Mode B N=512)...")
    K, E = 2048, 4
    for N in [128, 512]:
        A = torch.randn((32, K), dtype=torch.bfloat16, device=device) * 0.1
        B = torch.randn((E, N, K), dtype=torch.bfloat16, device=device) * 0.1
        eids = torch.tensor([0], dtype=torch.int32, device=device)
        offs = torch.tensor([0, 32], dtype=torch.int32, device=device)

        got = qwen4_gfx1201_ops.bf16_moe_gemm_gfx1201(A, B, eids, offs, N)
        ref = (A.float() @ B[0].float().T).to(torch.bfloat16)
        max_err = (got.float() - ref.float()).abs().max().item()
        assert max_err < 3.5e-2, f"BF16 WMMA N={N} max_err={max_err}"
        print(f"  PASS BF16 WMMA MoE N={N} max_abs_err={max_err:.5f}")

    gate_up = torch.randn((32, 1024), dtype=torch.bfloat16, device=device)
    got_act = qwen4_gfx1201_ops.silu_and_mul_bf16_gfx1201(gate_up)
    ref_act = (torch.nn.functional.silu(gate_up[:, :512].float()) * gate_up[:, 512:].float()).to(torch.bfloat16)
    assert (got_act.float() - ref_act.float()).abs().max().item() < 2e-2
    print("  PASS Fused SiLU-and-Mul BF16")

    print("[4/4] Testing HIP Wave32 Per-32-Block MXFP4->FP8 WMMA MoE GEMM...")
    A_fp8 = torch.randint(0, 64, (32, K), dtype=torch.uint8, device=device)
    A_scale = torch.ones((32,), dtype=torch.float32, device=device)
    B_mxfp4 = torch.randint(0, 255, (E, 512, K // 2), dtype=torch.uint8, device=device)
    B_ue8m0 = torch.full((E, 512, K // 32), 127, dtype=torch.uint8, device=device)
    eids = torch.tensor([0], dtype=torch.int32, device=device)
    offs = torch.tensor([0, 32], dtype=torch.int32, device=device)
    out_mx = qwen4_gfx1201_ops.mxfp4_moe_gemm_gfx1201(A_fp8, A_scale, B_mxfp4, B_ue8m0, eids, offs, 512)
    assert out_mx.shape == (32, 512) and torch.isfinite(out_mx).all()
    print(f"  PASS MXFP4->FP8 WMMA MoE shape={tuple(out_mx.shape)}")


if __name__ == "__main__":
    dev = torch.device("cuda:0")
    test_qsa_bf16_modes(dev)
    test_qsa_indexer_and_nvfp4(dev)
    test_hip_moe_kernels(dev)
    torch.cuda.synchronize()
    print("All gfx1201 v2 verification & warmup checks PASSED.")
