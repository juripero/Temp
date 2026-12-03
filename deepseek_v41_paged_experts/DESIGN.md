# Expert residency and execution

## What is ported

SGLang uses a complete host expert store, a smaller GPU slot bank, route remapping, a device-managed decode path, and distinct-expert waves for batches larger than the bank. This vLLM implementation uses vLLM’s existing UVA loader as the host store and its MXFP4 Triton method as the expert executor. There is no SGLang runtime dependency. It reuses storage binding, graph lifecycle and DSpark residency infrastructure from the earlier DeepSeek vLLM adapter.

| Stage | Work and transfer |
|---|---|
| Load | vLLM performs checkpoint loading and quantization. Final expert-major parameter views and nested Triton weight/precision views are reconciled after conversion. The plugin allocates S local GPU slots for W13, W2, both scales, and any supported biases. |
| One wave | For routed rows × top-k ≤ S, one GPU manager protects all needed hits, selects victims, emits compact miss destinations, and maps global IDs to slot IDs. A bounded grid per tensor copies physical slab bytes only for actual misses. The stock expert method consumes the mapped IDs. |
| Wide eager prefill | One histogram/residency readback determines the touched experts. Residents run first. Distinct experts are divided into groups of at most S. A stable sort buckets valid route positions by group. The plugin pages each group once and runs compact top-k-one projections with the original gate weight for each pair. FP32 accumulation combines contributions by original token, then casts to the hidden-state dtype. Padding produces zero contribution. |
| Wide graph-shaped call | Fixed contiguous token waves contain at most floor(S/top-k) rows. Each token retains its full top-k and original ordering. The shape determines the captured launch sequence. On replay the actual route IDs still choose the experts and misses on the GPU. Reuse distances spanning token waves can cause refetches. |
| TP | Every worker pages its own intermediate-dimension shards. vLLM’s outer runner computes shared experts once for the original batch and performs the normal TP combine. The pager adds zero peer collectives. |

The eager path reads one small vector of E counts and S resident IDs per wide layer invocation. Position sorting, activation gathers and output accumulation run on the GPU. Compacted calls may select different GEMM shapes, round individual routed contributions, and accumulate FP32 values in a different order from stock. Compare with numeric tolerances and a checkpoint-level greedy test. The guarantee on fetching each missing expert once applies to a single eager expert-grouped call. It does not extend across scheduler chunks, layers or graph token waves.

## How the schedule is chosen

For example, S=64 and top-k=6 allow ten complete token rows in one wave. A captured 12-row descriptor takes two token waves of ten and two. An eager 512-row prompt touching 140 distinct experts takes three residency groups. Each group can use several projection launches according to the configured route chunk size and number of assignments.

With enforce-eager or graph mode NONE, wide calls always use expert grouping. With FULL_DECODE_ONLY and a known maximum capture size, wide calls above that row bound also use expert grouping. Wide calls within it use fixed token waves even during warmup so the warmed routing shapes match capture. Other graph configurations or unknown bounds conservatively use token waves for all wide calls. Piecewise capture of large prefills can consequently record many launches. The eager host planner raises if invoked inside an actual GPU capture.

## Weight bindings and synchronization

The paging unit holds the physical expert-major bytes of the finalized local W13 and W2 and their matching scales. Dense within-expert transposes preserve their original strides. Swizzled or overlapping layouts and unrecognized auxiliary quantization fields are rejected. Rebinding includes the layer’s registered parameters, both Triton weight wrappers, both precision descriptors, the method quant config, and the fused-experts quant config. The binding is restored on exceptions. Source and slot addresses stay stable for graph replay.

All page-in work and its consumer run in order on the current device stream. The device manager reserves hits before selecting victims and assigns one miss destination per previously absent valid expert. Gather programs walk only the tiles of the compacted miss list. A zero-miss call still launches a manager and gathers. It performs zero expert payload copies. A per-device submission lock, stream events and capture/replay leases order reusable buffers across calls. Reloading weights requires worker restart. The host planner only runs while the same execution lane owns the cache.

DeepSeek’s shared-expert callback may be attached to the outer runner. The adapter validates the synchronous local NoDPEP prepare/finalize implementation and output-side routing weights before arming. For multiple waves it passes only the local routed computations to the stock method. Shared computation, routing decisions, output scaling external to the stock method, TP communication and speculative acceptance remain owned by vLLM.

## Capacity and performance

For layer l on rank r, let B be the sum of the actual per-expert byte spans of its local packed weights, scales and mirrored biases. Its GPU slot storage is S × B; a cold eager prefill missing M distinct experts transfers M × B from backing storage when all those sources are host-backed. A full host bank still holds E × B. Sum across layers and ranks when budgeting node RAM. Add non-routed weights, the complete local draft if present, KV cache, graph pools, projection workspaces and upstream loader conversion peaks separately. Wide eager prefill also needs an FP32 [tokens,hidden] accumulator, route indices and the active projection chunk.

Tuning trades GPU memory for fewer misses. With shared PCIe or host memory channels, simultaneous misses on multiple TP ranks can compete for bandwidth. An all-resident vLLM baseline, a UVA-only baseline and paged execution answer different questions about VRAM and throughput. Measure prefill and decode separately; the package includes no hardware throughput claim.
