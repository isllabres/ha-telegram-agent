"""Backend Claude vía Claude Agent SDK.

Funciona con tu suscripción de Claude (token de `claude setup-token`) o con una API key.
Cada chat tiene su propio proceso de Claude Code, propiedad de una única tarea asyncio
(el SDK no admite usar un cliente desde tareas distintas). Las herramientas integradas de
Claude Code (Bash, ficheros, web…) están desactivadas: solo existen las de Home Assistant.
"""

from __future__ import annotations

import asyncio
import json
import os
import logging
import shutil
from pathlib import Path

import claude_agent_sdk

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SdkMcpTool,
    TextBlock,
    create_sdk_mcp_server,
)

from ..config import Config
from ..ha_client import HAClient
from ..prompts import build_system_prompt
from ..tools import ChatContext, ToolRegistry, ToolSpec
from .base import BackendError

log = logging.getLogger(__name__)

WORKDIR = Path("/tmp/ha-agent")

AUTH_HELP = (
    "Claude no acepta la credencial configurada. Genera un token nuevo en el Mac con `claude setup-token`, "
    "cópialo entero (empieza por sk-ant-oat01- y suele tener unos 108 caracteres), pégalo en "
    "claude_oauth_token y reinicia la app."
)
_AUTH_MARKERS = ("/login", "not logged in", "invalid api key", "invalid auth token", "oauth token",
                 "authentication_error", "authentication error", "login expired")


def _cli_path() -> str | None:
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    return str(bundled) if bundled.exists() else shutil.which("claude")


class _SessionClosed(Exception):
    pass


class _Session:
    def __init__(self, backend: "ClaudeBackend", ctx: ChatContext):
        self.backend = backend
        self.ctx = ctx
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.task = asyncio.create_task(self._run(), name=f"claude-session-{ctx.chat_id}")

    async def ask(self, text: str) -> str:
        if self.closed:
            raise _SessionClosed
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        await self.queue.put((text, fut))
        return await fut

    def stop(self) -> None:
        self.queue.put_nowait(None)

    async def _run(self) -> None:
        idle = self.backend.cfg.session_idle_minutes * 60
        try:
            options = await self.backend.build_options(self.ctx)
            async with ClaudeSDKClient(options=options) as client:
                log.info("Sesión Claude abierta para chat %s", self.ctx.chat_id)
                while True:
                    try:
                        item = await asyncio.wait_for(self.queue.get(), timeout=idle)
                    except asyncio.TimeoutError:
                        break
                    if item is None:
                        break
                    text, fut = item
                    try:
                        fut.set_result(await self._ask(client, text))
                    except Exception as exc:  # noqa: BLE001
                        if not fut.done():
                            fut.set_exception(exc)
                        break  # el cliente puede haber quedado en mal estado: siguiente mensaje, sesión nueva
        except Exception as exc:  # noqa: BLE001
            log.exception("La sesión de Claude falló")
            self._fail_pending(BackendError(f"No pude iniciar Claude: {exc}"))
        finally:
            self.closed = True
            self._fail_pending(_SessionClosed())
            log.info("Sesión Claude cerrada para chat %s", self.ctx.chat_id)

    def _fail_pending(self, exc: Exception) -> None:
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if item is not None and not item[1].done():
                item[1].set_exception(exc)

    @staticmethod
    async def _ask(client: ClaudeSDKClient, text: str) -> str:
        await client.query(text)
        texts: list[str] = []
        result_text: str | None = None
        error: str | None = None
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                texts += [b.text for b in msg.content if isinstance(b, TextBlock) and b.text.strip()]
                if getattr(msg, "error", None):
                    error = str(msg.error)
            elif isinstance(msg, ResultMessage):
                result_text = msg.result
                if msg.is_error:
                    error = error or msg.result or msg.subtype
        if error and any(m in str(error).lower() for m in _AUTH_MARKERS):
            raise BackendError(f"{AUTH_HELP}\n(Mensaje original: {error})")
        if error and not (result_text or texts):
            raise BackendError(f"Claude devolvió un error: {error}")
        return (result_text or (texts[-1] if texts else "") or "(sin respuesta)").strip()


