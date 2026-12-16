"""Servidores falsos para probar sin Home Assistant ni LLM reales:
- FakeHA: API REST + WebSocket mínimos de Home Assistant.
- FakeOpenAI: /v1/chat/completions con un guion de tool-calls.
- FakeAnthropic: /v1/messages (SSE) con un guion de tool_use, para el backend Claude Agent SDK.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from aiohttp import WSMsgType, web

TOKEN = "testtoken"


class FakeHA:
    def __init__(self) -> None:
        self.states: dict[str, dict] = {}
        self.areas = {"light.cocina": "Cocina", "sensor.temperatura_salon": "Salón", "lock.puerta_principal": "Entrada"}
        self.calls: list[tuple[str, str, dict]] = []
        self.automations: dict[str, dict] = {}
        self.scripts: dict[str, dict] = {}
        self.ws_clients: list[tuple[web.WebSocketResponse, dict[str, int]]] = []
        self.helpers: list[dict] = []
        self._set("light.cocina", "off", friendly_name="Luz cocina")
        self._set("lock.puerta_principal", "locked", friendly_name="Cerradura principal")
        self._set("switch.enchufe_aerotermo", "off", friendly_name="Enchufe aerotermo")
        self._set("sensor.temperatura_salon", "21.5", friendly_name="Temperatura salón",
                  unit_of_measurement="°C", device_class="temperature")
        self._add_automation("1700000000000", {"id": "1700000000000", "alias": "Luz porche al anochecer",
                                                "triggers": [{"trigger": "sun", "event": "sunset"}],
                                                "actions": [{"action": "light.turn_on"}], "mode": "single"})

    def _set(self, eid: str, state: str, **attrs) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.states[eid] = {"entity_id": eid, "state": state, "attributes": attrs,
                            "last_changed": now, "last_updated": now}

    def _add_automation(self, aid: str, conf: dict) -> None:
        self.automations[aid] = conf
        slug = re.sub(r"[^a-z0-9]+", "_", conf["alias"].lower()).strip("_")
        self._set(f"automation.{slug}", "on", friendly_name=conf["alias"], id=aid, last_triggered=None)

    @web.middleware
    async def auth(self, request: web.Request, handler):
        if request.path.startswith("/api/") and request.path != "/api/websocket":
            if request.headers.get("Authorization") != f"Bearer {TOKEN}":
                return web.json_response({"message": "Unauthorized"}, status=401)
        return await handler(request)

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth])
        r = app.router
        r.add_get("/api/config", lambda req: web.json_response(
            {"location_name": "Casa Test", "time_zone": "Europe/Madrid", "version": "2026.12.0"}))
        r.add_get("/api/states", lambda req: web.json_response(list(self.states.values())))
        r.add_get("/api/states/{eid}", self.get_state)
        r.add_post("/api/states/{eid}", self.post_state)
        r.add_get("/api/services", self.services)
        r.add_post("/api/services/{domain}/{service}", self.call_service)
        r.add_post("/api/template", self.template)
        r.add_get("/api/history/period/{ts}", self.history)
        r.add_route("*", "/api/config/{kind}/config/{id}", self.config_item)
        r.add_get("/api/camera_proxy/{eid}", lambda req: web.Response(body=b"\xff\xd8fakejpeg", content_type="image/jpeg"))
        r.add_get("/api/websocket", self.websocket)
        r.add_get("/api/stt/{eid}", self.stt_info)
        r.add_post("/api/stt/{eid}", self.stt_process)
        return app

    async def stt_info(self, req: web.Request) -> web.Response:
        return web.json_response({"languages": ["en-US", "es-ES"], "formats": ["wav"], "codecs": ["pcm"],
                                  "sample_rates": [16000], "bit_rates": [16], "channels": [1]})

    async def stt_process(self, req: web.Request) -> web.Response:
        header = req.headers.get("X-Speech-Content", "")
        body = await req.read()
        self.stt_requests = getattr(self, "stt_requests", []) + [(req.match_info["eid"], header, body)]
        ok = "format=wav" in header and "sample_rate=16000" in header and "language=es-ES" in header and body[:4] == b"RIFF"
        return web.json_response({"text": "apaga la luz del salón" if ok else "", "result": "success" if ok else "error"})

    async def get_state(self, req: web.Request) -> web.Response:
        st = self.states.get(req.match_info["eid"])
        return web.json_response(st) if st else web.json_response({"message": "Entity not found."}, status=404)

    async def post_state(self, req: web.Request) -> web.Response:
        body = await req.json()
        self._set(req.match_info["eid"], body["state"], **body.get("attributes", {}))
        self.script_saves = getattr(self, "script_saves", 0)
        return web.json_response(self.states[req.match_info["eid"]], status=201)

    async def services(self, req: web.Request) -> web.Response:
        return web.json_response([
            {"domain": "light", "services": {"turn_on": {"name": "Turn on", "description": "Turn on lights", "target": {},
                                                          "fields": {"brightness_pct": {"selector": {"number": {"min": 0, "max": 100}}}}},
                                              "turn_off": {"description": "Turn off", "target": {}, "fields": {}}}},
            {"domain": "lock", "services": {"unlock": {"description": "Unlock", "target": {}, "fields": {}}}},
            {"domain": "weather", "services": {"get_forecasts": {"description": "Forecasts", "fields": {}, "response": {"optional": False}}}},
        ])

    async def call_service(self, req: web.Request) -> web.Response:
        domain, service = req.match_info["domain"], req.match_info["service"]
        data = await req.json()
        self.calls.append((domain, service, data))
        if domain == "weather" and "return_response" not in req.query:
            return web.Response(status=400, text="Service call requires responses but caller did not ask for responses")
        if domain == "weather":
            return web.json_response({"changed_states": [], "service_response": {"weather.casa": {"forecast": [{"temperature": 12}]}}})
        ids = data.get("entity_id", [])
        ids = [ids] if isinstance(ids, str) else ids
        new = {"turn_on": "on", "turn_off": "off", "unlock": "unlocked", "lock": "locked"}.get(service)
        for eid in ids:
            if eid in self.states and new:
                self.states[eid]["state"] = new
        return web.json_response([self.states[e] for e in ids if e in self.states])

    async def template(self, req: web.Request) -> web.Response:
        tpl = (await req.json())["template"]
        if "area_name(s.entity_id)" in tpl:
            return web.Response(text=json.dumps([[k, v] for k, v in self.areas.items()]))
        if "areas()" in tpl:
            return web.Response(text=json.dumps(sorted(set(self.areas.values()))))
        return web.Response(text="2")

    async def history(self, req: web.Request) -> web.Response:
        eid = req.query.get("filter_entity_id")
        now = datetime.now(timezone.utc)
        pts = [{"state": str(20 + i * 0.5), "last_changed": (now - timedelta(hours=5 - i)).isoformat()} for i in range(6)]
        return web.json_response([pts] if eid == "sensor.temperatura_salon" else [])

    async def config_item(self, req: web.Request) -> web.Response:
        kind, item_id = req.match_info["kind"], req.match_info["id"]
        store = self.automations if kind == "automation" else self.scripts
        if req.method == "GET":
            return web.json_response(store[item_id]) if item_id in store else web.json_response({"message": "Resource not found"}, status=404)
        if req.method == "DELETE":
            store.pop(item_id, None)
            self.states = {k: v for k, v in self.states.items() if v["attributes"].get("id") != item_id}
            return web.json_response({"result": "ok"})
        conf = await req.json()
        if kind == "automation":
            if "triggers" not in conf and "trigger" not in conf:
                return web.json_response({"message": "Message malformed: required key not provided @ data['triggers']"}, status=400)
            self._add_automation(item_id, conf)
        else:
            store[item_id] = conf
            self.script_saves = getattr(self, "script_saves", 0) + 1
            self._set(f"script.{item_id}", "off", friendly_name=conf.get("alias", item_id))
        return web.json_response({"result": "ok"})

    async def websocket(self, req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "auth_required", "ha_version": "2026.12.0"})
        auth = await ws.receive_json()
        if auth.get("access_token") != TOKEN:
            await ws.send_json({"type": "auth_invalid"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok", "ha_version": "2026.12.0"})
        subs: dict[str, int] = {}
        self.ws_clients.append((ws, subs))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            m = json.loads(msg.data)
            if m["type"] == "subscribe_events":
                subs[m["event_type"]] = m["id"]
                await ws.send_json({"id": m["id"], "type": "result", "success": True, "result": None})
            elif m["type"].endswith("/create"):
                helper = {k: v for k, v in m.items() if k not in ("id", "type")}
                slug = re.sub(r"[^a-z0-9]+", "_", helper["name"].lower()).strip("_")
                self.helpers.append({"type": m["type"].split("/")[0], **helper})
                await ws.send_json({"id": m["id"], "type": "result", "success": True, "result": {"id": slug, **helper}})
            else:
                await ws.send_json({"id": m["id"], "type": "result", "success": False,
                                    "error": {"code": "unknown_command", "message": "Unknown command."}})
        return ws

    async def fire(self, event_type: str, data: dict) -> None:
        for ws, subs in self.ws_clients:
            if event_type in subs and not ws.closed:
                await ws.send_json({"id": subs[event_type], "type": "event",
                                    "event": {"event_type": event_type, "data": data}})


class FakeSTTAPI:
    """/v1/audio/transcriptions compatible con OpenAI/Groq."""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/audio/transcriptions", self.transcribe)
        return app

    async def transcribe(self, req: web.Request) -> web.Response:
        if req.headers.get("Authorization") != "Bearer gsk_test":
            return web.json_response({"error": {"message": "Invalid API Key"}}, status=401)
        form = await req.post()
        f = form["file"]
        self.requests.append({"model": form.get("model"), "language": form.get("language"), "prompt": form.get("prompt"),
                              "filename": f.filename, "size": len(f.file.read())})
        return web.json_response({"text": " Enciende la luz de la cocina. "})


class FakeOpenRouter:
    """Catálogo /models con modalidades y parámetros, chat y transcripción de OpenRouter."""

    MODELS = [
        {"id": "mistralai/voxtral-small-24b-2507", "pricing": {"prompt": "0.0000001", "completion": "0.0000003"},
         "architecture": {"input_modalities": ["text", "audio", "file"]}, "supported_parameters": ["tools", "tool_choice"]},
        {"id": "qwen/qwen3.8-omni-flash", "pricing": {"prompt": "0.00000015", "completion": "0.00000047"},
         "architecture": {"input_modalities": ["text", "image", "audio", "video"]}, "supported_parameters": ["tools"]},
        {"id": "cheap/text-only", "pricing": {"prompt": "0.00000001", "completion": "0.00000002"},
         "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["tools"]},
        {"id": "cheap/audio-no-tools", "pricing": {"prompt": "0.00000001", "completion": "0.00000001"},
         "architecture": {"input_modalities": ["text", "audio"]}, "supported_parameters": ["temperature"]},
    ]

    def __init__(self) -> None:
        self.chat_requests: list[tuple[dict, dict]] = []
        self.stt_requests: list[dict] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/v1/models", lambda r: web.json_response({"data": self.MODELS}))
        app.router.add_post("/api/v1/chat/completions", self.chat)
        app.router.add_post("/api/v1/audio/transcriptions", self.stt)
        return app

    async def chat(self, req: web.Request) -> web.Response:
        body = await req.json()
        self.chat_requests.append((body, dict(req.headers)))
        audio = isinstance(body["messages"][-1]["content"], list)
        text = "«¿Qué temperatura hace en el salón?»" if audio else "Vale."
        return web.json_response({"choices": [{"message": {"role": "assistant", "content": text}}]})

    async def stt(self, req: web.Request) -> web.Response:
        form = await req.post()
        self.stt_requests.append({"model": form.get("model"), "auth": req.headers.get("Authorization")})
        return web.json_response({"text": "apaga el aerotermo"})


class FakeGemini:
    """Endpoint OpenAI-compatible de Gemini: transcribe audio + thought signatures en tool_calls."""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1beta/openai/chat/completions", self.chat)
        app.router.add_get("/v1beta/openai/models", lambda r: web.json_response(
            {"data": [{"id": "models/gemini-test-flash"}, {"id": "models/gemini-other"}]}))
        return app

    @staticmethod
    def _tool(name: str, args: dict, cid: str) -> dict:
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
                "extra_content": {"google": {"thought_signature": f"sig-{cid}"}}}

    async def chat(self, req: web.Request) -> web.Response:
        body = await req.json()
        self.requests.append(body)
        msgs = body["messages"]
        last_user = next(m for m in reversed(msgs) if m["role"] == "user")
        tool_msgs = [m for m in msgs[msgs.index(last_user):] if m["role"] == "tool"]
        has_audio = isinstance(last_user["content"], list)
        if has_audio:
            # Sin herramientas ni instrucciones de sistema solo sabe transcribir (como Voxtral).
            text = "«Enciende la luz de la cocina.»" if "tools" not in body else "I don't have the tools for that."
            msg = {"role": "assistant", "content": text}
        elif "luz de la cocina" in str(last_user["content"]).lower():
            if not tool_msgs:
                msg = {"role": "assistant", "content": None, "tool_calls": [
                    self._tool("call_service", {"domain": "light", "service": "turn_on", "entity_id": ["light.cocina"]}, "a1")]}
            else:
                msg = {"role": "assistant", "content": "Hecho, ya está encendida."}
        elif "crea" in str(last_user["content"]):
            if not tool_msgs:
                yaml_conf = ("alias: Aviso puerta\ndescription: Prueba\ntriggers:\n  - trigger: state\n"
                             "    entity_id: binary_sensor.puerta\n    to: 'on'\nactions:\n  - event: telegram_agent_notify\n"
                             "    event_data:\n      message: Puerta abierta\nmode: single\n")
                msg = {"role": "assistant", "content": None, "tool_calls": [
                    self._tool("save_config", {"kind": "automation", "config": yaml_conf}, "b1")]}
            else:
                msg = {"role": "assistant", "content": "Automatización creada."}
        else:
            msg = {"role": "assistant", "content": "Vale."}
        return web.json_response({"id": "x", "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]})


class FakeOpenAI:
    """Guion: 1) search_entities, 2) call_service light.turn_on, 3) texto final."""

    def __init__(self) -> None:
        self.requests: list[dict] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.chat)
        return app

    async def chat(self, req: web.Request) -> web.Response:
        body = await req.json()
        self.requests.append(body)
        tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
        if len(tool_msgs) == 0:
            msg = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "search_entities", "arguments": json.dumps({"query": "luz cocina"})}}]}
        elif len(tool_msgs) == 1:
            assert "light.cocina" in tool_msgs[0]["content"], tool_msgs[0]["content"]
            msg = {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "call_service", "arguments": json.dumps(
                    {"domain": "light", "service": "turn_on", "entity_id": "light.cocina"})}}]}
        else:
            msg = {"role": "assistant", "content": "Hecho, la luz de la cocina está encendida."}
        return web.json_response({"id": "x", "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]})


class FakeAnthropic:
    """Mínimo de /v1/messages (streaming SSE) para hacer funcionar el CLI de Claude Code."""

    def __init__(self) -> None:
        self.main_requests: list[dict] = []
        self.other_paths: list[str] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/messages", self.messages)
        app.router.add_route("*", "/{tail:.*}", self.other)
        return app

    async def other(self, req: web.Request) -> web.Response:
        self.other_paths.append(f"{req.method} {req.path}")
        return web.json_response({}, status=404)

    async def messages(self, req: web.Request) -> web.StreamResponse:
        body = await req.json()
        tools = [t.get("name") for t in body.get("tools", [])]
        is_main = "mcp__ha__search_entities" in tools
        if is_main:
            self.main_requests.append(body)
            n_results = sum(1 for m in body["messages"] if m["role"] == "user" and isinstance(m["content"], list)
                            for b in m["content"] if b.get("type") == "tool_result")
            if n_results == 0:
                blocks = [("tool_use", "mcp__ha__search_entities", {"query": "luz cocina"})]
            elif n_results == 1:
                blocks = [("tool_use", "mcp__ha__call_service", {"domain": "lock", "service": "unlock", "entity_id": "lock.puerta_principal"})]
            else:
                blocks = [("text", "Hecho: cerradura abierta tras tu confirmación.", None)]
        else:
            blocks = [("text", "ok", None)]
        stop_reason = "tool_use" if blocks[0][0] == "tool_use" else "end_turn"
        model = body.get("model", "claude-sonnet-5-5")
        message = {"id": "msg_fake", "type": "message", "role": "assistant", "model": model, "content": [],
                   "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
        if not body.get("stream"):
            content = [{"type": "text", "text": b[1]} if b[0] == "text" else
                       {"type": "tool_use", "id": "toolu_fake1", "name": b[1], "input": b[2]} for b in blocks]
            return web.json_response({**message, "content": content, "stop_reason": stop_reason})
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(req)

        async def send(event: str, data: dict) -> None:
            await resp.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())

        await send("message_start", {"type": "message_start", "message": message})
        for i, (kind, a, b) in enumerate(blocks):
            if kind == "text":
                await send("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
                await send("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": a}})
            else:
                await send("content_block_start", {"type": "content_block_start", "index": i,
                                                   "content_block": {"type": "tool_use", "id": f"toolu_fake{len(self.main_requests)}", "name": a, "input": {}}})
                await send("content_block_delta", {"type": "content_block_delta", "index": i,
                                                   "delta": {"type": "input_json_delta", "partial_json": json.dumps(b)}})
            await send("content_block_stop", {"type": "content_block_stop", "index": i})
        await send("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                     "usage": {"output_tokens": 5}})
        await send("message_stop", {"type": "message_stop"})
        await resp.write_eof()
        return resp


async def serve(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, port
