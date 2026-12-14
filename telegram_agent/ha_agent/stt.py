"""Transcripción de notas de voz de Telegram.

Dos motores:
- api: cualquier endpoint compatible con OpenAI /audio/transcriptions (Groq por defecto).
  Recibe el OGG/Opus de Telegram tal cual.
- home_assistant: una entidad stt.* de Home Assistant (Home Assistant Cloud, Whisper…),
  vía /api/stt/<entidad>; el audio se convierte antes a WAV PCM 16 kHz mono.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import wave

import aiohttp

from .config import Config
from .ha_client import HAClient

log = logging.getLogger(__name__)

SETUP_HELP = (
    "Las notas de voz no están configuradas. Lo más sencillo: crea una clave gratuita en console.groq.com "
    "y pégala en stt_api_key (pestaña Configuration de la app)."
)


class STTError(Exception):
    pass


def to_wav16k(data: bytes) -> bytes:
    """Decodifica cualquier audio (OGG/Opus, M4A, MP4…) a WAV PCM s16 16 kHz mono."""
    import av  # import diferido: solo hace falta con el motor de Home Assistant

    pcm = bytearray()
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    with av.open(io.BytesIO(data)) as container:
        if not container.streams.audio:
            raise STTError("El archivo no contiene audio.")
        for frame in container.decode(container.streams.audio[0]):
            for out in resampler.resample(frame):
                pcm += bytes(out.planes[0])[: out.samples * 2]
    for out in resampler.resample(None):
        pcm += bytes(out.planes[0])[: out.samples * 2]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(bytes(pcm))
    return buf.getvalue()


class Transcriber:
    def __init__(self, cfg: Config, ha: HAClient):
        self.cfg = cfg
        self.ha = ha
        self._session: aiohttp.ClientSession | None = None
        self._mode: str | None = None
        self._entity: str | None = None
        self.api_key, self.api_base, self.api_model = cfg.stt_api_key, cfg.stt_api_base_url, cfg.stt_model

    async def resolve(self) -> str:
        """Decide el motor ('api', 'home_assistant' u 'off') y lo devuelve legible para el log."""
        backend = self.cfg.stt_backend
        if (backend in ("auto", "api") and not self.cfg.stt_api_key and self.cfg.llm_backend == "openai"
                and "openrouter.ai" in self.cfg.openai_base_url and self.cfg.openai_api_key):
            # Misma clave de OpenRouter para transcribir con Whisper.
            self.api_key, self.api_base = self.cfg.openai_api_key, self.cfg.openai_base_url
            if self.api_model == "whisper-large-v3-turbo":
                self.api_model = "openai/whisper-large-v3"
        if backend in ("auto", "api") and self.api_key:
            self._mode = "api"
            return f"API {self.api_base} ({self.api_model})"
        if backend in ("auto", "home_assistant"):
            self._entity = await self._find_entity()
            if self._entity:
                self._mode = "home_assistant"
                return f"Home Assistant {self._entity}"
        self._mode = "off"
        return "desactivadas (sin stt_api_key ni motor de voz en Home Assistant)"

    @property
    def enabled(self) -> bool:
        return self._mode in ("api", "home_assistant")

    async def _find_entity(self) -> str | None:
        if self.cfg.stt_entity:
            return self.cfg.stt_entity
        try:
            ids = [s["entity_id"] for s in await self.ha.get_states() if s["entity_id"].startswith("stt.")]
        except Exception:  # noqa: BLE001
            return None
        # Speech-to-Phrase solo reconoce frases predefinidas: no sirve para peticiones libres.
        usable = [e for e in ids if "phrase" not in e]
        preferred = [e for e in usable if "cloud" in e]
        return (preferred or usable or [None])[0]

    async def _prompt(self) -> str:
        areas = await self.ha.area_names()
        base = "Órdenes y preguntas de domótica en español para Home Assistant."
        return f"{base} Estancias: {', '.join(areas)}." if areas else base

    async def transcribe(self, audio: bytes, filename: str = "voice.ogg") -> str:
        if self._mode is None:
            await self.resolve()
        if self._mode == "api":
            return await self._via_api(audio, filename)
        if self._mode == "home_assistant":
            return await self._via_ha(audio)
        raise STTError(SETUP_HELP)

    async def _via_api(self, audio: bytes, filename: str) -> str:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        form = aiohttp.FormData()
        form.add_field("model", self.api_model)
        form.add_field("language", self.cfg.stt_language.split("-")[0])
        form.add_field("response_format", "json")
        form.add_field("temperature", "0")
        form.add_field("prompt", await self._prompt())
        form.add_field("file", audio, filename=filename, content_type="application/octet-stream")
        async with self._session.post(
            f"{self.api_base}/audio/transcriptions",
            data=form,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise STTError(f"El servicio de transcripción respondió {resp.status}: {body[:300]}")
        try:
            return str(json.loads(body).get("text", "")).strip()
        except ValueError:
            return body.strip()

    async def _via_ha(self, audio: bytes) -> str:
        assert self._entity
        info = await self.ha.stt_info(self._entity)
        languages = info.get("languages") or []
        wanted = self.cfg.stt_language
        lang = next((l for l in languages if l.lower() == wanted.lower()), None) or next(
            (l for l in languages if l.lower().startswith(wanted.split("-")[0].lower())), None)
        if not lang:
            raise STTError(f"{self._entity} no admite el idioma {wanted} (admite: {', '.join(languages[:10])}).")
        wav = await asyncio.to_thread(to_wav16k, audio)
        result = await self.ha.stt_process(self._entity, wav, lang)
        if result.get("result") != "success":
            raise STTError(f"{self._entity} no pudo transcribir el audio.")
        return str(result.get("text") or "").strip()

    async def close(self) -> None:
        if self._session:
            await self._session.close()
