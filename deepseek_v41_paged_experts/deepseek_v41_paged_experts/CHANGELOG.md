# Changelog

## `0.5.2+gfx1201.paged`

### Correctness & Graph-Safety Fixes
* **Eager prefill scheduling under `FULL_DECODE_ONLY`:** Added `graph_mode_name()` and `should_use_expert_waves()` in `paged_waves.py`, wired `_expert_cache_graph_mode` in both `model.py` integrations, and checked `ExecutionLane.in_capture_flow()` plus `forward_context.cudagraph_runtime_mode == NONE`. Eager prefills with `rows <= max_cudagraph_capture_size` (vLLM default 512) now execute `expert_waves` instead of falling into thrashing `token_waves`, while warmup and graph capture still stay on `token_waves`.
* **Wrapper capture stream adoption & lease guards:** Updated `ExecutionLane.cache_call()` in `triton_mxfp4_graph.py` to adopt the single internal side capture stream created by `torch.cuda.graph()` inside `CUDAGraphWrapper` / `BreakableCUDAGraphWrapper` captures (fencing it on root scope exit) while still rejecting any second unjoined auxiliary stream. Guarded lease registration against warmup-only calls where `entry.cudagraph` / `entry.capture` is `None`.
* **Explicit `shared_experts` guard on wide waves:** `triton_mxfp4.py` now raises `NotImplementedError` if a non-`None` `shared_experts` or `shared_experts_input` is passed into a multi-wave (`expert_waves` / `token_waves`) call instead of silently dropping it.
* **Non-poisoning pre-launch validation:** Moved input device/shape/dtype checks, empty-batch handling, wide-wave `shared_experts` checks, and missing-warmup checks ahead of `cache.invocation()` so caller validation errors never latch `cache.failed = True`.
* **Complete slot expert-count rebinding:** `validate_layout()` verifies `local_num_experts == global_num_experts`, and `Binding.slots_bound()` temporarily rebinds and restores both `layer.global_num_experts` and `layer.local_num_experts` to `S`.
* **Graceful DSpark & offloader fallback:** Wrapped `vllm_expert_cache` import in both `dspark/utils.py` integrations with a `ModuleNotFoundError` guard matching `model.py`, and allowed `load_resident_draft()` to pass through when `EXPERT_CACHE_DISABLE=1` and sleep mode or a non-UVA/non-Noop offloader is active.

### `gfx1201` Performance Optimizations
* **Prefill chunk locality:** `expert_waves()` now sorts valid route positions by `(wave, expert)` instead of `wave` alone so each `route_chunk` hits only a small contiguous subset of experts, drastically reducing repeated VRAM weight reads per wave.
* **Post-prefill decode residency:** `expert_groups()` sorts active misses by ascending `(token_count, expert_id)` so the hottest prompt experts land in the final wave and remain resident with the freshest LRU scores when decode starts.
* **Single H2D wave-list upload:** `expert_waves()` transfers all wave refresh expert lists in a single host-to-device tensor copy instead of one small transfer per wave.
* **Wave32 runtime-`R` `manage` kernel:** Made `R` a runtime `int32` parameter (eliminating per-wave-length Triton JIT compile stalls) and added `manage_num_warps(B)` selecting `num_warps=1` (single `gfx1201` wave32) for `B <= 128` to keep reductions in-wave without cross-wave LDS `s_barrier` overhead.
* **Fused vectorized `gather_fused4` kernel:** Fused `w13_weight`, `w2_weight`, `w13_weight_scale`, and `w2_weight_scale` into a single persistent grid launch (2 launches/layer instead of 5), added 16-byte-aligned `int32` slab views (`is_vec16_aligned()` / `physical_i32()`) with automatic `uint8` tail fallback, and set `eviction_policy="evict_first"` on host UVA source loads to avoid polluting RDNA 4's 64 MB Infinity Cache (MALL).

### Operational & Tooling Improvements
* Zeroed all `S` slots at initialization (`tensor.zero_()`) in `TritonSlotCache`.
* Aggregated per-worker startup logs into one `INFO` summary in `arm_target_layers()`, moving per-layer details to `DEBUG`.
* Normalized `/proc/self/maps` paths via `os.path.realpath` (stripping `" (deleted)"`) in `draft_residency._extract_hip_library_paths()`.
* Included actual `triton_kernels` version string in `_runtime_check()` error messages.
* Added v0.5.1 integration SHA-256 digests to `install_vllm.py` for clean in-place upgrades, updated `compile_gfx1201.py` for runtime-`R` `manage` and `gather_fused4`, documented Engram co-residency and `max_cudagraph_capture_size`, and shipped a standalone `tests/` unit-test suite.
