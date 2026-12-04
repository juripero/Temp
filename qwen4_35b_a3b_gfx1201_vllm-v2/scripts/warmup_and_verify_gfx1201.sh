#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CUDA_VISIBLE_DEVICES=0
export PYTORCH_ROCM_ARCH="gfx1201"
export FLA_GDN_NUM_WARPS=4
export FLA_GDN_BLOCK_K=64
export FLA_GDN_BLOCK_V=64
export FLA_GDN_NUM_STAGES=1

python3 "${SCRIPT_DIR}/../tests/verify_gfx1201_kernels.py"
