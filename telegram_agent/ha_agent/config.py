"""Configuración: lee /data/options.json (modo app de Home Assistant) o variables de entorno (modo Docker)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

OPTIONS_PATH = Path(os.environ.get("HA_AGENT_OPTIONS", "/data/options.json"))

DEFAULT_CONFIRM_DOMAINS = "lock,alarm_control_panel,siren,valve,camera,homeassistant,hassio,update"


def _csv(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        items = [str(v) for v in value]
    else:
        items = str(value).replace(";", ",").split(",")
    return [i.strip() for i in items if i.strip()]


def _secret(value: object) -> str:
    """Tokens sin espacios ni saltos de línea (al copiar de la Terminal se cuelan a menudo)."""
    return "".join(str(value or "").split()).strip("'\"")


def _bool(value: object, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "si", "sí", "on"}


@dataclass
class Config:
    telegram_token: str
    allowed_user_ids: set[int]
    llm_backend: str  # "claude" | "openai"
    model: str
    claude_oauth_token: str
    anthropic_api_key: str
    anthropic_base_url: str
    openai_base_url: str
    openai_api_key: str
    ha_rest_url: str
    ha_ws_url: str
    ha_token: str
    ha_auth_mode: str  # "supervisor" | "token"
    confirm_domains: set[str]
    blocked_domains: set[str]
    confirm_config_changes: bool
    allow_camera_snapshots: bool
    session_idle_minutes: int
    notify_event: str
    log_level: str
    stt_backend: str = "auto"  # auto | api | home_assistant | off
    stt_entity: str = ""
    stt_api_base_url: str = "https://api.groq.com/openai/v1"
    stt_api_key: str = ""
    stt_model: str = "whisper-large-v3-turbo"
    stt_language: str = "es"
    max_voice_seconds: int = 120
    audio_input: str = "auto"  # auto | native | transcribe

    @classmethod
    def load(cls) -> "Config":
        # Variables vacías heredadas (p. ej. de un .env) confundirían al CLI de Claude Code.
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
            if os.environ.get(key) == "":
                os.environ.pop(key)
        opts: dict = {}
        if OPTIONS_PATH.exists():
            opts = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))

        def get(key: str, default: object = "") -> object:
            val = opts.get(key)
            if val is None or val == "":
                val = os.environ.get(key.upper())
            return default if val is None or val == "" else val

        user_ids: set[int] = set()
        for raw in _csv(get("allowed_user_ids")):
            try:
                user_ids.add(int(raw))
            except ValueError as exc:
                raise SystemExit(f"allowed_user_ids contiene un valor no numérico: {raw!r}") from exc

        backend = str(get("llm_backend", "claude")).strip().lower()
        default_model = "claude-sonnet-5-5" if backend == "claude" else ""

        # Conexión con Home Assistant: token de larga duración si se da; si no, el proxy del Supervisor.
        ha_token = str(get("ha_token"))
        ha_url = str(get("ha_url", "http://homeassistant:8123")).rstrip("/")
        supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "")
        if ha_token:
            rest, ws, token, mode = f"{ha_url}/api", ha_url.replace("http", "ws", 1) + "/api/websocket", ha_token, "token"
        elif supervisor_token:
            rest, ws, token, mode = (
                "http://supervisor/core/api",
                "ws://supervisor/core/websocket",
                supervisor_token,
                "supervisor",
            )
        else:
            rest = ws = token = mode = ""

        cfg = cls(
            telegram_token=_secret(get("telegram_token")),
            allowed_user_ids=user_ids,
            llm_backend=backend,
            model=str(get("model", default_model)),
            claude_oauth_token=_secret(get("claude_oauth_token") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")),
            anthropic_api_key=_secret(get("anthropic_api_key")),
            anthropic_base_url=str(get("anthropic_base_url")).rstrip("/"),
            openai_base_url=str(get("openai_base_url", "https://opencode.ai/inference/openai/v1")).rstrip("/"),
            openai_api_key=_secret(get("openai_api_key")),
            ha_rest_url=rest,
            ha_ws_url=ws,
            ha_token=token,
            ha_auth_mode=mode,
            confirm_domains={d.lower() for d in _csv(get("confirm_domains", DEFAULT_CONFIRM_DOMAINS))},
            blocked_domains={d.lower() for d in _csv(get("blocked_domains"))},
            confirm_config_changes=_bool(get("confirm_config_changes", True), True),
            allow_camera_snapshots=_bool(get("allow_camera_snapshots", False), False),
            session_idle_minutes=int(get("session_idle_minutes", 30)),
            notify_event=str(get("notify_event", "telegram_agent_notify")),
            log_level=str(get("log_level", "INFO")).upper(),
            stt_backend=str(get("stt_backend", "auto")).strip().lower(),
            stt_entity=str(get("stt_entity")).strip(),
            stt_api_base_url=str(get("stt_api_base_url", "https://api.groq.com/openai/v1")).rstrip("/"),
            stt_api_key=_secret(get("stt_api_key")),
            stt_model=str(get("stt_model", "whisper-large-v3-turbo")).strip(),
            stt_language=str(get("stt_language", "es")).strip(),
            max_voice_seconds=int(get("max_voice_seconds", 120)),
            audio_input=str(get("audio_input", "auto")).strip().lower(),
        )
        # Token de suscripción pegado en el campo de API key: se usaría como x-api-key y fallaría.
        if cfg.anthropic_api_key.startswith("sk-ant-oat") and not cfg.claude_oauth_token:
            cfg.claude_oauth_token, cfg.anthropic_api_key = cfg.anthropic_api_key, ""
        cfg.validate(from_app=OPTIONS_PATH.exists())
        return cfg

    def validate(self, from_app: bool = False) -> None:
        errors = []
        if not self.telegram_token:
            errors.append("Falta telegram_token (créalo con @BotFather).")
        if self.llm_backend not in {"claude", "openai"}:
            errors.append("llm_backend debe ser 'claude' u 'openai'.")
        if self.llm_backend == "claude" and not (self.claude_oauth_token or self.anthropic_api_key):
            errors.append("Con llm_backend=claude hace falta claude_oauth_token (de `claude setup-token`) o anthropic_api_key.")
        if self.llm_backend == "openai" and not (self.openai_api_key and self.model):
            errors.append("Con llm_backend=openai hacen falta openai_api_key y model.")
        if not self.ha_token:
            errors.append("Sin acceso a Home Assistant: ejecuta como app (SUPERVISOR_TOKEN) o define ha_url + ha_token.")
        if self.claude_oauth_token and not self.claude_oauth_token.startswith("sk-ant-oat"):
            errors.append("claude_oauth_token no parece un token de `claude setup-token` (debe empezar por sk-ant-oat01-).")
        if errors:
            msg = "Configuración incompleta:\n- " + "\n- ".join(errors)
            if from_app and not self.telegram_token:
                msg += (
                    f"\nEstos campos llegan vacíos en {OPTIONS_PATH}: Home Assistant no tiene guardada tu configuración."
                    "\nSi ya los rellenaste, no se guardaron (p. ej. «Missing option» al guardar en una versión anterior,"
                    " o la app se reinstaló): en la pestaña Configuración vuelve a pegarlos, pulsa «Guardar» y reinicia la app."
                )
            raise SystemExit(msg)
