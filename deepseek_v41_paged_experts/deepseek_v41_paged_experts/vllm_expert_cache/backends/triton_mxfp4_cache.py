"""Fixed-size device cache with same-stream manager, fused gathers, and MoE launches."""

from __future__ import annotations

from contextlib import contextmanager

import torch

from ..config import settings
from .triton_mxfp4_layout import (
    empty_slots,
    expert_slab,
    is_vec16_aligned,
    physical_bytes,
    physical_i32,
)


class TritonSlotCache:
    def __init__(self, owner, names, experts: int, slots: int):
        self.owner, self.names, self.E, self.S = owner, list(names), experts, slots
        if not 0 < slots < experts or slots > 4096:
            raise ValueError("Expected 0 < slots < experts and slots <= 4096")
        self.device = getattr(owner, self.names[0]).device
        self.slots = {
            name: empty_slots(getattr(owner, name), experts, slots)
            for name in self.names
        }
        # Zero every slot at init so no kernel can ever observe stale VRAM garbage.
        for tensor in self.slots.values():
            tensor.zero_()
        kw = {"device": self.device}
        self.table = torch.full((experts,), -1, dtype=torch.int32, **kw)
        self.slot_expert = torch.full((slots,), -1, dtype=torch.int32, **kw)
        self.scores = torch.zeros(slots, dtype=torch.int64, **kw)
        self.step = torch.zeros((), dtype=torch.int64, **kw)
        self.miss = torch.full((slots,), -1, dtype=torch.int32, **kw)
        self.miss_slots = torch.empty(slots, dtype=torch.int32, **kw)
        self.n_miss = torch.zeros((), dtype=torch.int32, **kw)
        if settings.policy not in ("lru", "lfu") or settings.decay < 0:
            raise ValueError("Expected policy lru/lfu and nonnegative decay")
        self.policy, self.decay = settings.policy_code, settings.decay
        # These buffers are allocated before capture, outside graph-private pools.
        self.route_input = torch.empty(slots, dtype=torch.int32, **kw)
        self.route_output32 = torch.empty(slots, dtype=torch.int32, **kw)
        self.route_output64 = torch.empty(slots, dtype=torch.int64, **kw)
        self._source_bytes = {}
        self._source_i32 = {}
        self._slot_bytes = {name: physical_bytes(t) for name, t in self.slots.items()}
        self._slot_i32 = {
            name: physical_i32(t)
            for name, t in self.slots.items()
            if is_vec16_aligned(t)
        }
        self._slab_bytes = {
            name: expert_slab(getattr(owner, name), self.E)
            * getattr(owner, name).element_size()
            for name in self.names
        }
        self._warm_keys = set()
        self.started = False
        self.failed = False
        self._prepare_sources()
        from .triton_mxfp4_graph import register

        register(self)

    def fits(self, ids):
        return ids.numel() <= self.S

    @contextmanager
    def invocation(self):
        with torch.cuda.device(self.device), self.execution_lane.cache_call(self):
            yield
            # A first-call full-path fallback must freeze views too, before any
            # later graph records the cache's persistent-storage signature.
            self._prepare_sources()

    def _prepare_sources(self):
        if not self._source_bytes or not self.started:
            self._source_bytes = {}
            self._source_i32 = {}
            for name in self.names:
                tensor = getattr(self.owner, name)
                self._source_bytes[name] = physical_bytes(tensor)
                if is_vec16_aligned(tensor) and name in self._slot_i32:
                    self._source_i32[name] = physical_i32(tensor)

    @staticmethod
    def _signature(tensor):
        return (
            id(tensor),
            tensor.data_ptr(),
            tuple(tensor.shape),
            tuple(tensor.stride()),
            tensor.dtype,
            tensor.device,
        )

    def graph_signature(self):
        tensors = [(name, getattr(self.owner, name)) for name in self.names]
        tensors += [("slot:" + name, value) for name, value in self.slots.items()]
        tensors += [
            (name, getattr(self, name))
            for name in (
                "table",
                "slot_expert",
                "scores",
                "step",
                "miss",
                "n_miss",
                "miss_slots",
                "route_input",
                "route_output32",
                "route_output64",
            )
        ]
        tensors += [
            ("source-view:" + name, value) for name, value in self._source_bytes.items()
        ]
        tensors += [
            ("source-i32:" + name, value) for name, value in self._source_i32.items()
        ]
        binding = getattr(self, "binding", None)
        if binding is not None:
            tensors += binding.graph_tensors()
        return tuple((name, self._signature(value)) for name, value in tensors)

    def _launch_gathers(self):
        import triton

        from .triton_mxfp4_kernels import gather, gather_fused4

        remaining = list(self.names)
        if len(remaining) >= 4:
            fused = remaining[:4]
            remaining = remaining[4:]
            use_i32 = all(name in self._source_i32 for name in fused)
            if use_i32:
                src_views = [self._source_i32[n] for n in fused]
                dst_views = [self._slot_i32[n] for n in fused]
                slabs = [self._slab_bytes[n] // 4 for n in fused]
                block = 1024  # 4096 bytes/tile, 16-byte aligned i32 vectors
            else:
                src_views = [self._source_bytes[n] for n in fused]
                dst_views = [self._slot_bytes[n] for n in fused]
                slabs = [self._slab_bytes[n] for n in fused]
                block = 4096
            total_tiles = sum(triton.cdiv(slab, block) for slab in slabs)
            programs = min(128, self.S * total_tiles)
            gather_fused4[(programs,)](
                src_views[0],
                dst_views[0],
                src_views[1],
                dst_views[1],
                src_views[2],
                dst_views[2],
                src_views[3],
                dst_views[3],
                self.miss,
                self.n_miss,
                self.miss_slots,
                slabs[0],
                slabs[1],
                slabs[2],
                slabs[3],
                block,
                num_warps=4,
            )
        for name in remaining:
            if name in self._source_i32:
                src = self._source_i32[name]
                dst = self._slot_i32[name]
                slab = self._slab_bytes[name] // 4
                block = 1024
            else:
                src = self._source_bytes[name]
                dst = self._slot_bytes[name]
                slab = self._slab_bytes[name]
                block = 4096
            programs = min(128, self.S * triton.cdiv(slab, block))
            gather[(programs,)](
                src,
                dst,
                self.miss,
                self.n_miss,
                self.miss_slots,
                slab,
                block,
                num_warps=4,
            )

    def refresh(self, ids):
        import triton

        from .triton_mxfp4_kernels import manage, manage_num_warps

        if ids.device != self.device or ids.dtype not in (torch.int32, torch.int64):
            raise ValueError("Routing IDs must be int32/int64 on the weight device")
        if ids.ndim != 2 or not self.fits(ids):
            raise ValueError(
                "refresh requires a fitting [tokens, top_k] routing tensor"
            )
        key = (tuple(ids.shape), ids.dtype)
        capturing = torch.cuda.is_current_stream_capturing()
        if capturing and key not in self._warm_keys:
            raise RuntimeError(
                "Warm up the exact MoE routing shape once before capture; "
                "set cudagraph_num_of_warmups=1 for wrapper-based capture."
            )
        if capturing and self.execution_lane.active is not None:
            self.execution_lane.active.note_slots(
                getattr(self.owner, "_expert_cache_role", "target")
            )
        self._prepare_sources()
        source_ids = self.route_input[: ids.numel()].view(ids.shape)
        source_ids.copy_(ids)
        output = (
            self.route_output32 if ids.dtype == torch.int32 else self.route_output64
        )
        mapped = output[: ids.numel()].view(ids.shape)
        block = triton.next_power_of_2(self.S)
        manage[(1,)](
            source_ids,
            mapped,
            self.table,
            self.slot_expert,
            self.scores,
            self.step,
            self.miss,
            self.n_miss,
            self.miss_slots,
            self.E,
            self.S,
            ids.numel(),
            block,
            self.policy,
            self.decay,
            num_warps=manage_num_warps(block),
        )
        self._launch_gathers()
        if not capturing:
            self._warm_keys.add(key)
        return mapped
