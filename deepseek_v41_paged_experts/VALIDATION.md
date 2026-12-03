# Validation

## Results for this package

| Check | Result |
|---|---|
| Python 3.12.16, CPU PyTorch 2.15.0, Triton 3.8.0, companion triton_kernels 3.8 | 97 tests passed, 7 hardware tests skipped with TRITON_INTERPRET=1 |
| Numerical CPU reference | Simulated TP1/2/4/8 gate/up/down projections with uneven routes, masked rows, duplicates, noncontiguous gate weights, evictions and both wide schedules agree with the unsharded projection within test tolerance |
| Interpreter and binding tests | LRU and LFU manager state, compact miss destinations, zero-miss copy, byte tails, transposed slabs, W13/W2 precision binding, prefill followed by decode, and mocked capture ownership exercised |
| AMDGPU cross-compilation | Triton produced gfx1201 HSACO for four manager signatures and the compacted gather kernel. Details are in gfx1201_compile_report.json |
| Source installation | Dry run, apply and repeat-apply checked against fresh copies of the AMD model and DSpark loader from both pinned vLLM revisions. Unit tests also inject a second-file write failure and check rollback |
| Packaging | Plugin wheel build succeeded. The downloadable source zip also contains the model integration, installer and tests |
| Hardware status | A ROCm device and the checkpoint were unavailable here. Actual MXFP4 GEMMs, HIP graph replay, UVA bandwidth, distributed TP collectives and DSpark generation require on-target qualification |

The TP8 worker test also runs eight independent CPU processes with the Flash-1017 intermediate width of 2304, six routes per token and a small synthetic hidden dimension. Each process pages its own 288-channel shard, starting from a different resident set. For each wide schedule, the sum of all eight partial outputs is checked against the full projection. This is a shared-memory numeric check. RCCL, real MXFP4 layout/padding, checkpoint loading and HIP graphs require the hardware run below.

The 0.5.1 update also corrects an indentation error in the 0.5.0 checkpoint validation driver. A regression test invokes the TP8 driver and checks all three worker command lines and the result report using simulated worker output.

The CPU projection test uses an independent floating-point MoE and sums the simulated TP shards. The wrapper tests use checksums that read the rebound packed weights and scales. These tests catch routing and layout mistakes, but neither measures production MXFP4 precision on a GPU.

## Repeat the tests

In the serving environment install pytest. For CPU-only validation, use PyTorch, Triton, NumPy and the matching triton_kernels package. A source-only triton_kernels checkout can be added with TRITON_KERNELS_SRC pointing to the directory containing its inner triton_kernels package. Check the skip report if optional modules are missing.

```bash
TRITON_INTERPRET=1 python -m pytest -q -rs tests
python compile_gfx1201.py
```

On gfx1201 run again with native Triton to exercise the mapped-host gather, an eager expert-grouped forward, graph replay with route changes, source-relocation rejection and draft pointer-audit tests.

```bash
unset TRITON_INTERPRET
python -m pytest -q -rs tests
```

## Compare generations using an actual checkpoint

Use the same checkpoint, offload budget and parameter filters for baseline and paged cases. The example uses the MODEL and CPU_OFFLOAD_GIB environment variables from the README. Set the strict UVA flag to confirm placement in this capacity test.

```bash
export EXPERT_CACHE_REQUIRE_UVA=1
ENGINE_ARGS="$(python -c 'import json,sys; print(json.dumps(dict(max_model_len=2048,max_num_seqs=1,enable_prefix_caching=False,seed=17,offload_backend="uva",cpu_offload_gb=float(sys.argv[1]),cpu_offload_params=["w13_weight","w2_weight","w13_weight_scale","w2_weight_scale"])))' "$CPU_OFFLOAD_GIB")"
python validate_vllm.py --model "$MODEL" --tp 4 --slots 64 --engine-json "$ENGINE_ARGS"
python validate_vllm.py --model "$MODEL" --tp 4 --slots 64 --engine-json "$ENGINE_ARGS" \
  --speculative-config '{"method":"dspark"}' --results-dir validation-dspark-tp4
```

For eight gfx1201 devices use the same baseline and paging flags with the eight-rank comparison:

```bash
python validate_vllm.py --model "$MODEL" --tp 8 --slots 64 --engine-json "$ENGINE_ARGS" --results-dir validation-tp8
```

Use TP1 or TP2 in the same commands for those configurations. The harness starts fresh vLLM processes for uncached eager, paged eager and paged graph runs. A DSpark comparison adds a target-only run. It checks exact greedy token IDs, finite chosen-token log probabilities within a configurable absolute tolerance (default 0.03), an expert-grouped wide forward in cached eager, and a guarded slot-using graph replay for the graph case. Speculative cases must actually draft tokens. For DSpark the loader must report successful VRAM residency.

The default prompt set includes a long prompt to exercise wide prefill. With a custom prompt list and scheduler limits, ensure at least one eager routed call has more entries than the slot budget. A greedy mismatch near a token tie merits inspection of the logits. Save the JSON records and worker logs for each TP setting.

For serving performance, compare the same prompt and concurrency distributions under UVA-only and paged runs. Record peak VRAM, pinned host memory, time to first token and inter-token latency at cold and warm cache states. Include a fully resident reference when it fits. Report PCIe utilization and memory placement alongside throughput.
