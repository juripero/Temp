# SPDX-License-Identifier: Apache-2.0
"""Backwards-compatible wrapper re-exporting v2 unified QSA kernels."""

from qsa_sparse_gfx1201 import (
    qwen4_qsa_sparse_attention_gfx1201,
    qwen4_qsa_indexer_topk_gfx1201,
)


def qwen4_qsa_sparse_decode_gfx1201(
    query,
    k_cache_e2m1,
    v_cache_e2m1,
    k_scales,
    v_scales,
    sparse_block_indices,
    num_selected_blocks,
    sm_scale: float = 1.0 / 16.0,
):
    return qwen4_qsa_sparse_attention_gfx1201(
        query=query,
        k_cache=k_cache_e2m1,
        v_cache=v_cache_e2m1,
        sparse_block_indices=sparse_block_indices,
        num_selected_blocks=num_selected_blocks,
        k_scales=k_scales,
        v_scales=v_scales,
        sm_scale=sm_scale,
        causal=False,
    )
