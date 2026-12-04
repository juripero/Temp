# Qwen4-35B-A3B vLLM Enablement Package for AMD RDNA4 (`gfx1201`) — v2

Complete vLLM V1 port of **Qwen4-35B-A3B** from AMD CDNA3/CDNA4 (`gfx942`/`gfx950`) to **AMD RDNA4 (`gfx1201`)**, covering **Full BF16** (on 4x Radeon AI PRO R9700, 128 GB VRAM) in **both low-latency `TP=4` and high-throughput `DP=4 Attn + EP=4 MoE` modes**, alongside the **FP8 + MXFP4 MoE + NVFP4 KV** path (1x R9700 32 GB / 2x RX 9070 XT).

## Package Layout

- `docs/ARCHITECTURE_AND_DESIGN_V2.md` — Full BF16 & quantized architecture, 4x R9700 VRAM budget, Mode A (`TP=4`) vs Mode B (`DP=4+EP=4`) analysis, and Wave32 WMMA register mapping.
- `docs/BUILD_AND_DEPLOY_V2.md` — Build instructions, PCIe/ReBAR/memlock checklist, verification, and launch commands.
- `CHANGELOG_V2.md` — Summary of fixes and additions over v1.
- `kernels/hip/qwen4_gfx1201_bf16_moe.hip` — Wave32 native BF16 WMMA MoE GEMM (`__builtin_amdgcn_wmma_f32_16x16x16_bf16_w32_gfx12`, 12 KB LDS) + fused SiLU-and-Mul.
- `kernels/hip/qwen4_gfx1201_mxfp4_moe.hip` — Wave32 MXFP4 -> FP8 WMMA MoE GEMM with exact per-32-element OCP UE8M0 block scaling.
- `kernels/hip/bindings.cpp` & `setup.py` — Unified `qwen4_gfx1201_ops` PyTorch HIP extension.
- `kernels/triton/qsa_sparse_gfx1201.py` — Unified dtype-aware (BF16 + NVFP4) & topology-aware (`GQA=4/8`, prefill + decode) QSA Triton kernel + Replicated QSA Indexer (`4Q, 1K, d=128`).
- `kernels/triton/qsa_sparse_nvfp4_gfx1201.py` — v1-compatible wrapper.
- `kernels/triton/gdn_wave32_autotune.py` — Wave32 LDS-safe Triton FLA parameters for the 30 Gated DeltaNet layers.
- `configs/triton_fused_moe_gfx1201/*.json` — LDS-clamped (`<= 32 KB`) Triton `fused_moe` fallback configs for `E=256`, `N={128, 256, 512}` (BF16 + FP8).
- `patches/vllm_qwen4_gfx1201_v2.patch` — Unified vLLM patch covering `rocm.py`, `rocm_aiter_unified_attn.py`, `fused_moe/layer.py`, `mxfp4.py`, and `qwen4_moe.py`.
- `scripts/serve_4xr9700_bf16_tp4.sh` — 4x R9700 Full BF16 Mode A (`TP=4`, 2x KV replication, replicated Indexer).
- `scripts/serve_4xr9700_bf16_dp4_ep4.sh` — 4x R9700 Full BF16 Mode B (`DP=4` Attention + `EP=4` MoE).
- `scripts/serve_r9700_32gb_fp8_mxfp4.sh` & `serve_rx9070xt_tp2_fp8_mxfp4.sh` — Quantized launch scripts.
- `scripts/warmup_and_verify_gfx1201.sh` & `tests/verify_gfx1201_kernels.py` — Parity tests & Triton cache warmup.
- `configs/qwen4_*.yaml` — Reference YAML engine configs for all modes.
