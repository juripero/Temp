"""Post-load plugin entry point. Only target layers marked by the AMD integration are armed."""

import sys
from functools import wraps

from ..config import settings
from . import triton_mxfp4

_installed = False


def arm(layer, method, logger):
    if settings.disabled:
        return False
    if not triton_mxfp4.matches(method):
        raise NotImplementedError("No cache adapter for this MoE backend")
    return triton_mxfp4.arm(layer, method, logger)


def arm_target_layers(model, logger):
    methods = set()
    count = 0
    for module in model.modules():
        if not getattr(module, "_expert_cache_triton_preflight", False):
            continue
        method = module.quant_method
        if id(method) in methods:
            raise RuntimeError("Quantization method shared between paged expert layers")
        methods.add(id(method))
        if not arm(module, method, logger):
            raise RuntimeError("Requested DeepSeek paged expert layer did not arm")
        count += 1
    if count:
        logger.info(
            "expert-cache: armed %d DeepSeek paged target layers on this worker", count
        )


def install(logger):
    global _installed
    if _installed:
        return True
    from vllm.model_executor.model_loader import utils as loader_utils

    original = loader_utils.process_weights_after_loading

    @wraps(original)
    def process_weights_after_loading(model, model_config, target_device):
        caches = [getattr(m, "_expert_cache", None) for m in model.modules()]
        if any(c is not None for c in caches):
            for cache in caches:
                if cache is not None:
                    cache.failed = True
            for module in model.modules():
                if getattr(module, "_expert_cache_requested", False):
                    module._expert_cache_invalid = True
            raise RuntimeError(
                "Weight reload with paged experts requires a worker restart"
            )
        result = original(model, model_config, target_device)
        if not settings.disabled:
            arm_target_layers(model, logger)
        return result

    # base_loader and third-party loaders can already hold the imported function.
    for module in list(sys.modules.values()):
        if (
            module is not None
            and getattr(module, "process_weights_after_loading", None) is original
        ):
            module.process_weights_after_loading = process_weights_after_loading
    loader_utils.process_weights_after_loading = process_weights_after_loading
    _installed = True
    return True
