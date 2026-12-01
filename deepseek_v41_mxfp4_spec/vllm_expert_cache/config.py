"""Runtime configuration, all via environment variables."""

from __future__ import annotations

import os


class _Settings:
    @property
    def disabled(self) -> bool:
        return os.environ.get("EXPERT_CACHE_DISABLE", "0") == "1"

    @property
    def slots(self) -> int | None:
        """Absolute slot count, if set."""
        v = os.environ.get("EXPERT_CACHE_SLOTS")
        return int(v) if v else None

    @property
    def fraction(self) -> float:
        """Fraction of experts to keep resident when EXPERT_CACHE_SLOTS is unset."""
        return float(os.environ.get("EXPERT_CACHE_FRACTION", "0.5"))

    @property
    def policy(self) -> str:
        """Replacement policy: 'lfu' (frequency with decay, default) or 'lru' (recency).

        LFU fetches 11-26% fewer experts across budgets and workloads; both rules are
        validated bit-exactly against the reference model in tests/test_policy.py.
        """
        return os.environ.get("EXPERT_CACHE_POLICY", "lfu").strip().lower()

    @property
    def policy_code(self) -> int:
        return {"lru": 0, "lfu": 1}.get(self.policy, 0)

    @property
    def decay(self) -> int:
        """LFU only: halve every N steps so stale-hot experts age out. 0 disables."""
        return int(os.environ.get("EXPERT_CACHE_DECAY", "64"))

    def slots_for(self, num_experts: int, *, role: str = "target") -> int:
        if role == "draft":
            # The draft reads its complete resident expert bank directly.
            return num_experts
        n = self.slots if self.slots is not None else round(num_experts * self.fraction)
        return max(1, min(int(n), num_experts))


settings = _Settings()


def validate_speculation(spec) -> None:
    """Accept proposers whose model loading and graph paths this adapter handles."""
    method = spec.method
    if getattr(spec, "custom_method", None):
        raise ValueError("Custom speculative implementations require an adapter review")
    if method not in {"dspark", "ngram", "ngram_gpu", "suffix"}:
        raise ValueError(
            f"Unsupported expert-cache speculative method {method!r}. DeepSeek "
            "V4.1's built-in draft uses 'dspark'. Lookup proposers supported: "
            "'ngram', 'ngram_gpu', 'suffix'."
        )
    if method == "dspark":
        draft = getattr(spec, "draft_model_config", None)
        arches = getattr(getattr(draft, "hf_config", None), "architectures", ()) or ()
        if "DSparkV41DraftModel" not in arches:
            raise ValueError("Expected the native DSparkV41DraftModel draft architecture")
