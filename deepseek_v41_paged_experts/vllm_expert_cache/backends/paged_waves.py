"""Rank-local paged execution for DeepSeek's finalized modular MXFP4 experts."""

from __future__ import annotations

import torch


def graph_row_limit(config):
    """Shapes potentially captured must use the same schedule during warmup."""
    if config.model_config.enforce_eager:
        return 0
    compilation = getattr(config, "compilation_config", None)
    mode = getattr(getattr(compilation, "cudagraph_mode", None), "name", None)
    if mode == "NONE":
        return 0
    if mode == "FULL_DECODE_ONLY":
        maximum = getattr(compilation, "max_cudagraph_capture_size", None)
        if isinstance(maximum, int) and maximum > 0:
            return maximum
    # Unknown bounds, piecewise captures, and any other graph configuration.
    return None


def expert_groups(counts, resident, capacity):
    """Consume all current hits before replacing slots for later groups."""
    if capacity < 1:
        raise ValueError("Positive expert slot capacity required")
    hits, misses = [], []
    resident = set(resident)
    for expert, n in enumerate(counts):
        if n:
            (hits if expert in resident else misses).append(expert)
    order = hits + misses
    return [order[i : i + capacity] for i in range(0, len(order), capacity)]


def token_waves(cache, run, x, weights, ids):
    """A fixed number of launches per descriptor; each token is combined once."""
    rows = cache.S // ids.shape[1]
    if not rows:
        raise ValueError("The slot budget must cover the top-k of one token")
    out = torch.empty_like(x)
    for start in range(0, x.shape[0], rows):
        span = slice(start, start + rows)
        mapped = cache.refresh(ids[span])
        out[span].copy_(run(x[span], weights[span], mapped))
    return out


def expert_waves(cache, run, x, weights, ids, route_chunk):
    """Eager prefill: group active experts, run valid (token,expert) pairs once.

    Sorted flat positions retain both source-token and source-router-weight
    identity. Limiting compacted rows bounds transient activation workspaces.
    The slot cache, including replacement scores, stays authoritative on device.
    """
    if ids.is_cuda and torch.cuda.is_current_stream_capturing():
        raise RuntimeError("Host-planned expert waves cannot run during graph capture")
    experts, topk = cache.E, ids.shape[1]
    flat = ids.reshape(-1).long()
    safe = torch.where((flat >= 0) & (flat < experts), flat, experts)
    counts = torch.zeros(experts + 1, device=x.device, dtype=torch.int32)
    counts.scatter_add_(0, safe, torch.ones_like(safe, dtype=counts.dtype))
    # One D2H planning read (including the cache state left by graph replay).
    info = torch.cat((counts[:experts], cache.slot_expert)).tolist()
    groups = expert_groups(info[:experts], info[experts:], cache.S)
    acc = torch.zeros(x.shape, dtype=torch.float32, device=x.device)
    if not groups:
        return acc.to(x.dtype)
    wave_of = [len(groups)] * (experts + 1)
    for wave, group in enumerate(groups):
        for expert in group:
            wave_of[expert] = wave
    device_wave = torch.tensor(wave_of, dtype=torch.int32, device=x.device)
    positions = torch.argsort(device_wave[safe], stable=True)
    flat_weights = weights.reshape(-1)
    begin = 0
    for group in groups:
        # Only the resident slot table is consulted after this refresh. Every
        # expert in the wave is protected through the last chunk on this stream.
        request = torch.tensor(group, device=x.device, dtype=ids.dtype).view(1, -1)
        cache.refresh(request)
        end = begin + sum(info[e] for e in group)
        for start in range(begin, end, route_chunk):
            pos = positions[start : min(start + route_chunk, end)]
            tokens = pos // topk
            mapped = cache.table[safe[pos]].to(ids.dtype).reshape(-1, 1)
            local = run(x.index_select(0, tokens), flat_weights[pos, None], mapped)
            acc.index_add_(0, tokens, local.float())
        begin = end
    return acc.to(x.dtype)
