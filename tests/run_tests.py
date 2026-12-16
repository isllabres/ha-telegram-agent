"""Pruebas end-to-end contra servidores falsos. Uso:  python tests/run_tests.py [--claude]

--claude además prueba el backend Claude Agent SDK con un servidor Anthropic falso
(necesita `pip install claude-agent-sdk`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "telegram_agent"))
sys.path.insert(0, str(ROOT / "tests"))

from fakes import TOKEN, FakeAnthropic, FakeGemini, FakeHA, FakeOpenAI, FakeOpenRouter, FakeSTTAPI, serve  # noqa: E402

from ha_agent.config import Config  # noqa: E402
from ha_agent.ha_client import HAClient  # noqa: E402
from ha_agent.tools import ToolRegistry  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
PASSED: list[str] = []


def check(cond: bool, label: str, detail: object = "") -> None:
    if not cond:
        raise AssertionError(f"FALLO: {label} {detail}")
    PASSED.append(label)
    print(f"  ✓ {label}")


class FakeCtx:
    def __init__(self, answer: bool = True):
        self.chat_id = 111
        self.answer = answer
        self.confirmations: list[tuple[str, str]] = []
        self.texts: list[str] = []
        self.photos: list[bytes] = []

    async def confirm(self, title: str, details: str) -> bool:
        self.confirmations.append((title, details))
        return self.answer

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_photo(self, data: bytes, caption: str) -> None:
        self.photos.append(data)


def make_cfg(ha_port: int, **over) -> Config:
    base = dict(
        telegram_token="123:abc", allowed_user_ids={111}, llm_backend="openai", model="fake-model",
        claude_oauth_token="", anthropic_api_key="", anthropic_base_url="", openai_base_url="", openai_api_key="k",
        ha_rest_url=f"http://127.0.0.1:{ha_port}/api", ha_ws_url=f"ws://127.0.0.1:{ha_port}/api/websocket",
        ha_token=TOKEN, ha_auth_mode="token",
        confirm_domains={"lock", "alarm_control_panel"}, blocked_domains=set(),
        confirm_config_changes=True, allow_camera_snapshots=True, session_idle_minutes=30,
        notify_event="telegram_agent_notify", log_level="WARNING",
    )
    base.update(over)
    return Config(**base)


def test_config_options(tmp: Path) -> None:
    """Al guardar, el Supervisor valida solo las opciones enviadas (sin rellenar los valores por defecto):
    toda opción que falte y no termine en «?» da «Missing option»."""
    import yaml

    import ha_agent.config as config_mod

    print("Opciones de la app (config.yaml y /data/options.json):")
    app = yaml.safe_load((ROOT / "telegram_agent" / "config.yaml").read_text(encoding="utf-8"))
    schema, defaults = app["schema"], app["options"]
    check(set(schema) == set(defaults), "cada opción del esquema tiene valor por defecto", set(schema) ^ set(defaults))
    minimal = {
        "telegram_token": "123:abc", "allowed_user_ids": "6562870503", "llm_backend": "openai",
        "openai_base_url": "https://openrouter.ai/api/v1", "openai_api_key": "sk-or-v1-x",
        "model": "mistralai/voxtral-small-24b-2507",
    }
    missing = [k for k, typ in schema.items() if k not in minimal and not str(typ).endswith("?")]
    check(not missing, "guardar solo los 6 campos de OpenRouter no da «Missing option»", missing)

    saved_env = {k: os.environ.get(k) for k in ("SUPERVISOR_TOKEN", "TELEGRAM_TOKEN", "LLM_BACKEND", "HA_TOKEN")}
    saved_path = config_mod.OPTIONS_PATH
    try:
        for k in saved_env:
            os.environ.pop(k, None)
        os.environ["SUPERVISOR_TOKEN"] = "supervisor-token"
        config_mod.OPTIONS_PATH = tmp / "options.json"

        config_mod.OPTIONS_PATH.write_text(json.dumps(minimal), encoding="utf-8")
        cfg = Config.load()
        check(cfg.llm_backend == "openai" and cfg.model == minimal["model"] and cfg.allowed_user_ids == {6562870503}
              and cfg.confirm_domains and cfg.session_idle_minutes == 30 and cfg.ha_auth_mode == "supervisor",
              "con solo esos 6 campos, el resto toma su valor por defecto", cfg)

        config_mod.OPTIONS_PATH.write_text(json.dumps(defaults), encoding="utf-8")
        try:
            Config.load()
            msg = ""
        except SystemExit as exc:
            msg = str(exc)
        check("Falta telegram_token" in msg and "Guardar" in msg,
              "sin configuración guardada, el error explica que hay que guardar y reiniciar", msg)
    finally:
        config_mod.OPTIONS_PATH = saved_path
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def test_tools(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Herramientas:")
    reg = ToolRegistry(ha, cfg)
    ctx = FakeCtx()

    out, err = await reg.execute("search_entities", {"query": "luz cocina"}, ctx)
    check(not err and out.splitlines()[1].startswith("light.cocina"), "search_entities encuentra 'luz cocina' primero", out)
    out, _ = await reg.execute("search_entities", {"query": "temperatura salon"}, ctx)
    check("sensor.temperatura_salon" in out and "Salón" in out, "search_entities con acentos y área", out)
    out, _ = await reg.execute("search_entities", {"area": "cocina"}, ctx)
    check("light.cocina" in out and "lock." not in out, "search_entities filtra por área")

    out, err = await reg.execute("call_service", {"domain": "light", "service": "turn_on", "entity_id": "light.cocina",
                                                  "data": {"brightness_pct": 40}}, ctx)
    check(not err and "light.cocina=on" in out and not ctx.confirmations, "call_service no sensible sin confirmación", out)
    check(fha.calls[-1] == ("light", "turn_on", {"brightness_pct": 40, "entity_id": ["light.cocina"]}), "payload REST correcto", fha.calls[-1])

    out, err = await reg.execute("call_service", {"domain": "light", "service": "turn_off",
                                                  "data": {"target": {"entity_id": "light.cocina"}}}, ctx)
    check(not err and fha.states["light.cocina"]["state"] == "off", "target dentro de data se aplana", out)

    deny = FakeCtx(answer=False)
    out, err = await reg.execute("call_service", {"domain": "lock", "service": "unlock", "entity_id": "lock.puerta_principal"}, deny)
    check(deny.confirmations and "CANCELADO" in out and fha.states["lock.puerta_principal"]["state"] == "locked",
          "lock.unlock pide confirmación y respeta el 'no'")
    out, err = await reg.execute("call_service", {"domain": "homeassistant", "service": "turn_off",
                                                  "entity_id": "lock.puerta_principal"}, deny)
    check("CANCELADO" in out, "dominio sensible detectado vía entity_id (homeassistant.turn_off sobre lock)")
    out, err = await reg.execute("call_service", {"domain": "lock", "service": "unlock", "entity_id": "lock.puerta_principal"}, ctx)
    check(fha.states["lock.puerta_principal"]["state"] == "unlocked", "lock.unlock ejecuta tras confirmar", out)

    blocked = ToolRegistry(ha, make_cfg(0, ha_rest_url=cfg.ha_rest_url, blocked_domains={"switch"}))
    out, err = await blocked.execute("call_service", {"domain": "switch", "service": "turn_on", "entity_id": "switch.enchufe_aerotermo"}, ctx)
    check(err and "bloqueada" in out and fha.states["switch.enchufe_aerotermo"]["state"] == "off", "dominio bloqueado")

    out, err = await reg.execute("call_service", {"domain": "weather", "service": "get_forecasts", "entity_id": "weather.casa"}, ctx)
    check(not err and "forecast" in out, "reintento automático con return_response", out)

    out, err = await reg.execute("list_services", {"domain": "light"}, ctx)
    check(not err and "brightness_pct" in json.loads(out)["turn_on"]["fields"], "list_services resume campos")

    out, err = await reg.execute("get_history", {"entity_id": "sensor.temperatura_salon", "hours": 6}, ctx)
    check(not err and "min=20" in out and "max=22.5" in out, "get_history numérico", out)

    out, err = await reg.execute("render_template", {"template": "{{ 1 + 1 }}"}, ctx)
    check(out == "2", "render_template")

    out, err = await reg.execute("list_automations", {}, ctx)
    check("automation.luz_porche_al_anochecer" in out and "1700000000000" in out, "list_automations", out)

    ctx.confirmations.clear()
    bad = {"alias": "Sin triggers", "actions": [{"action": "light.turn_on"}]}
    out, err = await reg.execute("save_config", {"kind": "automation", "config": bad}, ctx)
    check(err and "triggers" in out and not ctx.confirmations, "save_config valida antes de pedir confirmación")

    auto = {
        "alias": "Aviso puerta abierta", "description": "Avisa si la puerta queda abierta",
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.puerta", "to": "on", "for": {"minutes": 10}}],
        "conditions": [],
        "actions": [{"event": "telegram_agent_notify", "event_data": {"message": "La puerta lleva 10 min abierta"}}],
        "mode": "single",
    }
    out, err = await reg.execute("save_config", {"kind": "automation", "config": auto}, ctx)
    new_id = next(k for k in fha.automations if k != "1700000000000")
    check(not err and "automation.aviso_puerta_abierta" in out and ctx.confirmations[-1][0].startswith("Crear"),
          "save_config crea automatización tras confirmar", out)
    check("Aviso puerta abierta" in ctx.confirmations[-1][1] and "triggers:" in ctx.confirmations[-1][1],
          "la confirmación muestra el YAML")

    out, err = await reg.execute("get_config", {"kind": "automation", "id": "automation.aviso_puerta_abierta"}, ctx)
    check(not err and f"id: {new_id}" in out, "get_config resuelve entity_id → id", out)

    auto["description"] = "Editada"
    out, err = await reg.execute("save_config", {"kind": "automation", "config": auto, "id": "automation.aviso_puerta_abierta"}, ctx)
    check(not err and ctx.confirmations[-1][0].startswith("Modificar") and fha.automations[new_id]["description"] == "Editada",
          "save_config modifica la existente con el mismo id", out)

    out, err = await reg.execute("save_config", {"kind": "automation", "config": dict(auto, alias="X"), "id": new_id}, deny)
    check("CANCELADO" in out and fha.automations[new_id]["alias"] == "Aviso puerta abierta", "cancelar no guarda")

    yaml_text = "alias: Script prueba\nsequence:\n  - action: light.turn_off\n    target:\n      entity_id: light.cocina\n"
    out, err = await reg.execute("save_config", {"kind": "script", "config": yaml_text, "id": "script.apagar_cocina"}, ctx)
    check(not err and "script.apagar_cocina" in out and "apagar_cocina" in fha.scripts, "save_config acepta script en YAML", out)

    out, err = await reg.execute("delete_config", {"kind": "automation", "id": new_id}, ctx)
    check(not err and new_id not in fha.automations, "delete_config borra tras confirmar")

    out, err = await reg.execute("create_helper", {"helper_type": "input_boolean", "name": "Modo vigilancia",
                                                   "icon": "mdi:shield-home"}, ctx)
    check(not err and "input_boolean.modo_vigilancia" in out and fha.helpers[-1]["icon"] == "mdi:shield-home",
          "create_helper vía WebSocket", out)

    out, err = await reg.execute("send_camera_snapshot", {"entity_id": "camera.jardin"}, ctx)
    check(not err and ctx.photos and ctx.photos[-1].startswith(b"\xff\xd8"), "send_camera_snapshot envía bytes")

    out, err = await reg.execute("schedule_service_call", {"delay_minutes": 0.01, "domain": "light", "service": "turn_on",
                                                           "entity_id": "light.cocina"}, ctx)
    listed, _ = await reg.execute("scheduled_actions", {"action": "list"}, ctx)
    check("Programado" in out and "light.turn_on" in listed, "schedule_service_call programa", out)
    await asyncio.sleep(1.8)
    check(fha.states["light.cocina"]["state"] == "on" and ctx.texts and "⏰" in ctx.texts[-1], "la acción programada se ejecuta y avisa")

    out, err = await reg.execute("call_service", {"domain": "light"}, ctx)
    check(err and "service" in out, "argumentos que faltan devuelven error legible", out)
    out, err = await reg.execute("no_existe", {}, ctx)
    check(err, "herramienta desconocida")


async def test_notify(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Avisos desde Home Assistant:")
    from ha_agent.telegram_bot import TelegramAgentBot

    sent: list[tuple] = []

    class StubBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append(("msg", chat_id, text))
            return SimpleNamespace()

        async def send_photo(self, chat_id, photo, caption=""):
            sent.append(("photo", chat_id, caption))

    bot = TelegramAgentBot(cfg, ha, backend=None)  # type: ignore[arg-type]
    bot.application = SimpleNamespace(bot=StubBot())  # type: ignore[assignment]
    ha.on_event(cfg.notify_event, bot.on_ha_notify)
    await asyncio.sleep(0.3)
    await fha.fire(cfg.notify_event, {"title": "Puerta", "message": "Abierta 10 min"})
    await fha.fire(cfg.notify_event, {"message": "Con foto", "camera_entity": "camera.jardin"})
    await fha.fire(cfg.notify_event, {"message": "Para otro", "user_ids": [999]})
    await asyncio.sleep(0.5)
    check(("msg", 111, "🔔 Puerta\nAbierta 10 min") in sent, "evento → mensaje a usuarios autorizados", sent)
    check(any(s[0] == "photo" and "Con foto" in s[2] for s in sent), "evento con camera_entity → foto")
    check(not any(s[1] == 999 for s in sent), "nunca escribe a IDs no autorizados")

    # Confirmación por botones: simula el callback resolviendo el futuro pendiente.
    from ha_agent.telegram_bot import TelegramChatContext

    tctx = TelegramChatContext(bot, 111)

    async def press(value: bool) -> None:
        while not bot.pending:
            await asyncio.sleep(0.01)
        _, fut = next(iter(bot.pending.values()))
        fut.set_result(value)

    presser = asyncio.create_task(press(True))
    ok = await tctx.confirm("¿Abrir?", "lock.unlock")
    await presser
    check(ok and not bot.pending and "<pre>lock.unlock</pre>" in sent[-1][2], "confirm() con botones devuelve la elección")


async def test_voice(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Voz (Siri → script HA → agente → respuesta):")
    import jinja2

    from ha_agent.telegram_bot import TelegramAgentBot
    from ha_agent.voice import ANSWER_ENTITY, ASK_EVENT, SCRIPT_CONFIG, SCRIPT_ID

    env = jinja2.Environment()
    env.globals.update(is_state=lambda e, s: True, state_attr=lambda e, a: "x", now=lambda: __import__("datetime").datetime.now())
    rendered = []
    for step in SCRIPT_CONFIG["sequence"]:
        for tpl in [step.get("wait_template"), *(json.dumps(step.get("variables", {})),)]:
            if tpl:
                rendered.append(env.from_string(tpl).render(request_id="1", wait={"completed": True}))
    check(all(r is not None for r in rendered), "plantillas del script válidas en Jinja")

    sent: list[tuple] = []

    class StubBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text, kw.get("disable_notification", False)))
            return SimpleNamespace(edit_reply_markup=lambda **k: None)

    class StubBackend:
        def __init__(self):
            self.mode = "simple"

        async def ask(self, ctx, text):
            assert "[voz]" in text
            if self.mode == "confirm":
                ok = await ctx.confirm("¿Abrir?", "lock.unlock")
                return "Abierta." if ok else "Cancelado."
            return "Luz de la cocina encendida."

    backend = StubBackend()
    bot = TelegramAgentBot(cfg, ha, backend)  # type: ignore[arg-type]
    bot.application = SimpleNamespace(bot=StubBot())  # type: ignore[assignment]
    before = getattr(fha, "script_saves", 0)
    await bot.voice.setup()
    await bot.voice.setup()
    check(fha.scripts.get(SCRIPT_ID) == SCRIPT_CONFIG and fha.script_saves - before == 1, "crea script.telegram_agent_ask una sola vez")
    await asyncio.sleep(0.3)

    await fha.fire(ASK_EVENT, {"text": "enciende la luz de la cocina", "request_id": "r1", "user_id": ""})
    for _ in range(50):
        if fha.states.get(ANSWER_ENTITY, {}).get("state") == "r1":
            break
        await asyncio.sleep(0.05)
    st = fha.states.get(ANSWER_ENTITY, {})
    check(st.get("state") == "r1" and st["attributes"]["answer"] == "Luz de la cocina encendida.",
          "evento → agente → sensor con request_id y respuesta", st)
    check((111, "🎙️ enciende la luz de la cocina", True) in sent and (111, "Luz de la cocina encendida.", True) in sent,
          "la conversación queda en Telegram, sin notificación", sent)

    backend.mode = "confirm"
    sent.clear()
    task = asyncio.create_task(bot.voice.on_ask({"data": {"text": "abre la puerta", "request_id": "r2"}}))
    for _ in range(50):
        if bot.pending:
            break
        await asyncio.sleep(0.05)
    check(fha.states[ANSWER_ENTITY]["state"] == "r2" and "confirmes" in fha.states[ANSWER_ENTITY]["attributes"]["answer"],
          "si hace falta confirmación, Siri responde ya que mire Telegram")
    next(iter(bot.pending.values()))[1].set_result(True)
    await task
    check((111, "Abierta.", False) in sent, "tras confirmar, la respuesta final llega a Telegram con notificación", sent)

    await bot.voice.on_ask({"data": {"text": "hola", "request_id": "r3", "user_id": "999"}})
    check("usuario" in fha.states[ANSWER_ENTITY]["attributes"]["answer"], "user_id no autorizado → rechazo")


def make_ogg_opus(seconds: float = 2.0) -> bytes:
    """Nota de voz sintética como las de Telegram: OGG/Opus 48 kHz mono."""
    import io
    import math

    import av

    buf = io.BytesIO()
    with av.open(buf, "w", format="ogg") as out:
        stream = out.add_stream("libopus", rate=48000)
        stream.layout = "mono"
        n, frame_size = int(48000 * seconds), 960
        for start in range(0, n, frame_size):
            samples = bytes()
            import struct
            samples = b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * (start + i) / 48000)))
                               for i in range(frame_size))
            frame = av.AudioFrame(format="s16", layout="mono", samples=frame_size)
            frame.planes[0].update(samples)
            frame.sample_rate, frame.pts = 48000, start
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    return buf.getvalue()


async def test_stt(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Notas de voz (transcripción):")
    import dataclasses
    import io
    import wave

    from ha_agent.stt import STTError, Transcriber, to_wav16k
    from ha_agent.telegram_bot import TelegramAgentBot

    ogg = make_ogg_opus(2.0)
    wav = to_wav16k(ogg)
    with wave.open(io.BytesIO(wav)) as w:
        params = (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes() / w.getframerate())
    check(ogg[:4] == b"OggS" and params[:3] == (1, 2, 16000) and abs(params[3] - 2.0) < 0.15,
          "OGG/Opus de Telegram → WAV PCM 16 kHz mono", params)

    fake = FakeSTTAPI()
    runner, port = await serve(fake.app())
    try:
        api_cfg = dataclasses.replace(cfg, stt_api_key="gsk_test", stt_api_base_url=f"http://127.0.0.1:{port}/v1")
        tr = Transcriber(api_cfg, ha)
        mode = await tr.resolve()
        text = await tr.transcribe(ogg, "voice.ogg")
        req = fake.requests[-1]
        check(mode.startswith("API") and text == "Enciende la luz de la cocina.", "motor API (Groq) transcribe", text)
        check(req["model"] == "whisper-large-v3-turbo" and req["language"] == "es" and req["size"] == len(ogg)
              and "Cocina" in req["prompt"], "envía el OGG tal cual, idioma y nombres de estancias como pista", req)
        bad = Transcriber(dataclasses.replace(api_cfg, stt_api_key="mala"), ha)
        try:
            await bad.transcribe(ogg)
            check(False, "clave incorrecta debería fallar")
        except STTError as exc:
            check("401" in str(exc), "clave incorrecta → error legible")
        await tr.close(); await bad.close()
    finally:
        await runner.cleanup()

    fha._set("stt.speech_to_phrase", "unknown")
    fha._set("stt.home_assistant_cloud", "unknown")
    tr = Transcriber(cfg, ha)
    mode = await tr.resolve()
    text = await tr.transcribe(ogg)
    eid, header, body = fha.stt_requests[-1]
    check(mode == "Home Assistant stt.home_assistant_cloud" and eid == "stt.home_assistant_cloud",
          "auto elige HA Cloud e ignora Speech-to-Phrase", mode)
    check(text == "apaga la luz del salón" and "language=es-ES" in header and body[:4] == b"RIFF",
          "motor Home Assistant: WAV + cabecera X-Speech-Content + idioma es-ES", header)
    del fha.states["stt.home_assistant_cloud"]
    only_phrase = Transcriber(cfg, ha)
    check((await only_phrase.resolve()).startswith("desactivadas") and not only_phrase.enabled,
          "solo Speech-to-Phrase → desactivado con aviso")
    try:
        await only_phrase.transcribe(ogg)
    except STTError as exc:
        check("console.groq.com" in str(exc), "sin motor: el bot explica cómo configurarlo")

    seen: list[str] = []
    sent: list[str] = []

    class StubBackend:
        async def ask(self, ctx, text):
            seen.append(text)
            return "Hecho."

    class StubBot:
        async def send_message(self, chat_id, text, **kw):
            sent.append(text)

        async def send_chat_action(self, *a, **k):
            pass

    bot = TelegramAgentBot(cfg, ha, StubBackend())  # type: ignore[arg-type]
    bot.application = SimpleNamespace(bot=StubBot())  # type: ignore[assignment]
    bot.transcriber = tr
    text = await bot.transcribe(ogg, "voice.ogg")
    await bot.run_agent(111, f"[audio] {text}")
    check(seen and seen[-1].endswith("[audio] apaga la luz del salón") and sent[-1] == "Hecho.",
          "la transcripción llega al agente marcada [audio]", seen)


async def test_gemini(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Gemini (notas de voz transcritas por el modelo, esquemas, thought signatures, automatizaciones):")
    import base64
    import dataclasses

    from ha_agent.backends.openai_compat import OpenAIBackend, gemini_schema
    from ha_agent.stt import to_wav16k
    from ha_agent.telegram_bot import TelegramAgentBot

    def walk(node, found):
        if isinstance(node, dict):
            if "anyOf" in node or "default" in node or (node.get("type") == "object" and not node.get("properties")):
                found.append(node)
            for v in node.values():
                walk(v, found)
        elif isinstance(node, list):
            for v in node:
                walk(v, found)
        return found

    reg = ToolRegistry(ha, cfg)
    bad = walk([gemini_schema(sp.schema) for sp in reg.specs], [])
    save = next(gemini_schema(sp.schema) for sp in reg.specs if sp.name == "save_config")
    check(not bad and save["properties"]["config"]["type"] == "string",
          "esquemas sin anyOf/default/objetos vacíos; config pasa a texto YAML/JSON", bad[:2])

    fake = FakeGemini()
    runner, port = await serve(fake.app())
    try:
        gcfg = dataclasses.replace(cfg, llm_backend="openai", model="gemini-test-flash", openai_api_key="AIza-test",
                                   openai_base_url=f"http://127.0.0.1:{port}/v1beta/openai")
        backend = OpenAIBackend(gcfg, ha, ToolRegistry(ha, gcfg))
        check(backend.supports_audio, "auto detecta Gemini → el modelo transcribe las notas de voz")

        import logging as _logging
        records: list[str] = []
        handler = _logging.Handler()
        handler.emit = lambda r: records.append(r.getMessage())  # type: ignore[assignment]
        _logging.getLogger("ha_agent.backends.openai_compat").addHandler(handler)
        _logging.getLogger("ha_agent.backends.openai_compat").setLevel(_logging.INFO)
        await backend.self_check()
        wrong = OpenAIBackend(dataclasses.replace(gcfg, model="gemini-no-existe"), ha, ToolRegistry(ha, gcfg))
        await wrong.self_check()
        await wrong.close()
        check(any("disponible" in r for r in records) and any("no existe" in r and "gemini-test-flash" in r for r in records),
              "comprueba al arrancar que el modelo existe y sugiere alternativas", records)

        fha.states["light.cocina"]["state"] = "off"
        wav = to_wav16k(make_ogg_opus(1.5))
        ctx = FakeCtx()
        heard = await backend.transcribe_audio(wav)
        stt_req = fake.requests[0]
        audio_part = next(p for p in stt_req["messages"][-1]["content"] if p["type"] == "input_audio")
        check(base64.b64decode(audio_part["input_audio"]["data"])[:4] == b"RIFF" and audio_part["input_audio"]["format"] == "wav",
              "el audio va como input_audio WAV en base64")
        check("tools" not in stt_req and all(m["role"] != "system" for m in stt_req["messages"]),
              "la transcripción va sin herramientas ni prompt de sistema", stt_req.keys())
        check(heard == "Enciende la luz de la cocina.", "el modelo transcribe (sin comillas)", heard)
        answer = await backend.ask(ctx, f"[lunes 14/12/2026 09:30] [audio] {heard}")
        second = fake.requests[2]["messages"]
        assistant = next(m for m in second if m["role"] == "assistant")
        check(assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-a1",
              "devuelve la thought signature de Gemini en el paso siguiente")
        check("encendida" in answer and fha.states["light.cocina"]["state"] == "on",
              "actúa a partir de la transcripción", answer)

        before = set(fha.automations)
        ctx.confirmations.clear()
        answer = await backend.ask(ctx, "crea una automatización que me avise si se abre la puerta")
        new = set(fha.automations) - before
        conf = fha.automations[next(iter(new))] if new else {}
        check(new and conf["alias"] == "Aviso puerta" and conf["triggers"][0]["trigger"] == "state"
              and ctx.confirmations and "Crear" in ctx.confirmations[-1][0],
              "Gemini crea una automatización (config en YAML) tras confirmar", conf)
        await backend.close()
    finally:
        await runner.cleanup()

    got: list = []
    replies: list[str] = []

    class AudioBackend:
        supports_audio = True

        async def transcribe_audio(self, wav):
            got.append(("stt", wav[:4]))
            return "apaga la cafetera del salón"

        async def ask(self, ctx, text):
            got.append(("ask", text))
            return "Cafetera apagada."

    class StubBot:
        async def send_message(self, chat_id, text, **kw):
            replies.append(text)

        async def send_chat_action(self, *a, **k):
            pass

    ogg = make_ogg_opus(1.0)

    async def reply_text(text, **kw):
        replies.append(text)

    async def get_file():
        async def download_as_bytearray():
            return bytearray(ogg)
        return SimpleNamespace(download_as_bytearray=download_as_bytearray)

    voice = SimpleNamespace(duration=1, get_file=get_file)
    message = SimpleNamespace(voice=voice, audio=None, video_note=None, chat_id=111, reply_text=reply_text)
    update = SimpleNamespace(effective_user=SimpleNamespace(id=111, username="u"),
                             effective_chat=SimpleNamespace(id=111, type="private"), effective_message=message)
    bot = TelegramAgentBot(cfg, ha, AudioBackend())  # type: ignore[arg-type]
    bot.application = SimpleNamespace(bot=StubBot())  # type: ignore[assignment]
    await bot.on_audio(update, None)  # type: ignore[arg-type]
    check(got[0] == ("stt", b"RIFF") and got[1][0] == "ask" and got[1][1].endswith("[audio] apaga la cafetera del salón")
          and replies[:2] == ["🎙️ «apaga la cafetera del salón»", "Cafetera apagada."],
          "nota de voz: el modelo transcribe, se muestra «🎙️ …» y el agente actúa con el texto", (got, replies))


async def test_openrouter(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("OpenRouter (detección de audio/herramientas, routing, transcripción con la misma clave):")
    import dataclasses
    import logging as _logging

    from ha_agent.backends.openai_compat import OpenAIBackend
    from ha_agent.stt import Transcriber, to_wav16k

    fake = FakeOpenRouter()
    runner, port = await serve(fake.app())
    records: list[str] = []
    handler = _logging.Handler()
    handler.emit = lambda r: records.append(r.getMessage())  # type: ignore[assignment]
    _logging.getLogger("ha_agent.backends.openai_compat").addHandler(handler)
    try:
        base = dataclasses.replace(cfg, llm_backend="openai", openai_api_key="sk-or-test",
                                   openai_base_url=f"http://127.0.0.1:{port}/api/v1")
        # el fake corre en 127.0.0.1: forzamos la detección de OpenRouter por URL
        import ha_agent.backends.openai_compat as oc
        orig = oc.is_openrouter
        oc.is_openrouter = lambda c: True
        voxtral = OpenAIBackend(dataclasses.replace(base, model="mistralai/voxtral-small-24b-2507"), ha, ToolRegistry(ha, base))
        await voxtral.self_check()
        check(voxtral.supports_audio, "detecta que Voxtral acepta audio (catálogo)")
        listing = next((r for r in records if "audio + herramientas" in r), "")
        check(listing.index("voxtral") < listing.index("qwen3.8-omni") and "text-only" not in listing
              and "audio-no-tools" not in listing, "lista los modelos con audio + herramientas por precio", listing)

        heard = await voxtral.transcribe_audio(to_wav16k(make_ogg_opus(1.0)))
        body, _ = fake.chat_requests[-1]
        check(heard == "¿Qué temperatura hace en el salón?" and "tools" not in body and "provider" not in body,
              "Voxtral transcribe la nota de voz en una petición sin herramientas", (heard, body.keys()))
        await voxtral.ask(FakeCtx(), f"[audio] {heard}")
        body, headers = fake.chat_requests[-1]
        check(body["provider"] == {"require_parameters": True} and headers.get("X-Title") == "HA Telegram Agent",
              "pide proveedores con tool calling y se identifica", body.get("provider"))

        text_only = OpenAIBackend(dataclasses.replace(base, model="cheap/text-only"), ha, ToolRegistry(ha, base))
        await text_only.self_check()
        check(not text_only.supports_audio, "modelo solo texto → notas de voz por transcripción")
        records.clear()
        no_tools = OpenAIBackend(dataclasses.replace(base, model="cheap/audio-no-tools"), ha, ToolRegistry(ha, base))
        await no_tools.self_check()
        check(any("no admite herramientas" in r for r in records), "avisa si el modelo no admite herramientas")

        # La URL contiene «openrouter.ai» (en el fragmento) para activar la reutilización de la clave.
        tr2 = Transcriber(dataclasses.replace(base, model="cheap/text-only",
                                              openai_base_url=f"http://127.0.0.1:{port}/api/v1#openrouter.ai"), ha)
        st_mode = await tr2.resolve()
        tr2.api_base = f"http://127.0.0.1:{port}/api/v1"
        text = await tr2.transcribe(make_ogg_opus(1.0))
        req = fake.stt_requests[-1]
        check(st_mode.startswith("API") and req["model"] == "openai/whisper-large-v3" and req["auth"] == "Bearer sk-or-test"
              and text == "apaga el aerotermo", "sin stt_api_key, transcribe con Whisper usando la clave de OpenRouter", req)
        for b in (voxtral, text_only, no_tools):
            await b.close()
        await tr2.close()
        oc.is_openrouter = orig
    finally:
        _logging.getLogger("ha_agent.backends.openai_compat").removeHandler(handler)
        await runner.cleanup()


async def test_openai_backend(ha: HAClient, cfg: Config) -> None:
    print("Backend compatible OpenAI (bucle agéntico completo):")
    from ha_agent.backends.openai_compat import OpenAIBackend

    fake = FakeOpenAI()
    runner, port = await serve(fake.app())
    try:
        cfg.openai_base_url = f"http://127.0.0.1:{port}/v1"
        backend = OpenAIBackend(cfg, ha, ToolRegistry(ha, cfg))
        ctx = FakeCtx()
        answer = await backend.ask(ctx, "[martes 08/12/2026 21:00] enciende la luz de la cocina")
        check("encendida" in answer, "respuesta final", answer)
        check(len(fake.requests) == 3, "3 llamadas al modelo (buscar → actuar → responder)", len(fake.requests))
        check("Casa Test" in fake.requests[0]["messages"][0]["content"] and "Cocina" in fake.requests[0]["messages"][0]["content"],
              "prompt de sistema con ubicación y áreas")
        await backend.ask(ctx, "gracias")
        hist = fake.requests[3]["messages"]  # primera llamada del segundo turno
        check([m["role"] for m in hist] == ["system", "user", "assistant", "user"], "historial compacto entre turnos",
              [m["role"] for m in hist])
        await backend.close()
    finally:
        await runner.cleanup()


async def test_claude_backend(fha: FakeHA, ha: HAClient, cfg: Config) -> None:
    print("Backend Claude Agent SDK (CLI real contra API Anthropic falsa):")
    from ha_agent.backends.claude_sdk import ClaudeBackend

    fake = FakeAnthropic()
    runner, port = await serve(fake.app())
    os.environ["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}"
    try:
        fha.states["lock.puerta_principal"]["state"] = "locked"
        cfg.llm_backend, cfg.model, cfg.anthropic_api_key = "claude", "claude-sonnet-5-5", "sk-ant-fake"
        backend = ClaudeBackend(cfg, ha, ToolRegistry(ha, cfg))
        ctx = FakeCtx(answer=True)
        answer = await asyncio.wait_for(backend.ask(ctx, "[martes 08/12/2026 21:00] abre la puerta"), timeout=120)
        check("cerradura abierta" in answer, "respuesta final del agente", answer)
        check(ctx.confirmations and fha.states["lock.puerta_principal"]["state"] == "unlocked",
              "la herramienta MCP in-process pidió confirmación y ejecutó")
        main = fake.main_requests[0]
        names = [t["name"] for t in main["tools"]]
        dangerous = {"Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch", "WebSearch", "Task", "Agent", "NotebookEdit"}
        check(not dangerous & set(names) and all(n.startswith("mcp__ha__") or n == "DeferredToolPlaceholder" for n in names),
              "sin herramientas integradas de Claude Code (Bash, ficheros, web…)", names)
        system = main["system"] if isinstance(main["system"], str) else " ".join(b.get("text", "") for b in main["system"])
        check("agente domótico" in system, "usa nuestro prompt de sistema")
        first_result = next(b for m in fake.main_requests[1]["messages"] if m["role"] == "user" and isinstance(m["content"], list)
                            for b in m["content"] if b.get("type") == "tool_result")
        check("light.cocina" in json.dumps(first_result), "el resultado de la herramienta vuelve al modelo")
        # Segundo turno en la misma sesión (misma tarea/proceso).
        fake.main_requests.clear()
        answer2 = await asyncio.wait_for(backend.ask(ctx, "y ahora otra vez"), timeout=120)
        check(bool(answer2) and len(fake.main_requests[0]["messages"]) > 1, "la sesión conserva el contexto entre mensajes")
        await backend.reset(ctx.chat_id)
        await backend.close()
        if fake.other_paths:
            print("    (otras rutas pedidas por el CLI:", sorted(set(fake.other_paths)), ")")
    finally:
        os.environ.pop("ANTHROPIC_BASE_URL", None)
        await runner.cleanup()


async def main() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        test_config_options(Path(tmp))
    fha = FakeHA()
    runner, port = await serve(fha.app())
    cfg = make_cfg(port)
    ha = HAClient(cfg.ha_rest_url, cfg.ha_ws_url, cfg.ha_token)
    await ha.start()
    try:
        await ha.wait_until_ready(10)
        await test_tools(fha, ha, cfg)
        await test_notify(fha, ha, cfg)
        await test_voice(fha, ha, cfg)
        await test_stt(fha, ha, cfg)
        await test_gemini(fha, ha, cfg)
        await test_openrouter(fha, ha, cfg)
        await test_openai_backend(ha, cfg)
        if "--claude" in sys.argv:
            await test_claude_backend(fha, ha, cfg)
    finally:
        await ha.close()
        await runner.cleanup()
    print(f"\nOK: {len(PASSED)} comprobaciones superadas.")


if __name__ == "__main__":
    asyncio.run(main())
