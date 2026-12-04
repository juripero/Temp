# Build, Verification & Deployment Guide (`gfx1201`) — v2

## 1. Hardware & System Prerequisites

| Deployment Profile | GPUs | Host RAM | Disk (Checkpoint) |
| :--- | :--- | :--- | :--- |
| **4x R9700 Full BF16 (Mode A `TP=4` or Mode B `DP=4+EP=4`)** | 4x Radeon AI PRO R9700 (128 GB VRAM) | **>= 96–128 GB** (41 GB pinned BF16 N-gram PLE) | `~115 GB` (`Qwen/Qwen4-35B-A3B`) |
| **1x R9700 Quantized (`FP8 + MXFP4 + NVFP4 KV`)** | 1x Radeon AI PRO R9700 (32 GB VRAM) | >= 64 GB (20.5 GB pinned FP8 N-gram PLE) | `~60 GB` (`Qwen/Qwen4-35B-A3B-FP8`) |
| **2x RX 9070 XT Quantized (`TP=2`)** | 2x Radeon RX 9070 XT (32 GB VRAM) | >= 64 GB (20.5 GB pinned FP8 N-gram PLE) | `~60 GB` (`Qwen/Qwen4-35B-A3B-FP8`) |

### PCIe & Linux Kernel Checklist (4x R9700)
- Enable **Above 4G Decoding** and **Resizable BAR (ReBAR)** in BIOS for direct PCIe P2P BAR mapping across all 4 GPUs.
- Verify P2P topology before launching: `rocm-smi --showtopo`
- Ensure `ulimit -l unlimited` (or `/etc/security/limits.conf` `memlock unlimited`) so the 41 GB BF16 N-gram PLE table can be pinned with `hipHostMallocMapped`.

---

## 2. Installation Steps

```bash
# 1. Clone vLLM (Day-0 Qwen4 V1 branch)
git clone https://github.com/vllm-project/vllm.git
cd vllm
git checkout main

# 2. Apply v2 gfx1201 patch (covers full BF16, MXFP4, QSA BF16+NVFP4, TP=4 KV repl, DP=4+EP=4)
git apply /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/patches/vllm_qwen4_gfx1201_v2.patch

# 3. Install LDS-safe Triton fused_moe tuning configs for gfx1201
cp /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/configs/triton_fused_moe_gfx1201/*.json \
   vllm/model_executor/layers/fused_moe/configs/

# 4. Build both Wave32 WMMA HIP kernels (BF16 MoE + MXFP4->FP8 MoE)
cd /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/kernels/hip
export GPU_ARCHS=gfx1201
export PYTORCH_ROCM_ARCH=gfx1201
python3 setup.py install

# 5. Install Wave32 Triton QSA (BF16 + NVFP4) + Indexer + GDN helper package
cd /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/kernels/triton
pip install -e . --no-build-isolation

# 6. Build vLLM locked strictly to gfx1201
cd /path/to/vllm
export PYTORCH_ROCM_ARCH="gfx1201"
export AMDGPU_TARGETS="gfx1201"
export VLLM_TARGET_DEVICE="rocm"
export MAX_JOBS=$(nproc)
pip install -e . --no-build-isolation
```

---

## 3. Kernel Verification & Triton Cache Pre-Warming

Run the unified verification & warmup script to validate numerical parity (against PyTorch FP32 reference) for BF16 MoE, per-32-block MXFP4 MoE, BF16 QSA (`GQA=4` and `GQA=8`, prefill + decode), NVFP4 QSA, and the QSA Indexer, while populating `~/.triton/cache`:

```bash
bash /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/scripts/warmup_and_verify_gfx1201.sh
```

---

## 4. Launching Qwen4-35B-A3B

### 4x R9700 Full BF16 — Mode A: Low-Latency (`TP=4`, QSA KV Replicated 2x, Indexer Replicated)
Best for interactive coding, long single-user reasoning traces, and lowest time-to-first-token (TTFT) / inter-token latency (ITL):
```bash
bash /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/scripts/serve_4xr9700_bf16_tp4.sh
```

### 4x R9700 Full BF16 — Mode B: High-Throughput (`DP=4` Attention + `EP=4` MoE)
Best for concurrent multi-user serving, batch agentic workloads, and maximum aggregate KV cache capacity (zero Attention/GDN All-Reduce):
```bash
bash /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/scripts/serve_4xr9700_bf16_dp4_ep4.sh
```

### 1x R9700 Quantized (`FP8 + MXFP4 MoE + NVFP4 KV`)
```bash
bash /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/scripts/serve_r9700_32gb_fp8_mxfp4.sh
```

### 2x RX 9070 XT Quantized (`TP=2`)
```bash
bash /path/to/qwen4_35b_a3b_gfx1201_vllm-v2/scripts/serve_rx9070xt_tp2_fp8_mxfp4.sh
```
