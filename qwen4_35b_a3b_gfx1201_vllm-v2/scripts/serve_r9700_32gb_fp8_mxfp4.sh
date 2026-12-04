#!/usr/bin/env bash
set -euo pipefail

# Qwen4-35B-A3B-FP8 on 1x AMD Radeon AI PRO R9700 (32 GB VRAM, gfx1201)
export CUDA_VISIBLE_DEVICES=0
unset HIP_VISIBLE_DEVICES

export PYTORCH_ROCM_ARCH="gfx1201"
export GPU_ARCHS="gfx1201"
export HSA_OVERRIDE_GFX_VERSION="12.0.1"
export VLLM_ROCM_USE_AITER=0
export VLLM_ROCM_USE_AITER_FP4_ASM_GEMM=0
export VLLM_ROCM_USE_AITER_QUICK_REDUCE=0
export VLLM_ROCM_RDNA4_WMMA_MOE=1
export VLLM_QWEN4_PINNED_NGRAM_EMBED=1
export TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1
export FLA_GDN_NUM_WARPS=4
export FLA_GDN_BLOCK_K=64
export FLA_GDN_BLOCK_V=64
export FLA_GDN_NUM_STAGES=1

vllm serve Qwen/Qwen4-35B-A3B-FP8 \
  --host 0.0.0.0 \
  --port 8000 \
  --tensor-parallel-size 1 \
  --quantization-config '{"moe":"mxfp4"}' \
  --kv-cache-dtype nvfp4 \
  --attention-config.indexer_kv_dtype fp8 \
  --max-model-len 262144 \
  --gpu-memory-utilization 0.92 \
  --max-num-batched-tokens 8192 \
  --speculative-config '{"method":"mtp","num_speculative_tokens":2}' \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --reasoning-parser qwen3
