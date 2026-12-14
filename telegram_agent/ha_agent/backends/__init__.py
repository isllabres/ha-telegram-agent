from __future__ import annotations

from ..config import Config
from ..ha_client import HAClient
from ..tools import ToolRegistry
from .base import Backend, BackendError

__all__ = ["Backend", "BackendError", "make_backend"]


def make_backend(cfg: Config, ha: HAClient, registry: ToolRegistry) -> Backend:
    if cfg.llm_backend == "claude":
        from .claude_sdk import ClaudeBackend  # import diferido: el SDK es pesado

        return ClaudeBackend(cfg, ha, registry)
    from .openai_compat import OpenAIBackend

    return OpenAIBackend(cfg, ha, registry)
