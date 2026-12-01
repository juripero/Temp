from types import SimpleNamespace as NS

import pytest
from vllm_expert_cache.config import settings, validate_speculation
from vllm_expert_cache.backends import triton_mxfp4_graph as hooks

from test_graph_lifecycle import Cache, Desc, Graph, Ops


def dspark(arch="DSparkV41DraftModel"):
    return NS(
        method="dspark", draft_model_config=NS(hf_config=NS(architectures=[arch]))
    )


@pytest.mark.parametrize(
    "spec", [dspark(), *[NS(method=s) for s in ("ngram", "ngram_gpu", "suffix")]]
)
def test_supported_proposers(spec):
    validate_speculation(spec)


@pytest.mark.parametrize(
    "spec", [dspark("OtherDraft"), NS(method="mtp"), NS(method="eagle3")]
)
def test_incompatible_drafts(spec):
    with pytest.raises(ValueError):
        validate_speculation(spec)


def test_target_and_draft_budgets_are_independent(monkeypatch):
    monkeypatch.setenv("EXPERT_CACHE_SLOTS", "32")
    monkeypatch.delenv("EXPERT_CACHE_DRAFT_SLOTS", raising=False)
    assert settings.slots_for(256) == 32
    assert settings.slots_for(64, role="draft") == 64
    monkeypatch.setenv("EXPERT_CACHE_SLOTS", "8")
    assert settings.slots_for(64, role="draft") == 64
    assert settings.slots_for(256) == 8


def test_draft_and_verify_can_share_descriptor_without_aliasing_graphs(monkeypatch):
    ops = Ops()
    lane = hooks.ExecutionLane(ops)
    monkeypatch.setattr(hooks, "_current_lane", lambda: lane)
    desc = Desc(8)

    class Manager:
        def __init__(self, stream):
            self.graphs = {}
            self.stream = stream

        def capture(self, factory):
            ops.current = self.stream
            factory(desc, warmup=True)("NONE")
            fn = factory(desc, warmup=False)
            ops.capture_active = True
            try:
                fn("NONE")
            finally:
                ops.capture_active = False
            self.graphs[desc] = Graph()

        def run_fullgraph(self, desc):
            self.graphs[desc].replay()

        def release_graphs(self):
            self.graphs.clear()

    hooks.patch_manager(Manager)
    target, draft = Manager("target"), Manager("draft")
    pairs = [(target, Cache(), "target"), (draft, Cache(), "draft")]
    for manager, cache, role in pairs:
        lane.register(cache, ops.stream())

        def factory(desc, warmup):
            def forward(mode):
                with lane.cache_call(cache):
                    if ops.capturing():
                        lane.active.note_slots(role)

            return forward

        manager.capture(factory)
        lease = hooks._records(manager)[desc]
        assert set(lease.caches) == {cache}
        assert lease.slot_roles == {role}
    for manager in (draft, target, draft, target):
        ops.current = manager.stream
        manager.run_fullgraph(desc)
    assert draft.graphs[desc].replays == target.graphs[desc].replays == 2
    pairs[1][1].storage_version += 1
    with pytest.raises(RuntimeError, match="storage changed"):
        draft.run_fullgraph(desc)
    target.run_fullgraph(desc)


def test_custom_proposer_alias_is_refused():
    with pytest.raises(ValueError, match="Custom speculative"):
        validate_speculation(NS(method="ngram", custom_method="private-proposer"))


