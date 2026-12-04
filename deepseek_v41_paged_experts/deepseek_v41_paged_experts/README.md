# DeepSeek V4.1 Flash paged experts for vLLM

Version `0.5.2+gfx1201.paged`. This source package ports SGLang's host-backed routed-expert paging design to vLLM's AMD DeepSeek V4.1 model. It targets `gfx1201`, converted MXFP4 `W13`/`W2` with E8M0 scales, BF16 hidden states, and the OAI Triton unfused MoE backend. It includes a vLLM plugin, two source integrations, unit tests, and a checkpoint-level comparison tool.

See [CHANGELOG.md](CHANGELOG.md) for the `0.5.2` correctness fixes and `gfx1201` kernel/scheduling improvements over `0.5.1`.

## Install

Use an existing ROCm environment that runs the uncached checkpoint on `gfx1201`. Python, PyTorch, vLLM, Triton and its companion `triton_kernels` package must come from a compatible stack. Reference integrations are supplied for **vLLM v0.34.0** and **vLLM commit `9a6032d`** (and `install_vllm.py` supports in-place upgrades from `0.5.1`). A different vLLM release requires an integration review. The plugin shares its distribution name with the earlier expert-cache adapter; use one version in the serving environment.

Extract the entire zip. From its top directory, with the serving environment active, run the following commands in each worker installation. The root calculation works with an editable vLLM checkout or a writable installed package.

```bash
VLLM_ROOT="$(python -c 'from pathlib import Path; import vllm; print(Path(vllm.__file__).resolve().parents[1])')"
python install_vllm.py --vllm-root "$VLLM_ROOT"
python -m pip install --no-deps .
python install_vllm.py --vllm-root "$VLLM_ROOT" --apply
```

The first command invoking the installer is a dry run. The installer writes digest-named backups before replacing files. Restart serving workers after installation. If `VLLM_PLUGINS` is set, include the entry point `expert_cache`.

## Serve on gfx1201

Set `MODEL` to the local DeepSeek V4.1 Flash MXFP4 checkpoint. Set `CPU_OFFLOAD_GIB` to the host offload budget **per rank**. Size it to cover that rank's full routed weights and scales when using the strict example below. Sixty-four slots are an example budget per rank per target MoE layer. Use TP 1, 2, 4 or 8 according to your hardware. For eight `gfx1201` GPUs, change the example to `--tensor-parallel-size 8` and leave expert parallelism disabled. Each rank caches its own slice of the same logical experts. Explicitly set `max_cudagraph_capture_size` to your max decode batch times speculative verification width (for example `64`) so graph capture pools stay compact.

```bash
export MODEL=/path/to/DeepSeek-V4.1-Flash-MXFP4
: "${CPU_OFFLOAD_GIB:?Set the per-rank UVA offload budget in GiB}"
export EXPERT_CACHE_DISABLE=0
export EXPERT_CACHE_SLOTS=64
export EXPERT_CACHE_POLICY=lru
export EXPERT_CACHE_REQUIRE_UVA=1
export VLLM_ROCM_USE_AITER_FUSION_SHARED_EXPERTS=0

vllm serve "$MODEL"   --tensor-parallel-size 4   --kernel-config '{"moe_backend":"triton_unfused"}'   --offload-backend uva --cpu-offload-gb "$CPU_OFFLOAD_GIB"   --cpu-offload-params w13_weight w2_weight w13_weight_scale w2_weight_scale   --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_num_of_warmups":1,"max_cudagraph_capture_size":64}'
```

To serve with the checkpoint's native speculative decoder, append `--speculative-config '{"method":"dspark"}'`. The paired loader bypasses target offloading for draft construction and checks registered draft parameters and persistent buffers after loading and weight sharing. Reserve VRAM for the whole rank-local draft. Target verification uses the same paging path as ordinary target forwards.

Look for the aggregated per-rank startup line:

```text
expert-cache: armed <N> DeepSeek paged target layers on this worker (gfx1201 Triton MXFP4 adapter, ..., per-layer slot bytes=..., total slot bytes=..., vLLM UVA-marked routed tensors=4/4, graph-capable)
```

Per-layer diagnostics are logged at `DEBUG` level to keep multi-rank startup logs concise. Strict mode (`EXPERT_CACHE_REQUIRE_UVA=1`) fails initialization if any selected target tensor lacks its marker. With partial offload set `EXPERT_CACHE_REQUIRE_UVA=0` and check placement in the logs. The plugin is opt-in: to disable target paging, set `EXPERT_CACHE_DISABLE=1` and restart. To return to stock vLLM, restore both matching installer backups before removing this Python distribution.

## Configuration

| Setting | Meaning |
|---|---|
| `EXPERT_CACHE_SLOTS` | Absolute GPU expert slots per target MoE layer per TP rank. Must cover a token's top-k. A full expert budget bypasses the cache for that layer. |
| `EXPERT_CACHE_FRACTION` | Fraction of each layer's experts when no absolute budget is set. Default `0.5`. |
| `EXPERT_CACHE_POLICY` | `lru` by default. `lfu` uses decaying wave-access counts. |
| `EXPERT_CACHE_DECAY` | LFU only: halves slot scores every `N` manager calls. Default `64`. |
| `EXPERT_CACHE_PREFILL_ROUTE_CHUNK` | Maximum compacted token-expert pairs per eager expert call. Default `1024`. Bounds expert activation workspace independently of the slot count. |
| `EXPERT_CACHE_REQUIRE_UVA` | Set to `1` to require vLLM offload markers on all four routed source tensors on every cached layer. Default `0` permits partial offload. |

Supported configuration scope is serialized TP, EP disabled, no EPLB, `DP=DCP=PCP=1`, separate shared experts, and the modular OAI Triton layout. The model guard rejects incompatible combinations including monokernel, MegaMoE, LoRA, sleep mode, and prefetch offloading. This release implements the host-RAM tier; SSD/NVMe paging, predictive cross-layer prefetch, and automatic VRAM budget selection are outside this port.

See [DESIGN.md](DESIGN.md) for cache and scheduling details, [VALIDATION.md](VALIDATION.md) for qualification commands and results, [CHANGELOG.md](CHANGELOG.md) for release notes, and [NOTICE.md](NOTICE.md) for upstream references.
