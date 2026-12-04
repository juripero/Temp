# Qwen4-35B-A3B vLLM Enablement Design for AMD RDNA4 (`gfx1201`) — v2

**Target Hardware:**
- 4x AMD Radeon AI PRO R9700 (128 GB aggregate VRAM, `gfx1201`) — **Full BF16** (Low-Latency `TP=4` & High-Throughput `DP=4 Attn + EP=4 MoE`)
- 1x AMD Radeon AI PRO R9700 (32 GB VRAM, `gfx1201`) — **FP8 + MXFP4 MoE + NVFP4 KV**
- 2x AMD Radeon RX 9070 XT (32 GB aggregate VRAM, `gfx1201`, `TP=2`) — **FP8 + MXFP4 MoE + NVFP4 KV**

**Reference Baseline:** vLLM V1 Day-0 CDNA3/CDNA4 (`gfx942` / `gfx950` — Instinct MI300X / MI350X / MI355X)  
**Supported Checkpoints:** `Qwen/Qwen4-35B-A3B` (Full BF16) and `Qwen/Qwen4-35B-A3B-FP8`

---

## 1. What Changed in v2

v1 targeted the single-32 GB quantized path (`FP8 + MXFP4 MoE + NVFP4 KV`). v2 expands the design to cover **full unquantized BF16** on 4x R9700 (128 GB VRAM) across **both multi-GPU sharding modes**, while also fixing MXFP4 block-scale accumulation accuracy:

1. **Full BF16 MoE Support (`UnquantizedFusedMoEMethod`):**
   - Added a native RDNA4 Wave32 BF16 WMMA HIP kernel (`__builtin_amdgcn_wmma_f32_16x16x16_bf16_w32_gfx12`, 12 KB double-buffered LDS).
   - Added LDS-clamped (`<= 48 KB`) Triton `fused_moe` tuning JSONs for `E=256` routed experts (`N=512`, `N=256`, `N=128`) as a safe fallback.
2. **Dtype-Aware & Topology-Aware Qwen Sparse Attention (QSA):**
   - Unified Triton QSA kernel (`kernels/triton/qsa_sparse_gfx1201.py`) supporting **both BF16 and NVFP4 (E2M1) KV caches**, **chunked prefill + decode**, and **dynamic `num_kv_heads` / `GQA_RATIO`** (`GQA=8` for `TP=1/2` & `DP=4`, `GQA=4` for `TP=4` with 2x KV replication).
   - Added a Wave32 Triton **QSA Indexer** scoring + top-512 block selection kernel (`4Q, 1K, head_dim=128`, BF16 or FP8 indexer KV).
3. **Dual 4x R9700 BF16 Parallelism Modes:**
   - **Mode A (Low-Latency `TP=4`):** Replicates QSA KV heads (2x -> `4Q, 1KV`, `GQA=4`) and **replicates QSA Indexer Q & K (`26 MB`)** for zero-sync top-k agreement, while sharding QSA Q heads, GDN (`4 Q/K, 8 V`), and MoE weights 4 ways.
   - **Mode B (High-Throughput `DP=4` Attention + `EP=4` MoE):** Replicates full QSA (`16Q, 2KV`), full Indexer, and full GDN (`16QK, 32V`) across 4 data-parallel attention replicas serving independent requests with **zero Attention/GDN All-Reduce**, paired with 4-way Expert Parallelism (`64` routed experts/GPU).
4. **Exact Per-32-Block OCP MXFP4 Scaling Fix:**
   - Upgraded `qwen4_gfx1201_mxfp4_moe.hip` to apply each 32-element UE8M0 block scale inside the K-loop (one 16x16x16 WMMA pair per 32-element MX block) rather than deferring a single scale to the epilogue.

---

## 2. Model Geometry & Full BF16 Memory Budget (4x R9700, 128 GB VRAM)

### 2.1 Architecture Summary
- **Hidden Size:** `2048` (4-stream gated residual mixing)
- **40 Layers:** 10 repeating blocks of `[3 x (Gated DeltaNet -> MoE) -> 1 x (Qwen Sparse Attention -> MoE)]`
- **Gated DeltaNet (30 layers):** `16` Q/K heads, `32` V heads, `head_dim = 128` (fixed recurrent state; zero KV growth with context)
- **Qwen Sparse Attention (10 layers):** `16` Q heads, `2` KV heads (`GQA = 8`), `head_dim = 256`, partial RoPE `64`
- **QSA Indexer (10 layers):** `4` Q heads, `1` shared K head (`MQA`), `head_dim = 128`, selects top-`512` blocks (`4` tokens/block = `2048` active tokens)
- **Sparse MoE (40 layers):** `256` routed experts (`intermediate_dim = 512`, `top_k = 8`) + `1` shared expert
- **N-gram PLE (Layer 2):** `10,000,000` entries -> **`~41 GB` in BF16** (`~20.5 GB` in FP8), pinned in Host System RAM (`>= 96-128 GB` recommended for full BF16)
- **MTP Head:** `~2B` parameters (`~4 GB` BF16 total -> `~1 GB/GPU` sharded)

