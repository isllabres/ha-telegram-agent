"""Cliente asíncrono de Home Assistant: API REST + WebSocket (comandos y suscripción a eventos)."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import aiohttp

log = logging.getLogger(__name__)

EventCallback = Callable[[dict], Awaitable[None]]

_AREA_MAP_TEMPLATE = (
    "{%- set ns = namespace(items=[]) -%}"
    "{%- for s in states -%}"
    "{%- set a = area_name(s.entity_id) -%}"
    "{%- if a -%}{%- set ns.items = ns.items + [[s.entity_id, a]] -%}{%- endif -%}"
    "{%- endfor -%}"
    "{{ ns.items | tojson }}"
)
_AREA_LIST_TEMPLATE = "{{ areas() | map('area_name') | list | tojson }}"


class HAError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Home Assistant respondió {status}: {message}")
        self.status = status
        self.message = message


class HAClient:
    def __init__(self, rest_url: str, ws_url: str, token: str):
        self.rest_url = rest_url.rstrip("/")
        self.ws_url = ws_url
        self.token = token
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ws_ready = asyncio.Event()
        self._ws_ids = itertools.count(1)
        self._ws_pending: dict[int, asyncio.Future] = {}
        self._handlers: dict[str, list[EventCallback]] = {}
        self._ws_task: asyncio.Task | None = None
        self._area_cache: tuple[float, dict[str, str]] = (0.0, {})
        self._config_cache: tuple[float, dict] = (0.0, {})

    # ------------------------------------------------------------------ ciclo de vida
    async def start(self) -> None:
        self._session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"})
        self._ws_task = asyncio.create_task(self._ws_loop(), name="ha-websocket")

    async def close(self) -> None:
        if self._ws_task:
            self._ws_task.cancel()
            await asyncio.gather(self._ws_task, return_exceptions=True)
        if self._session:
            await self._session.close()

    async def wait_until_ready(self, max_wait: float = 300) -> dict:
        """Espera a que la API REST responda (HA puede estar arrancando)."""
        deadline = time.monotonic() + max_wait
        delay = 2.0
        while True:
            try:
                return await self.get_config(force=True)
            except Exception as exc:  # noqa: BLE001
                if time.monotonic() > deadline:
                    raise
                log.warning("Home Assistant aún no responde (%s); reintento en %.0fs", exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    # ------------------------------------------------------------------ REST
    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       body: Any = None, raw: bool = False, timeout: float = 30) -> Any:
        assert self._session is not None, "HAClient.start() no llamado"
        url = f"{self.rest_url}{path}"
        async with self._session.request(
            method, url, params=params, json=body, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            if raw and resp.status < 400:
                return await resp.read()
            text = await resp.text()
            if resp.status >= 400:
                raise HAError(resp.status, text[:800])
            if not text:
                return None
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text

    async def get_config(self, force: bool = False) -> dict:
        ts, cached = self._config_cache
        if force or not cached or time.monotonic() - ts > 600:
            cached = await self._request("GET", "/config")
            self._config_cache = (time.monotonic(), cached)
        return cached

    async def get_states(self) -> list[dict]:
        return await self._request("GET", "/states")

    async def get_state(self, entity_id: str) -> dict | None:
        try:
            return await self._request("GET", f"/states/{quote(entity_id)}")
        except HAError as exc:
            if exc.status == 404:
                return None
            raise

    async def set_state(self, entity_id: str, state: str, attributes: dict) -> Any:
        return await self._request("POST", f"/states/{quote(entity_id)}", body={"state": state, "attributes": attributes})

    async def stt_info(self, entity_id: str) -> dict:
        return await self._request("GET", f"/stt/{quote(entity_id)}")

    async def stt_process(self, entity_id: str, wav: bytes, language: str) -> dict:
        assert self._session is not None
        header = f"format=wav; codec=pcm; sample_rate=16000; bit_rate=16; channel=1; language={language}"
        async with self._session.post(
            f"{self.rest_url}/stt/{quote(entity_id)}", data=wav,
            headers={"X-Speech-Content": header, "Content-Type": "audio/wav"},
            timeout=aiohttp.ClientTimeout(total=120),
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                raise HAError(resp.status, text[:500])
            return json.loads(text)

    async def get_services(self) -> list[dict]:
        return await self._request("GET", "/services")

    async def render_template(self, template: str) -> str:
        result = await self._request("POST", "/template", body={"template": template})
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    async def call_service(self, domain: str, service: str, data: dict, return_response: bool = False) -> Any:
        params = {"return_response": ""} if return_response else None
        return await self._request("POST", f"/services/{domain}/{service}", params=params, body=data, timeout=60)

    async def get_history(self, entity_id: str, start: datetime, end: datetime) -> list:
        params = {
            "filter_entity_id": entity_id,
            "end_time": end.isoformat(),
            "minimal_response": "",
            "no_attributes": "",
        }
        result = await self._request("GET", f"/history/period/{quote(start.isoformat())}", params=params, timeout=60)
        return result[0] if result else []

    async def get_config_item(self, kind: str, item_id: str) -> dict | None:
        try:
            return await self._request("GET", f"/config/{kind}/config/{quote(item_id)}")
        except HAError as exc:
            if exc.status in (400, 404):
                return None
            raise

    async def save_config_item(self, kind: str, item_id: str, config: dict) -> Any:
        return await self._request("POST", f"/config/{kind}/config/{quote(item_id)}", body=config)

    async def delete_config_item(self, kind: str, item_id: str) -> Any:
        return await self._request("DELETE", f"/config/{kind}/config/{quote(item_id)}")

    async def camera_snapshot(self, entity_id: str) -> bytes:
        return await self._request("GET", f"/camera_proxy/{quote(entity_id)}", raw=True, timeout=30)

    async def area_map(self) -> dict[str, str]:
        ts, cached = self._area_cache
        if not cached or time.monotonic() - ts > 300:
            try:
                pairs = json.loads(await self.render_template(_AREA_MAP_TEMPLATE))
                cached = {eid: area for eid, area in pairs}
            except Exception as exc:  # noqa: BLE001
                log.warning("No pude obtener el mapa de áreas: %s", exc)
                cached = cached or {}
            self._area_cache = (time.monotonic(), cached)
        return cached

    async def area_names(self) -> list[str]:
        try:
            return json.loads(await self.render_template(_AREA_LIST_TEMPLATE))
        except Exception as exc:  # noqa: BLE001
            log.warning("No pude listar áreas: %s", exc)
            return []

    # ------------------------------------------------------------------ WebSocket
    def on_event(self, event_type: str, callback: EventCallback) -> None:
        """Registra un callback para un tipo de evento (se resuscribe tras reconexiones)."""
        first = event_type not in self._handlers
        self._handlers.setdefault(event_type, []).append(callback)
        if first and self._ws is not None and not self._ws.closed:
            asyncio.create_task(self._send_subscribe(event_type))

    async def _send_subscribe(self, event_type: str) -> None:
        if self._ws is None:
            return
        await self._ws.send_json({"id": next(self._ws_ids), "type": "subscribe_events", "event_type": event_type})

    async def ws_call(self, msg_type: str, **payload: Any) -> Any:
        await asyncio.wait_for(self._ws_ready.wait(), timeout=20)
        assert self._ws is not None
        msg_id = next(self._ws_ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._ws_pending[msg_id] = fut
        try:
            await self._ws.send_json({"id": msg_id, "type": msg_type, **payload})
            return await asyncio.wait_for(fut, timeout=30)
        finally:
            self._ws_pending.pop(msg_id, None)

    async def _ws_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                assert self._session is not None
                async with self._session.ws_connect(self.ws_url, heartbeat=30, max_msg_size=0) as ws:
                    first = await ws.receive_json(timeout=20)
                    if first.get("type") != "auth_required":
                        raise RuntimeError(f"Saludo inesperado del WebSocket: {first}")
                    await ws.send_json({"type": "auth", "access_token": self.token})
                    auth = await ws.receive_json(timeout=20)
                    if auth.get("type") != "auth_ok":
                        raise RuntimeError(f"Autenticación WebSocket rechazada: {auth}")
                    self._ws = ws
                    for event_type in self._handlers:
                        await self._send_subscribe(event_type)
                    self._ws_ready.set()
                    backoff = 1.0
                    log.info("WebSocket de Home Assistant conectado (%s)", auth.get("ha_version", "?"))
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            self._dispatch(json.loads(msg.data))
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("WebSocket de HA desconectado: %s", exc)
            finally:
                self._ws_ready.clear()
                self._ws = None
                for fut in self._ws_pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("WebSocket de Home Assistant desconectado"))
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    def _dispatch(self, msg: dict) -> None:
        # HA puede agrupar mensajes en una lista si coalesce está activo.
        if isinstance(msg, list):
            for item in msg:
                self._dispatch(item)
            return
        msg_type = msg.get("type")
        if msg_type == "result":
            fut = self._ws_pending.get(msg.get("id"))
            if fut and not fut.done():
                if msg.get("success"):
                    fut.set_result(msg.get("result"))
                else:
                    err = msg.get("error") or {}
                    fut.set_exception(HAError(0, f"{err.get('code')}: {err.get('message')}"))
        elif msg_type == "event":
            event = msg.get("event") or {}
            for cb in self._handlers.get(event.get("event_type", ""), []):
                asyncio.create_task(self._safe_callback(cb, event))

    @staticmethod
    async def _safe_callback(cb: EventCallback, event: dict) -> None:
        try:
            await cb(event)
        except Exception:  # noqa: BLE001
            log.exception("Error procesando evento %s", event.get("event_type"))
