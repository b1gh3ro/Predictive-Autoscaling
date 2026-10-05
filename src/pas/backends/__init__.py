"""Backend registry: config `backend.kind` -> implementation class."""

from pas.backends.base import ModelServerBackend
from pas.config import Config
from pas.util import PasError


def get_backend(cfg: Config) -> ModelServerBackend:
    kind = cfg.backend.kind
    if kind == "llamacpp":
        from pas.backends.llamacpp import LlamaCppBackend

        return LlamaCppBackend(cfg)
    # "vllm" and "sglang" are added in Phase 2. Only this registry and a new
    # module change; the rest of the code depends only on ModelServerBackend.
    raise PasError(f"unknown backend.kind: {kind!r} (available: llamacpp)")