### 2.2 Per-GPU VRAM Breakdown on 4x R9700 (32 GB / GPU)

| Component | Total BF16 | Mode A: Low-Latency `TP=4` (Per GPU) | Mode B: High-Throughput `DP=4` Attn + `EP=4` MoE (Per GPU) | Quantized 1x R9700 (`FP8+MXFP4`) |
| :--- | :--- | :--- | :--- | :--- |
| **Routed MoE (256 experts)** | `~64.4 GB` | `~16.1 GB` (4-way TP split: `I=128/GPU`) | `~16.1 GB` (64 local experts/GPU, `I=512`) | `~18.2 GB` (MXFP4) |
| **Gated DeltaNet (30 layers)** | `~2.0 GB` | `~0.50 GB` (`4 Q/K, 8 V` sharded) | `~2.00 GB` (`16 Q/K, 32 V` replicated) | `~1.0 GB` (FP8) |
| **Qwen Sparse Attention (10 layers)** | `~0.50 GB` | `~0.16 GB` (`4 Q` sharded, `1 KV` repl. 2x) | `~0.50 GB` (`16 Q, 2 KV` replicated) | `~0.25 GB` (FP8) |
| **QSA Indexer (10 layers)** | `~0.026 GB` | `~0.026 GB` (**Replicated** for 0-sync top-k) | `~0.026 GB` (Replicated) | `~0.013 GB` (FP8) |
| **Shared Expert + Embed + LM Head + MTP** | `~6.8 GB` | `~1.70 GB` (sharded) | `~2.30 GB` (partially replicated) | `~3.0 GB` (FP8) |
| **Total Static GPU Weights** | `~73.7 GB` | **`~18.5 GB / GPU`** | **`~20.9 GB / GPU`** | **`~22.5 GB / GPU`** |
| **Free VRAM for BF16 KV + GDN State + Activations** | — | **`~11.0 GB / GPU`** (`~800K` single-seq BF16 ctx) | **`~8.6 GB / GPU`** (`~1.5M+` aggregate BF16 ctx) | **`~7.0 GB`** (NVFP4 KV) |
| **Host RAM (Pinned N-gram PLE)** | `41 GB` (BF16) | `41 GB` shared pinned host memory | `41 GB` shared pinned host memory | `20.5 GB` (FP8) |

---

## 3. Dual-Mode 4x R9700 Architecture Comparison

### 3.1 Mode A: Low-Latency `TP=4` (Single-Stream Prefill & Decode Priority)
- **GDN (30 layers):** Sharded cleanly across 4 GPUs (`4 Q/K` heads, `8 V` heads per GPU). Zero state duplication, 4x prefill scaling, 1 All-Reduce (`2048 * 2B = 4 KB/token`) per layer.
- **QSA (10 layers):** `16 Q` heads sharded to `4 Q/GPU`; `2 KV` heads replicated 2x (`KV head 0` on ranks 0 & 1, `KV head 1` on ranks 2 & 3 -> `1 KV/GPU`, `GQA_RATIO = 4`).
- **QSA Indexer (10 layers):** **Always replicated** (`4 Q, 1 K, head_dim = 128`, `26 MB` total) on all 4 ranks. Because all ranks receive identical post-AllReduce hidden states, every GPU independently selects the exact same top-512 sparse block IDs without any extra PCIe synchronization barrier.
- **MoE (40 layers):** Standard Megatron column/row TP across all 256 experts (`intermediate_dim = 512 -> 128/GPU`), 1 All-Reduce per layer.

### 3.2 Mode B: High-Throughput `DP=4` Attention + `EP=4` MoE (Concurrent Request Priority)
- **Attention & GDN (all 40 layers):** Each GPU runs an independent data-parallel replica with native `16 Q / 2 KV` (`GQA = 8`) QSA, native Indexer, and native `16 Q/K / 32 V` GDN on its own batch of requests.
  - **Attention All-Reduces per token: 0.**
  - **KV Cache Duplication: 0%** (every GB of KV VRAM stores unique tokens across concurrent streams).
