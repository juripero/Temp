#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Qwen4-35B-A3B Full BF16 on 4x AMD Radeon AI PRO R9700 (128 GB VRAM, gfx1201)
# MODE A: Low-Latency TP=4
#   - QSA: 4 Q heads sharded, 1 KV head/GPU (2x KV replication, GQA=4)
#   - QSA Indexer: Fully replicated (4Q, 1K, 26 MB) -> zero cross-rank sync
#   - Gated DeltaNet (30 layers): Sharded 4-way (4 Q/K, 8 V per GPU)
#   - MoE (256 experts): Sharded 4-way (intermediate_dim=128/GPU), Wave32 BF16 WMMA
#   - N-gram PLE (41 GB BF16): Pinned in Host RAM (requires >= 96 GB system RAM)
# ==============================================================================

export CUDA_VISIBLE_DEVICES=0,1,2,3
unset HIP_VISIBLE_DEVICES

export PYTORCH_ROCM_ARCH="gfx1201"
export GPU_ARCHS="gfx1201"
export HSA_OVERRIDE_GFX_VERSION="12.0.1"

# PCIe P2P / SDMA Ring RCCL tuning (disable CDNA-only QuickReduce & AITER)
export HSA_ENABLE_SDMA=1
export NCCL_P2P_LEVEL=SYS
export VLLM_ROCM_USE_AITER=0
export VLLM_ROCM_USE_AITER_FP4_ASM_GEMM=0
export VLLM_ROCM_USE_AITER_QUICK_REDUCE=0

# Enable RDNA4 Wave32 BF16 WMMA MoE + Pinned Host BF16 N-gram PLE
export VLLM_ROCM_RDNA4_WMMA_MOE=1
export VLLM_QWEN4_PINNED_NGRAM_EMBED=1
export VLLM_QWEN4_REPLICATE_QSA_INDEXER=1
export TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1

# Wave32 Triton LDS-safe bounds (<= 48 KB LDS) for 30 Gated DeltaNet layers
export FLA_GDN_NUM_WARPS=4
export FLA_GDN_BLOCK_K=64
export FLA_GDN_BLOCK_V=64
export FLA_GDN_NUM_STAGES=1

vllm serve Qwen/Qwen4-35B-A3B \
  --host 0.0.0.0 \
  --port 8000 \
  --dtype bfloat16 \
  --kv-cache-dtype auto \
  --tensor-parallel-size 4 \
  --max-model-len 262144 \
  --gpu-memory-utilization 0.90 \
  --max-num-batched-tokens 16384 \
  --speculative-config '{"method":"mtp","num_speculative_tokens":2}' \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3
