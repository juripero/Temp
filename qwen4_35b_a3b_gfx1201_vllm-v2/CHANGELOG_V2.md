# Changelog — v1 -> v2

- **Added Full BF16 MoE Support:** New Wave32 BF16 WMMA HIP kernel (`qwen4_gfx1201_bf16_moe.hip`), fused BF16 SiLU-and-Mul, `UnquantizedFusedMoEMethod` dispatch hook, and LDS-clamped (`<= 32 KB`) Triton `fused_moe` JSON tuning configs for `E=256, N={128, 256, 512}`.
- **Upgraded QSA Triton Kernel to Dtype- & Topology-Aware (`qsa_sparse_gfx1201.py`):** Supports both native BF16 and NVFP4 KV caches, dynamic `num_kv_heads` & `GQA_RATIO` (`4` for `TP=4` with 2x KV replication; `8` for `TP=1/2` & `DP=4`), and causal chunked prefill + decode.
- **Added Replicated QSA Indexer Kernel:** Wave32 Triton scorer + deterministic top-k block selector (`4Q, 1K, d=128`, `26 MB` total) replicated across `TP=4` ranks for zero-sync sparse index agreement.
- **Added Both 4x R9700 Full BF16 Deployment Modes:**
  - Mode A (`serve_4xr9700_bf16_tp4.sh`): Low-latency `TP=4` with 2x QSA KV replication + replicated Indexer + 4-way sharded GDN & MoE.
  - Mode B (`serve_4xr9700_bf16_dp4_ep4.sh`): High-throughput `DP=4` Attention + `EP=4` MoE with zero Attention/GDN All-Reduce.
- **Fixed OCP MXFP4 Per-32-Block Scaling (`qwen4_gfx1201_mxfp4_moe.hip`):** Moved UE8M0 block scale multiplication inside the K-loop per 32-element MX block instead of applying a single scale in the epilogue.
- **Added Numerical Parity Suite (`tests/verify_gfx1201_kernels.py`):** Verifies BF16 QSA (`GQA=4/8`, prefill + decode), QSA Indexer, NVFP4 QSA, BF16 WMMA MoE (`N=128/512`), and MXFP4 WMMA MoE.
