"""Puente de voz: Siri / Atajos de iOS → script de Home Assistant → agente → respuesta hablada.

Flujo:
  Atajo «Alfred»: Dictar texto → (app HA) Perform action script.telegram_agent_ask {text}
  → el script lanza el evento telegram_agent_ask y espera a que sensor.telegram_agent_answer
    tenga su request_id → devuelve {answer} → (app HA) Render template → Siri lo lee.

La app crea y mantiene el script; la conversación es la misma que la del chat de Telegram.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .ha_client import HAClient, HAError
from .prompts import stamp

if TYPE_CHECKING:
    from .telegram_bot import TelegramAgentBot

log = logging.getLogger(__name__)

ASK_EVENT = "telegram_agent_ask"
ANSWER_ENTITY = "sensor.telegram_agent_answer"
SCRIPT_ID = "telegram_agent_ask"
SCRIPT_MARK = "Gestionado por la app Telegram Agent (v1)"
TIMEOUT_TEXT = "Sigo con ello; te respondo por Telegram."

SCRIPT_CONFIG = {
    "alias": "Telegram Agent · Siri",
    "description": f"{SCRIPT_MARK}. Pasa una petición al agente y devuelve su respuesta. No lo edites a mano.",
    "icon": "mdi:account-voice",
    "mode": "parallel",
    "fields": {
        "text": {"name": "Texto", "description": "Petición en lenguaje natural", "required": True,
                 "selector": {"text": {}}},
        "user_id": {"name": "ID de Telegram", "description": "Opcional si solo hay un usuario autorizado",
                    "selector": {"text": {}}},
    },
    "sequence": [
        {"variables": {"request_id": "{{ now().timestamp() | int }}-{{ range(100000, 999999) | random }}"}},
        {"event": ASK_EVENT, "event_data": {
            "text": "{{ text }}",
            "user_id": "{{ user_id | default('') }}",
            "request_id": "{{ request_id }}",
        }},
        {"wait_template": f"{{{{ is_state('{ANSWER_ENTITY}', request_id) }}}}",
         "timeout": "00:00:20", "continue_on_timeout": True},
        {"variables": {"result": {"answer": (
            f"{{% if wait.completed %}}{{{{ state_attr('{ANSWER_ENTITY}', 'answer') }}}}"
            f"{{% else %}}{TIMEOUT_TEXT}{{% endif %}}"
        )}}},
        {"stop": "Respuesta lista", "response_variable": "result"},
    ],
}


class VoiceBridge:
    def __init__(self, bot: "TelegramAgentBot", ha: HAClient):
        self.bot = bot
        self.ha = ha

    async def setup(self) -> None:
        self.ha.on_event(ASK_EVENT, self.on_ask)
        try:
            current = await self.ha.get_config_item("script", SCRIPT_ID)
            if current != SCRIPT_CONFIG:
                await self.ha.save_config_item("script", SCRIPT_ID, SCRIPT_CONFIG)
                log.info("Script de voz script.%s %s.", SCRIPT_ID, "actualizado" if current else "creado")
        except HAError as exc:
            log.warning("No pude crear script.%s (%s). La voz no funcionará hasta crearlo; ver DOCS.", SCRIPT_ID, exc)

    async def publish(self, request_id: str, answer: str, question: str = "") -> None:
        attrs = {"answer": answer[:4000], "friendly_name": "Telegram Agent · última respuesta",
                 "icon": "mdi:account-voice"}
        if question:
            attrs["question"] = question[:500]
        await self.ha.set_state(ANSWER_ENTITY, request_id, attrs)

    async def on_ask(self, event: dict) -> None:
        data = event.get("data") or {}
        request_id = str(data.get("request_id") or "")
        text = str(data.get("text") or "").strip()
        allowed = self.bot.cfg.allowed_user_ids
        raw_uid = str(data.get("user_id") or "").strip()
        if raw_uid.isdigit():
            uid = int(raw_uid)
        else:
            uid = min(allowed) if len(allowed) == 1 else 0
        if uid not in allowed:
            log.warning("Petición de voz rechazada: user_id=%r no autorizado o ambiguo", raw_uid)
            await self.publish(request_id, "No sé a qué usuario de Telegram corresponde esta petición.")
            return
        if not text:
            await self.publish(request_id, "No te he entendido.")
            return

        ctx = self.bot.ctx_for(uid)
        async with self.bot.locks[uid]:
            ctx.voice_request = request_id
            await ctx.send_text(f"🎙️ {text}", silent=True)
            try:
                tz = (await self.ha.get_config()).get("time_zone", "UTC")
                answer = await self.bot.backend.ask(ctx, f"{stamp(tz)} [voz] {text}")
            except Exception as exc:  # noqa: BLE001
                log.exception("Error en petición de voz")
                answer = f"Ha habido un error: {exc}"
            pending = ctx.voice_request  # None si ya se respondió en medio (p. ej. al pedir confirmación)
            ctx.voice_request = None
        await ctx.send_text(answer, silent=pending is not None)
        if pending:
            await self.publish(pending, answer, text)
