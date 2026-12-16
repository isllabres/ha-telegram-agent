"""Backend para cualquier API compatible con OpenAI Chat Completions
(Gemini, OpenCode Zen/Go, OpenRouter, Ollama, LM Studio, OpenAI…).

Con modelos que oyen (Gemini, Voxtral…) las notas de voz las transcribe el propio modelo
en una petición aparte, solo con el audio (sin herramientas ni prompt de sistema, que algunos
modelos ignoran o no admiten junto al audio); después el texto sigue el camino normal.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import time
from dataclasses import dataclass, field

import aiohttp

from ..config import Config
from ..ha_client import HAClient
from ..prompts import build_system_prompt
from ..tools import ChatContext, ToolRegistry
from .base import BackendError

log = logging.getLogger(__name__)

MAX_STEPS = 20
MAX_HISTORY_MESSAGES = 20
# Campos del mensaje del asistente que se devuelven tal cual en el siguiente paso.
# extra_content lleva las «thought signatures» de Gemini 3, obligatorias en llamadas encadenadas.
_ASSISTANT_KEYS = ("role", "content", "tool_calls", "extra_content", "name")
_QUOTES = "«»\"“”'‘’"


def is_gemini(cfg: Config) -> bool:
    return "generativelanguage.googleapis.com" in cfg.openai_base_url or cfg.model.lower().startswith("gemini")


def is_openrouter(cfg: Config) -> bool:
    return "openrouter.ai" in cfg.openai_base_url


def _price_per_m(model: dict) -> float:
    pricing = model.get("pricing") or {}
    try:
        return (float(pricing.get("prompt") or 0) + float(pricing.get("completion") or 0)) * 1e6
    except (TypeError, ValueError):
        return float("inf")


def gemini_schema(schema: dict) -> dict:
    """Adapta un JSON Schema al subconjunto que acepta Gemini en las declaraciones de funciones:
    sin anyOf ni default, y sin objetos libres (sin `properties`), que pasan a texto JSON/YAML."""
    s = copy.deepcopy(schema)

    def fix(node: dict) -> dict:
        if "anyOf" in node:
            options = node.pop("anyOf")
            chosen = next((o for o in options if o.get("type") == "array"), options[0])
            node.update(chosen)
        node.pop("default", None)
        if node.get("type") == "object" and not node.get("properties"):
            desc = node.get("description", "")
            return {"type": "string", "description": f"{desc} Objeto en JSON o YAML, como texto.".strip()}
        if "properties" in node:
            node["properties"] = {k: fix(v) for k, v in node["properties"].items()}
        if isinstance(node.get("items"), dict):
            node["items"] = fix(node["items"])
        return node

    return fix(s)


@dataclass
class _Conversation:
    system: str
    history: list[dict] = field(default_factory=list)
    last_used: float = field(default_factory=time.monotonic)


class OpenAIBackend:
    def __init__(self, cfg: Config, ha: HAClient, registry: ToolRegistry):
        self.cfg = cfg
        self.ha = ha
        self.registry = registry
        self.convs: dict[int, _Conversation] = {}
        self._session: aiohttp.ClientSession | None = None
        self.model_audio = False  # detectado en self_check (catálogo de OpenRouter)
        # Esquema simplificado (sin anyOf/default/objetos libres): lo aceptan todos los proveedores,
        # y es obligatorio para Gemini y algunos modelos abiertos.
        self.tools = [
            {"type": "function", "function": {
                "name": s.name, "description": s.description, "parameters": gemini_schema(s.schema),
            }}
            for s in registry.specs
        ]

    @property
    def supports_audio(self) -> bool:
        mode = self.cfg.audio_input
        if mode == "native":
            return True
        return mode == "auto" and (is_gemini(self.cfg) or self.model_audio)

    def _headers(self) -> dict:
        headers = {"Authorization": f"Bearer {self.cfg.openai_api_key}"}
        if is_openrouter(self.cfg):
            headers["X-Title"] = "HA Telegram Agent"
        return headers

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def self_check(self) -> None:
        """Comprueba que el modelo configurado existe en el proveedor (sin gastar tokens)."""
        try:
            async with self._http().get(
                f"{self.cfg.openai_base_url}/models",
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status == 401 or resp.status == 403:
                    log.error("El proveedor LLM rechaza la clave (HTTP %s): revisa openai_api_key.", resp.status)
                    return
                data = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            log.info("No pude listar modelos del proveedor (%s); sigo igualmente.", exc)
            return
        models = data.get("data", [])
        ids = [str(m.get("id", "")).removeprefix("models/") for m in models]
        if ids and self.cfg.model not in ids:
            hint = [i for i in ids if "flash" in i][:8] or ids[:8]
            log.error("El modelo «%s» no existe en el proveedor. Algunos disponibles: %s", self.cfg.model, ", ".join(hint))
            return
        entry = next((m for m in models if str(m.get("id", "")).removeprefix("models/") == self.cfg.model), {})
        arch, params = entry.get("architecture") or {}, entry.get("supported_parameters")
        if arch.get("input_modalities") is not None:
            self.model_audio = "audio" in arch["input_modalities"]
        if params is not None and "tools" not in params:
            log.error("El modelo %s no admite herramientas (tool calling): podrá charlar pero no controlar la casa.",
                      self.cfg.model)
        if is_openrouter(self.cfg):
            capable = sorted(
                (m for m in models if "audio" in ((m.get("architecture") or {}).get("input_modalities") or [])
                 and "tools" in (m.get("supported_parameters") or [])),
                key=_price_per_m,
            )
            if capable:
                log.info("Modelos de OpenRouter con audio + herramientas, de más barato a más caro ($/M entrada+salida): %s",
                         ", ".join(f"{m['id']} ({_price_per_m(m):.2f})" for m in capable[:8]))
        log.info("Modelo %s disponible. Notas de voz %s.", self.cfg.model,
                 "las transcribe el propio modelo" if self.supports_audio else "por transcripción")

    async def _chat(self, messages: list[dict], tools: bool = True) -> dict:
        body: dict = {"model": self.cfg.model, "messages": messages}
        if tools:
            body.update(tools=self.tools, tool_choice="auto")
            if is_openrouter(self.cfg):
                # Solo proveedores que admitan todo lo que pedimos (herramientas incluidas).
                body["provider"] = {"require_parameters": True}
        else:
            body["temperature"] = 0
        async with self._http().post(
            f"{self.cfg.openai_base_url}/chat/completions",
            json=body,
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=180),
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise BackendError(f"El proveedor LLM respondió {resp.status}: {text[:400]}")
            return json.loads(text)

    async def transcribe_audio(self, wav: bytes) -> str:
        """Transcripción literal de una nota de voz con el propio modelo (petición aparte, solo audio)."""
        areas = await self.ha.area_names()
        instruction = (
            f"Transcribe literalmente esta nota de voz (idioma: {self.cfg.stt_language}). Son órdenes o preguntas "
            "para el sistema domótico de una casa"
            + (f"; estancias: {', '.join(areas)}" if areas else "")
            + ". Responde solo con la transcripción, sin comillas, traducciones ni comentarios."
        )
        data = await self._chat([{"role": "user", "content": [
            {"type": "text", "text": instruction},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
        ]}], tools=False)
        try:
            text = data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError) as exc:
            raise BackendError(f"Respuesta inesperada del proveedor: {str(data)[:300]}") from exc
        return " ".join(str(text).split()).strip(_QUOTES + " ")

    async def ask(self, ctx: ChatContext, text: str) -> str:
        conv = self.convs.get(ctx.chat_id)
        if conv is None or time.monotonic() - conv.last_used > self.cfg.session_idle_minutes * 60:
            conv = self.convs[ctx.chat_id] = _Conversation(system=await build_system_prompt(self.ha, self.cfg))
        conv.last_used = time.monotonic()
        messages = [{"role": "system", "content": conv.system}, *conv.history, {"role": "user", "content": text}]

        answer = ""
        for _ in range(MAX_STEPS):
            data = await self._chat(messages)
            try:
                msg = data["choices"][0]["message"]
            except (KeyError, IndexError) as exc:
                raise BackendError(f"Respuesta inesperada del proveedor: {str(data)[:300]}") from exc
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                answer = (msg.get("content") or "").strip()
                break
            assistant = {k: msg[k] for k in _ASSISTANT_KEYS if k in msg}
            assistant["content"] = msg.get("content") or ""
            messages.append(assistant)
            for call in tool_calls:
                fn = call.get("function", {})
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                    result, _ = await self.registry.execute(fn.get("name", ""), args, ctx)
                except json.JSONDecodeError:
                    result = f"Argumentos JSON inválidos: {raw[:200]}"
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
        else:
            answer = "He llegado al límite de pasos sin terminar. ¿Lo intento de otra forma?"

        answer = answer or "(sin respuesta)"
        conv.history += [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]
        conv.history = conv.history[-MAX_HISTORY_MESSAGES:]
        return answer

    async def reset(self, chat_id: int) -> None:
        self.convs.pop(chat_id, None)

    async def close(self) -> None:
        if self._session:
            await self._session.close()