@pytest.mark.parametrize("relative", ["integration", "integration/v0.34.0"])
def test_actual_model_constructor_sets_draft_and_target_budgets(relative, monkeypatch):
    """Run the delivered MoE constructor against a stub parent on both revisions."""
    import ast
    from pathlib import Path

    model = (
        Path(__file__).resolve().parents[1]
        / relative
        / "vllm/models/deepseek_v41/amd/model.py"
    )
    tree = ast.parse(model.read_text())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "DeepseekV4MoE"
    )
    init = next(
        n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
    )
    cls.body = [init]
    cfg = NS(
        hf_config=NS(
            n_routed_experts=256,
            num_experts_per_tok=6,
            num_hidden_layers=61,
            dspark_n_routed_experts=32,
            dspark_num_experts_per_tok=2,
        ),
        enforce_eager=False,
    )
    engine = NS(model_config=cfg, speculative_config=dspark())
    seen = []

    class Parent:
        def __init__(self, config, prefix):
            self.gate = NS()
            self.experts = NS(routed_experts=NS())
            self.use_mega_moe = False
            self.n_routed_experts = self.n_local_experts = (
                config.model_config.hf_config.n_routed_experts
            )

    ns = {
        "DeepseekV4MoEBase": Parent,
        "VllmConfig": object,
        "extract_layer_index": lambda prefix: int(prefix.split(".")[1]),
        "_expert_cache_settings": lambda: settings,
        "_validate_expert_cache_config": seen.append,
    }
    exec(compile(ast.Module([cls], []), str(model), "exec"), ns)
    make = ns["DeepseekV4MoE"]
    monkeypatch.setenv("EXPERT_CACHE_SLOTS", "64")
    monkeypatch.delenv("EXPERT_CACHE_DRAFT_SLOTS", raising=False)
    target = make(engine, "layers.60.ffn")
    draft = make(engine, "layers.61.ffn")
    assert target._expert_cache_requested and target._expert_cache_slots == 64
    assert not draft._expert_cache_requested and draft.n_routed_experts == 32
    draft = make(engine, "layers.62.ffn")
    assert not draft._expert_cache_requested and draft._expert_cache_slots == 32
    assert draft.experts.routed_experts._expert_cache_role == "draft"
    assert (
        cfg.hf_config.n_routed_experts == 256 and cfg.hf_config.num_experts_per_tok == 6
    )
    assert len(seen) == 1


def test_offloader_bypass_is_limited_to_draft_context():
    from contextvars import Context
    from vllm_expert_cache import draft_residency as residency

    class UVA:
        def wrap_modules(self, modules_generator, prefix=""):
            return [f"host:{m}" for m in modules_generator]

    residency._install_uva_bypass(UVA)
    offloader = UVA()
    token = residency._draft_load.set(True)
    try:
        assert offloader.wrap_modules(iter(["draft"])) == ["draft"]
        assert Context().run(offloader.wrap_modules, iter(["target"])) == [
            "host:target"
        ]
    finally:
        residency._draft_load.reset(token)
    assert offloader.wrap_modules(iter(["target"])) == ["host:target"]


@pytest.mark.parametrize("placement", [(1, 0, 0), (2, 1, 0), (2, 0, 1)])
def test_draft_audit_rejects_host_managed_or_peer_memory(placement):
    from vllm_expert_cache.draft_residency import audit_parameters

    p = NS(device=NS(type="cuda", index=0), data_ptr=lambda: 123, numel=lambda: 32)
    draft = NS(
        named_modules=lambda: [], named_parameters=lambda: [("lm_head.weight", p)]
    )

    def read(ptr, attr):
        return dict(zip((2, 8, 9), placement))[attr]

    with pytest.raises(RuntimeError, match="lm_head.weight"):
        audit_parameters(draft, 0, read, 2)


def test_draft_audit_checks_shared_params_and_deduplicates_aliases():
    from vllm_expert_cache.draft_residency import audit_parameters

    p = NS(device=NS(type="cuda", index=1), data_ptr=lambda: 123, numel=lambda: 32)
    draft = NS(
        named_modules=lambda: [],
        named_parameters=lambda: [("embed.weight", p), ("lm_head.weight", p)],
    )
    assert (
        audit_parameters(draft, 1, lambda ptr, attr: {2: 2, 8: 0, 9: 1}[attr], 2) == 1
    )
    p._vllm_is_uva_offloaded = True
    with pytest.raises(RuntimeError, match="UVA"):
        audit_parameters(draft, 1, lambda *_: None, 2)


def test_native_hip_draft_residency_probe_on_device_and_mapped_host():
    import torch
    from vllm_expert_cache.draft_residency import _hip_reader, audit_parameters

    if not torch.version.hip or not torch.cuda.is_available():
        pytest.skip("requires a ROCm GPU and vLLM UVA mapping")
    from vllm.utils.torch_utils import get_accelerator_view_from_cpu_tensor

    gpu = torch.cuda.current_device()
    model = torch.nn.Linear(4, 4, device=torch.device("cuda", gpu))
    reader, device_type = _hip_reader()
    assert audit_parameters(model, gpu, reader, device_type) == 2
    host = torch.empty((4, 4), dtype=model.weight.dtype, pin_memory=True)
    mapped = get_accelerator_view_from_cpu_tensor(host)
    # Deliberately lack the vLLM marker: this must be caught by the HIP query.
    model.weight = torch.nn.Parameter(mapped, requires_grad=False)
    with pytest.raises(RuntimeError, match="weight"):
        audit_parameters(model, gpu, reader, device_type)
