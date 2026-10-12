"""Backend registry: config `backend.kind` -> implementation class.

To add a backend (e.g. vLLM in Phase 2): write a ModelServerBackend subclass in
its own module and add it to BACKENDS. The rest of the code depends only on the
ModelServerBackend interface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pas.backends.base import ModelServerBackend
from pas.backends.llamacpp import LlamaCppBackend
from pas.util import PasError

if TYPE_CHECKING:
    from pas.config import Config

BACKENDS: dict[str, type[ModelServerBackend]] = {b.name: b for b in (LlamaCppBackend,)}


def get_backend(cfg: Config) -> ModelServerBackend:
    try:
        return BACKENDS[cfg.backend.kind](cfg)
    except KeyError:
        raise PasError(f"unknown backend.kind: {cfg.backend.kind!r} (available: {', '.join(BACKENDS)})") from None