- **MoE (40 layers):** `256` experts partitioned into `64` experts per GPU (`EP=4`). Tokens are exchanged across the 4 R9700s via PCIe P2P / RCCL `All-to-All` dispatch/combine (`--enable-expert-parallel`).
- **Why this fits R9700 PCIe well:** Eliminates 40 latency-sensitive small-payload Attention/GDN All-Reduces per decode step while keeping each MoE expert GEMM at full `N = 512` width (higher WMMA utilization than `N = 128`).

---

## 4. Subsystem-by-Subsystem Reference Mapping (CDNA -> `gfx1201`)

| Subsystem | CDNA Reference (`gfx942`/`gfx950`) | RDNA4 (`gfx1201`) v2 Equivalent | File |
| :--- | :--- | :--- | :--- |
| **BF16 MoE GEMM** | AITER / Triton CDNA (`num_warps=8`, `BLOCK_N=128`) | **Wave32 BF16 WMMA HIP Kernel** (`v_wmma_f32_16x16x16_bf16_w32_gfx12`, 12 KB LDS) + LDS-safe Triton JSONs | `kernels/hip/qwen4_gfx1201_bf16_moe.hip`, `configs/triton_fused_moe_gfx1201/*.json` |
| **MXFP4 MoE GEMM** | AITER Wave64 MFMA ASM (`v_mfma_scale_*`) | **Wave32 MXFP4 -> FP8 WMMA HIP Kernel** with exact per-32-block UE8M0 accumulation (`12 KB` LDS) | `kernels/hip/qwen4_gfx1201_mxfp4_moe.hip` |
| **QSA Prefill & Decode (BF16 + NVFP4)** | AITER Unified Attention / CK FMHA | **Unified Triton QSA Kernel** (`head_dim=256`, dynamic `GQA=4/8`, BF16 & E2M1 KV, `<= 32 KB` LDS) | `kernels/triton/qsa_sparse_gfx1201.py` |
| **QSA Top-K Indexer** | AITER FP8 Indexer | **Wave32 Triton Replicated Indexer** (`4Q, 1K, head_dim=128`, BF16 & FP8 K cache) | `kernels/triton/qsa_sparse_gfx1201.py` |
| **Gated DeltaNet (30 layers)** | Triton FLA (`num_warps=8`, `BLOCK_K=128`) | **Wave32 LDS-Safe Triton FLA** (`num_warps=4`, `BLOCK_K=64`, `BLOCK_V=64`, `num_stages=1`) | `kernels/triton/gdn_wave32_autotune.py` |
| **Multi-GPU Collectives** | XGMI RCCL + CDNA QuickReduce | **PCIe P2P / SDMA Ring RCCL** (`VLLM_ROCM_USE_AITER_QUICK_REDUCE=0`) | `scripts/serve_4xr9700_bf16_*.sh` |

---

## 5. Hardware Constraints Enforced Across All `gfx1201` Kernels

1. **Strict `<= 48 KB` LDS Budget (`65,536 B` hardware ceiling):**
   - `qwen4_gfx1201_bf16_moe.hip`: `2 x (32*32*2B + 64*32*2B) = 12,288 B` (12 KB double-buffered).
   - `qwen4_gfx1201_mxfp4_moe.hip`: `2 x (32*64*1B + 64*64*1B) = 12,288 B` (12 KB double-buffered).
   - `qsa_sparse_gfx1201.py`: `num_warps=4, num_stages=1` -> `< 32 KB` LDS for `head_dim=256`.
   - `triton_fused_moe_gfx1201/*.json`: `BLOCK_SIZE_M <= 32, BLOCK_SIZE_N <= 64, num_warps=4, num_stages=1` -> `<= 32 KB` LDS.
2. **Exact RDNA4 Wave32 WMMA Output Register Layout:**
   - For both `v_wmma_f32_16x16x16_bf16_w32_gfx12` and `v_wmma_f32_16x16x16_fp8_fp8_w32_gfx12`, each Wave32 lane `l in [0..31]` owns column `c = l % 16` and 8 rows `r = (l / 16) * 8 + j` (`j = 0..7`). Both HIP kernels implement and test this exact mapping against FP32 reference matmuls.
3. **Strict `gfx1201` Target Pinning:**
   - All build scripts explicitly set `PYTORCH_ROCM_ARCH=gfx1201` and `GPU_ARCHS=gfx1201` to avoid Ryzen iGPU (`gfx1036`/`gfx1150`) architecture poisoning.