class ClaudeBackend:
    def __init__(self, cfg: Config, ha: HAClient, registry: ToolRegistry):
        self.cfg = cfg
        self.ha = ha
        self.registry = registry
        self.sessions: dict[int, _Session] = {}
        WORKDIR.mkdir(parents=True, exist_ok=True)

    def _env(self) -> dict[str, str]:
        env = {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        if self.cfg.anthropic_api_key:
            env["ANTHROPIC_API_KEY"] = self.cfg.anthropic_api_key
            if self.cfg.anthropic_base_url:  # p. ej. OpenCode Zen: https://opencode.ai/inference/anthropic
                env["ANTHROPIC_BASE_URL"] = self.cfg.anthropic_base_url
        else:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self.cfg.claude_oauth_token
        return env

    async def self_check(self) -> None:
        """Registra qué credencial ve Claude Code (sin red y sin revelar el secreto)."""
        secret = self.cfg.anthropic_api_key or self.cfg.claude_oauth_token
        kind = "anthropic_api_key" if self.cfg.anthropic_api_key else "claude_oauth_token"
        log.info("Credencial de Claude: %s = %s… (%d caracteres)", kind, secret[:13], len(secret))
        cli = _cli_path()
        if not cli:
            log.error("No encuentro el CLI de Claude Code.")
            return

        proc = await asyncio.create_subprocess_exec(
            cli, "auth", "status", env={**os.environ, **self._env()}, cwd=str(WORKDIR),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
            status = json.loads(out.decode(errors="replace"))
        except Exception as exc:  # noqa: BLE001
            log.warning("No pude comprobar la autenticación de Claude Code: %s", exc)
            return
        if status.get("loggedIn"):
            log.info("Claude Code autenticado (método: %s). Si aun así responde «Not logged in», "
                     "el token es incorrecto o está revocado.", status.get("authMethod"))
        else:
            log.error("Claude Code NO ve ninguna credencial. %s", AUTH_HELP)

    def _wrap(self, spec: ToolSpec, ctx: ChatContext) -> SdkMcpTool:
        async def handler(args: dict) -> dict:
            text, is_error = await self.registry.execute(spec.name, args, ctx)
            return {"content": [{"type": "text", "text": text}], "is_error": is_error}

        return SdkMcpTool(name=spec.name, description=spec.description, input_schema=spec.schema, handler=handler)

    async def build_options(self, ctx: ChatContext) -> ClaudeAgentOptions:
        tools = [self._wrap(spec, ctx) for spec in self.registry.specs]
        server = create_sdk_mcp_server(name="ha", version="1.0.0", tools=tools)
        env = self._env()
        return ClaudeAgentOptions(
            system_prompt=await build_system_prompt(self.ha, self.cfg),
            model=self.cfg.model or None,
            tools=[],  # sin herramientas integradas (Bash, Read, WebFetch…)
            mcp_servers={"ha": server},
            strict_mcp_config=True,
            allowed_tools=[f"mcp__ha__{s.name}" for s in self.registry.specs],
            permission_mode="dontAsk",  # cualquier cosa no permitida explícitamente se deniega
            setting_sources=[],
            max_turns=30,
            cwd=str(WORKDIR),
            env=env,
            stderr=lambda line: log.debug("claude-cli: %s", line.rstrip()),
        )

    async def ask(self, ctx: ChatContext, text: str) -> str:
        for _ in range(2):
            session = self.sessions.get(ctx.chat_id)
            if session is None or session.closed:
                session = self.sessions[ctx.chat_id] = _Session(self, ctx)
            try:
                return await session.ask(text)
            except _SessionClosed:
                continue  # caducó justo ahora: abre otra
        raise BackendError("No pude abrir una sesión con Claude.")

    async def reset(self, chat_id: int) -> None:
        session = self.sessions.pop(chat_id, None)
        if session and not session.closed:
            session.stop()

    async def close(self) -> None:
        tasks = [s.task for s in self.sessions.values()]
        for chat_id in list(self.sessions):
            await self.reset(chat_id)
        await asyncio.gather(*tasks, return_exceptions=True)
