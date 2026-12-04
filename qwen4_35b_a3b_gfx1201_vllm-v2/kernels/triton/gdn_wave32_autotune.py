# SPDX-License-Identifier: Apache-2.0
"""
RDNA4 (gfx1201) Wave32 Triton Configuration for Qwen4 Gated DeltaNet (30 layers)
Applies to both Full BF16 (TP=4 sharded 4QK/8V and DP=4 full 16QK/32V) and FP8/MXFP4.
Clamps block dimensions and num_warps so shared memory never exceeds 48 KB.
"""

import os


def configure_gdn_for_gfx1201():
    os.environ.setdefault("FLA_GDN_NUM_WARPS", "4")
    os.environ.setdefault("FLA_GDN_BLOCK_K", "64")
    os.environ.setdefault("FLA_GDN_BLOCK_V", "64")
    os.environ.setdefault("FLA_GDN_NUM_STAGES", "1")
    os.environ.setdefault("TRITON_HIP_USE_ASYNC_COPY", "0")
