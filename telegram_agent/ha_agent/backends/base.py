from __future__ import annotations

from typing import Protocol

from ..tools import ChatContext


class BackendError(Exception):
    """Error del proveedor de LLM que se muestra al usuario."""


class Backend(Protocol):
    async def ask(self, ctx: ChatContext, text: str) -> str: ...

    async def reset(self, chat_id: int) -> None: ...

    async def close(self) -> None: ...
