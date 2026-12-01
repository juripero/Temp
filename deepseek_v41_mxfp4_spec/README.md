# DeepSeek V4.1 gfx1201 Triton MXFP4 expert-cache adapter

This is a graph-capable speculative expert-cache implementation for gfx1201 (adapter API 3).
The eager-only restriction is removed for the OAI Triton MXFP4 adapter.
Actual ROCm graph execution and performance still require GPU qualification. It adds OAI `TRITON_UNFUSED` / `TRITON` MXFP4 handling to
`davetha/vllm-expert-cache` and includes the complete updated AMD `model.py`.
For DeepSeek V4.1, select `triton_unfused`; the fused OAI backend supports a
narrower activation set and must not be forced for an incompatible checkpoint.

The cache manager and gathers are Python/Triton kernels. This MXFP4 path does
**not** call `libexpertcache.so`. The copied upstream generic fallback still
needs its original HIP extension for other quantization formats.

Source baselines:

- [vLLM 9a6032d](https://github.com/vllm-project/vllm/tree/9a6032dbeebd8d78addcc8573119edfaf9daf3d9)
- [vllm-expert-cache 813b97f](https://github.com/davetha/vllm-expert-cache/tree/813b97ffc8c7646dc7a790a6ef956efcd45f9ece)
- Triton kernel tensor APIs reviewed for 3.5.1, 3.6, and 3.8. The 3.6 and 3.8
  wrapper APIs and cache kernels were checked locally; see `VALIDATION.md`.

## Speculative decoding

Version `0.4.0+gfx1201.spec` extends the no-eager package from
[juripero/Temp e0e0f60](https://github.com/juripero/Temp/tree/e0e0f60ee0325c2badccc1cda11177e41ba0dfc4/deepseek_v41_triton_mxfp4_no_eager).
The installer selects the model integration by the existing AMD model file's
SHA-256. It includes the linked design's vLLM revision and a separate file for
[stock vLLM v0.34.0](https://github.com/vllm-project/vllm/tree/v0.34.0).
Use the installer on the copy of vLLM imported by each serving worker. A fork
with edits to this file needs a manual merge of the matching integration.

For DeepSeek V4.1 Flash with bundled DSpark stages, add
`--speculative-config '{"method":"dspark"}'` to the serve command below.
vLLM resolves the draft block width from the checkpoint. The weights named
`mtp.*` in the V4.1 checkpoint belong to DSpark. This vLLM model family
rejects classic `method="mtp"`. The plugin also accepts vLLM's `ngram`,
`ngram_gpu` and `suffix` lookup proposers, for example
`--speculative-config '{"method":"ngram","num_speculative_tokens":3}'`.
External learned drafts and custom proposer implementations are outside this
integration. Enable only a method your uncached vLLM model already runs.

| Setting | Effect per rank and MoE layer |
|---|---|
| `EXPERT_CACHE_SLOTS=64` | Target expert slots, including target verification. |
| Native DSpark draft | All registered draft weights must be in local VRAM on each rank. The draft runs directly from its full expert bank. |

The router supplies the actual (possibly padded) two-dimensional tensor of
routing IDs. The cached path fits when **routed rows × layer top-k ≤ slots**.
For example, one request verifying seven candidates plus a bonus position
uses up to eight target rows before graph padding. With top-k six, those rows
need 48 slots to take the cache path. Two such requests need 96. A wider call
automatically reads the full weights. The actual padded target descriptor determines the cache decision. DSpark always reads its resident weights.

Each slot holds immutable weights and scales. A rejected candidate can change
LRU/LFU residency, but requires no rollback of the slots. vLLM owns draft
acceptance, KV advancement, and all target-to-draft hidden-state transfers.
DSpark captures a separate draft graph through vLLM's DFlash graph manager.
Replay bookkeeping is keyed by manager and descriptor. A target slot-use message is emitted only for a replay whose capture contained the target slot manager and gathers. A full-weight fallback by itself does not produce it.

The paired DSpark loader bypasses vLLM UVA offloading during native draft construction. After embedding/head sharing and quantization it checks every nonempty registered draft parameter and persistent buffer, including converted MXFP4 weights/scales, against the HIP allocation type, managed flag and owning GPU. Startup fails on CPU, mapped host, managed, unverifiable, or wrong-rank allocations. A successful worker logs `DSpark resident in local VRAM`. Only the target can use expert slots and host-backed sources. If a tied embedding/head was already offloaded by the target, narrow `--cpu-offload-params` to the four routed-expert names below. Install both model and draft-loader integrations with the included installer. Reserve enough VRAM for the complete local draft, target slots, KV cache and graph workspace. Restart the worker when changing model weights or placement.

## Included files

| File | Purpose |
|---|---|
| `vllm_expert_cache/backends/triton_mxfp4.py` | Layout preflight, full/slot wrapper and PrecisionConfig binding, apply interception |
| `triton_mxfp4_layout.py` in the same directory | Physical slab validation, layout-preserving slot allocation, version-compatible wrappers |
| `triton_mxfp4_cache.py` in the same directory | Persistent routing/slot buffers, storage signatures, failure state |
| `triton_mxfp4_graph.py` in the same directory | Capture/replay guards for ordinary, breakable and GPU-manager graphs |
| `triton_mxfp4_kernels.py` in the same directory | Deterministic LRU/LFU manager, remapping, byte gathers |
| `triton_mxfp4_offload.py` in the same directory | Repairs full wrapper references immediately after each layer's loading context exits |
| `vllm_expert_cache/backends/generic.py` | Dispatches MXFP4 to this adapter; retains upstream handling for other formats |
| `integration/vllm/models/deepseek_v41/amd/model.py` | Complete model integration; preserves upstream post-load/Mega-MHC methods |
| `integration/v0.34.0/vllm/models/deepseek_v41/amd/model.py` | Release-specific graph/spec model integration |
| `vllm_expert_cache/draft_residency.py` and matching DSpark `utils.py` | Scoped UVA bypass and post-sharing HIP residency check |
| `install_vllm.py` | Hash-checked model installation with backup |
| `compile_gfx1201.py` | Offline AMDGPU compilation smoke test |
| `validate_vllm.py` | Uncached eager / cached eager / cached graph generation comparison for TP1/2/4 |
| `tests/` | CPU/interpreter behavior checks and GPU/UVA qualification tests |

The remaining package files come from the reviewed upstream plugin. This is a
complete Python package; do not install two different copies of
`vllm_expert_cache` into the same interpreter.

## Install

Use the existing ROCm vLLM environment with a Triton/triton_kernels pair that
already runs the uncached model on gfx1201. This archive does not replace the
attention backend, install a ROCm stack, or add missing upstream model support.

From this extracted directory, using that environment's Python:

```bash
uv pip install --python /path/to/venv/bin/python --no-deps -e .
/path/to/venv/bin/python install_vllm.py --vllm-root /path/to/vllm --apply
```

The installer accepts either reviewed stock model or recognized earlier integration files. It refuses unknown edits and preserves earlier
backups when upgrading. Upgrade the package and model together: this model requires API 3. If your vLLM revision differs,
merge the hooks rather than replacing an unrelated revision's complete model.
Ensure the vLLM checkout you patch is the one imported by the serving interpreter.

Start with:

```bash
export EXPERT_CACHE_DISABLE=0
export EXPERT_CACHE_SLOTS=64
export EXPERT_CACHE_POLICY=lfu
export EXPERT_CACHE_DECAY=64
export VLLM_ROCM_USE_AITER_FUSION_SHARED_EXPERTS=0

vllm serve /path/to/DeepSeek-V4.1-Flash-MXFP4 \
  --tensor-parallel-size 1 \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_num_of_warmups":1}' \
  --kernel-config '{"moe_backend":"triton_unfused"}'
```

Omit `--enforce-eager` to permit graph execution. Start with decode-only graphs;
`PIECEWISE` and `FULL_AND_PIECEWISE` hooks are also implemented, subject to the
model/backend capabilities. Use `--enforce-eager` as a diagnostic fallback.
Other quantization adapters in the generic plugin still require eager mode.

Use TP2 or TP4 by changing `--tensor-parallel-size`. Keep the model's existing
attention and MoE reductions enabled. This cache adapter does not implement or
take ownership of collectives. If `VLLM_PLUGINS` is restricted, its selected
plugin names must include `expert_cache`.

`EXPERT_CACHE_SLOTS` is **per MoE layer, per rank**, not a global model-wide
budget. It must be at least the model's top-k and smaller than its expert count
to activate caching. The model rejects EP/EPLB, DP/context parallelism, DBO/ubatching, LoRA, fused shared-expert slots,
and MonoDecode/MegaMoE while caching is requested. Separate shared experts keep
their stock path. In-process weight reload/refit and sleep/wake relocation are
not supported; restart the worker when changing weights or storage placement.

## Host offloading and memory

Caching alone does not move full weights out of VRAM. With resident sources it
adds slot memory. To reclaim VRAM, use vLLM's **UVA offloader** and select the
four routed-expert parameter names:

```bash
--offload-backend uva --cpu-offload-gb <per-rank-budget> \
--cpu-offload-params w13_weight w2_weight w13_weight_scale w2_weight_scale
```

Confirm those flags against the pinned vLLM environment. Parameters must remain
GPU-readable CUDA/HIP views of pinned host storage; ordinary CPU tensors and
functional-call/prefetch offloading are rejected. Keep UVA enabled. Some layers
may remain GPU-resident if the offload budget is partial.

The loader can relocate parameters after MXFP4 conversion. The adapter rebuilds
full wrappers from the final registered parameter storage, including scales.
An earlier reference-maintenance hook also refreshes existing wrappers after
each layer's loading context exits, so stale GPU aliases do not accumulate
through the entire model load. This hook runs for the uncached UVA baseline too;
it neither arms a cache nor repeats quantization.
It never copies a stale wrapper's earlier GPU storage into cache slots. All
references and cached contents require a fixed source after the first forward.

Approximate extra slot memory is `S/E` times each layer's local converted routed
weights, scales, and any biases, plus small metadata. Loading still needs the
upstream per-layer conversion workspace. Large prefill batches use the original
full-expert path, which can be slow when sources live in host memory.

## Validation on the target machine

```bash
/path/to/venv/bin/python -m pytest tests -q
/path/to/venv/bin/python compile_gfx1201.py
/path/to/venv/bin/python validate_vllm.py --model /path/to/checkpoint --tp 1
/path/to/venv/bin/python validate_vllm.py --model /path/to/checkpoint --tp 2
/path/to/venv/bin/python validate_vllm.py --model /path/to/checkpoint --tp 4
```

To qualify speculation with the bundled DSpark model:

```bash
python validate_vllm.py --model /path/to/checkpoint --tp 2 --slots 64 \
  --speculative-config '{"method":"dspark"}'
```

This runs a target-only reference plus uncached speculative eager, cached
speculative eager, and cached speculative graph cases. It compares greedy
tokens and chosen-token logprobs. Every speculative case must report drafted
tokens, and the graph run must log a target slot replay. The JSON report gives
drafted and accepted counts per case. For native DSpark, every speculative process must also log the successful draft residency check. Size the target budget for at least one captured verification shape.

Add the same offload settings for all runs with `--engine-json`, for example
`{"max_model_len":2048,"max_num_seqs":1,"enable_prefix_caching":false,"seed":17,"offload_backend":"uva","cpu_offload_gb":32,"cpu_offload_params":["w13_weight","w2_weight","w13_weight_scale","w2_weight_scale"]}`.
Choose the memory budget for your actual model and hardware. Tests intentionally
fail if either cached subprocess never reports adapter activation, or the graph
case never reports a guarded replay containing cached MoE. Use `--graph-mode`
to repeat qualification for `PIECEWISE` or `FULL_AND_PIECEWISE`.

The end-to-end script compares greedy tokens and chosen-token log probabilities;
it does not measure full-logit agreement, model quality, or speed. Run longer
workloads and your model evaluations before relying on the adapter. Hardware-only tests cover raw kernels and public adapter graph replay with
changing routes, eviction, full-path fallback and rejected storage relocation.
The adapter test uses a weight/scale checksum; the script uses real vLLM MoE.

See `DESIGN.md` for storage bindings, cache policy, TP behavior, and graph work.

## What graphs change

Each replay executes the GPU cache manager, current-route remapping, miss gathers
and the selected MoE kernels. Routing decisions and cache misses are not frozen
at capture. Only storage addresses and shape-specialized execution are fixed.
Persistent buffers and a shared submission lane protect cache state across graph
replay and eager fallback. The adapter checks captured storage before launching
replay, because the Python MoE wrapper is not called by a graph.

A fitting route shape must be warmed once before capture. The pinned new GPU
runner does this itself; the example also requests one warmup for wrapper paths.
Cache installation occurs after final weight placement and before graph capture.
Do not mutate, reload, move or replace weight/scale/cache storage after warmup.
Enable neither sleep mode nor prefetch offloading. CUDA graph APIs here also refer
to PyTorch's ROCm graph implementation; no NVIDIA-only kernel is introduced.

Graphs are most promising when small decode calls are limited by host dispatch
and many short launches. They do not remove PCIe/UVA miss traffic. Compare
steady-state hit-heavy and miss-heavy workloads separately, including TP
collectives and the host-side storage-check overhead. No speedup is claimed.
