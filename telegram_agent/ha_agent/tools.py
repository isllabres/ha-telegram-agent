"""Herramientas que el agente puede usar sobre Home Assistant.

Cada herramienta recibe un ChatContext para poder pedir confirmación en Telegram antes de
acciones sensibles. La confirmación ocurre dentro de la herramienta, así funciona igual con
cualquier backend de LLM.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import statistics
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Protocol
from zoneinfo import ZoneInfo

import yaml

from .config import Config
from .ha_client import HAClient, HAError

log = logging.getLogger(__name__)

MAX_RESULT_CHARS = 6000
_SLUG = re.compile(r"^[a-z0-9_]+$")
HELPER_TYPES = (
    "input_boolean", "input_number", "input_text", "input_select",
    "input_datetime", "input_button", "counter", "timer",
)

# Sinónimos en español → términos que aparecen en entity_id / device_class.
SYNONYMS: dict[str, list[str]] = {
    "luz": ["light"], "luces": ["light"], "lampara": ["light"], "bombilla": ["light"],
    "enchufe": ["switch", "plug", "outlet"], "enchufes": ["switch", "plug", "outlet"],
    "interruptor": ["switch", "input_boolean"], "persiana": ["cover", "blind", "shutter"],
    "persianas": ["cover", "blind", "shutter"], "toldo": ["cover", "awning"],
    "camara": ["camera"], "camaras": ["camera"], "temperatura": ["temperature"],
    "humedad": ["humidity"], "puerta": ["door"], "ventana": ["window"],
    "movimiento": ["motion", "occupancy"], "presencia": ["presence", "occupancy"],
    "riego": ["irrigation", "rain_bird", "sprinkler", "zone", "valve"],
    "calefaccion": ["climate", "heating", "heat"], "termostato": ["climate", "thermostat"],
    "alarma": ["alarm"], "aspiradora": ["vacuum"], "robot": ["vacuum"], "bateria": ["battery"],
    "consumo": ["power", "energy"], "potencia": ["power"], "energia": ["energy"],
    "solar": ["solar", "pv", "sungrow"], "placas": ["solar", "pv"], "aerotermo": ["water_heater"],
    "automatizacion": ["automation"], "escena": ["scene"], "tiempo": ["weather"],
}


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text).lower())
    return "".join(c for c in text if not unicodedata.combining(c))


def clip(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n…[recortado, {len(text) - limit} caracteres más]"


def to_yaml(obj: Any) -> str:
    return yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, default_flow_style=False)


class ToolError(Exception):
    """Error que se devuelve al modelo como resultado de la herramienta (para que se corrija)."""


class ChatContext(Protocol):
    chat_id: int

    async def confirm(self, title: str, details: str) -> bool: ...

    async def send_text(self, text: str) -> None: ...

    async def send_photo(self, data: bytes, caption: str) -> None: ...


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict
    handler: Callable[..., Awaitable[str]]


@dataclass
class ScheduledCall:
    id: str
    chat_id: int
    when: datetime
    description: str
    task: asyncio.Task


class ToolRegistry:
    def __init__(self, ha: HAClient, cfg: Config):
        self.ha = ha
        self.cfg = cfg
        self.scheduled: dict[str, ScheduledCall] = {}
        self.specs: list[ToolSpec] = self._build_specs()
        self._by_name = {s.name: s for s in self.specs}

    # ------------------------------------------------------------------ ejecución
    async def execute(self, name: str, args: dict | None, ctx: ChatContext) -> tuple[str, bool]:
        """Devuelve (texto, es_error). Nunca lanza: los errores vuelven al modelo."""
        spec = self._by_name.get(name)
        if spec is None:
            return f"Herramienta desconocida: {name}", True
        args = args or {}
        log.info("tool %s %s", name, json.dumps(args, ensure_ascii=False)[:500])
        try:
            return clip(await spec.handler(ctx, **args)), False
        except ToolError as exc:
            return str(exc), True
        except HAError as exc:
            return str(exc), True
        except TypeError as exc:
            log.warning("Argumentos no válidos para %s: %s", name, exc)
            return f"Argumentos no válidos para {name}: {exc}", True
        except Exception as exc:  # noqa: BLE001
            log.exception("Fallo en herramienta %s", name)
            return f"Error inesperado en {name}: {type(exc).__name__}: {exc}", True

    # ------------------------------------------------------------------ utilidades
    async def _tz(self) -> ZoneInfo:
        try:
            return ZoneInfo((await self.ha.get_config()).get("time_zone") or "UTC")
        except Exception:  # noqa: BLE001
            return ZoneInfo("UTC")

    def _check_domains(self, domain: str, entity_ids: list[str]) -> set[str]:
        """Lanza si hay dominios bloqueados; devuelve los que requieren confirmación."""
        domains = {domain} | {e.split(".", 1)[0] for e in entity_ids}
        blocked = domains & self.cfg.blocked_domains
        if blocked:
            raise ToolError(f"Acción bloqueada por configuración (dominios: {', '.join(sorted(blocked))}).")
        return domains & self.cfg.confirm_domains

    @staticmethod
    def _as_list(value: Any) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return [str(v) for v in value]

    @staticmethod
    def _parse_obj(value: Any, what: str) -> dict:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = yaml.safe_load(value)
            except yaml.YAMLError as exc:
                raise ToolError(f"{what} no es YAML/JSON válido: {exc}") from exc
            if isinstance(parsed, dict):
                return parsed
        raise ToolError(f"{what} debe ser un objeto.")

    # ------------------------------------------------------------------ lectura
    async def search_entities(self, ctx: ChatContext, query: str = "", domain: str = "",
                              area: str = "", limit: int = 30) -> str:
        states = await self.ha.get_states()
        areas = await self.ha.area_map()
        tokens = norm(query).split()
        domain = domain.strip().lower()
        area_q = norm(area).strip()
        rows = []
        for s in states:
            eid = s["entity_id"]
            if domain and not eid.startswith(domain + "."):
                continue
            attrs = s.get("attributes", {})
            name = attrs.get("friendly_name", "")
            ent_area = areas.get(eid, "")
            if area_q and area_q not in norm(ent_area):
                continue
            hay = norm(f"{eid.replace('_', ' ').replace('.', ' ')} {name} {ent_area} {attrs.get('device_class', '')}")
            score = 0.0
            if tokens:
                hits = sum(1 for t in tokens if t in hay or any(syn in hay for syn in SYNONYMS.get(t, [])))
                if hits == 0:
                    continue
                score = hits / len(tokens) + (0.5 if norm(query) in norm(name) else 0)
            unit = attrs.get("unit_of_measurement", "")
            rows.append((score, eid, name, f"{s['state']}{' ' + unit if unit else ''}", ent_area or "-"))
        rows.sort(key=lambda r: (-r[0], r[1]))
        limit = max(1, min(int(limit), 100))
        if not rows:
            return "Sin resultados. Prueba otros términos (español/inglés), otro dominio o sin filtros."
        lines = [f"{len(rows)} entidades (mostrando {min(limit, len(rows))}). Formato: entity_id | nombre | estado | área"]
        lines += [f"{eid} | {name} | {state} | {ar}" for _, eid, name, state, ar in rows[:limit]]
        return "\n".join(lines)

    async def get_states(self, ctx: ChatContext, entity_ids: Any) -> str:
        out = []
        for eid in self._as_list(entity_ids)[:20]:
            st = await self.ha.get_state(eid)
            if st is None:
                out.append({"entity_id": eid, "error": "no existe"})
                continue
            attrs = {k: v for k, v in st.get("attributes", {}).items() if k not in {"entity_picture", "icon"}}
            out.append({
                "entity_id": eid,
                "state": st.get("state"),
                "last_changed": st.get("last_changed"),
                "attributes": attrs,
            })
        return json.dumps(out, ensure_ascii=False, default=str)

    async def list_services(self, ctx: ChatContext, domain: str) -> str:
        domain = domain.strip().lower()
        for entry in await self.ha.get_services():
            if entry.get("domain") != domain:
                continue
            out = {}
            for svc, meta in entry.get("services", {}).items():
                fields = {}
                for fname, fmeta in (meta.get("fields") or {}).items():
                    if not isinstance(fmeta, dict):
                        continue
                    if "fields" in fmeta and "selector" not in fmeta:  # sección colapsable
                        for sub, smeta in fmeta["fields"].items():
                            fields[sub] = _field_summary(smeta)
                    else:
                        fields[fname] = _field_summary(fmeta)
                out[svc] = {
                    "description": (meta.get("description") or "")[:200],
                    "target": bool(meta.get("target")),
                    "fields": fields,
                    **({"response": meta["response"]} if meta.get("response") else {}),
                }
            return json.dumps(out, ensure_ascii=False)
        return f"El dominio '{domain}' no tiene servicios (¿integración no cargada?)."

    async def get_history(self, ctx: ChatContext, entity_id: str, hours: float = 24) -> str:
        hours = max(0.1, min(float(hours), 24 * 14))
        tz = await self._tz()
        end = datetime.now(timezone.utc)
        rows = await self.ha.get_history(entity_id, end - timedelta(hours=hours), end)
        if not rows:
            return f"Sin historial para {entity_id} en las últimas {hours:g} h."
        points = [(r.get("last_changed") or r.get("last_updated"), r.get("state")) for r in rows]

        def local(ts: str | None) -> str:
            if not ts:
                return "?"
            return datetime.fromisoformat(ts).astimezone(tz).strftime("%d/%m %H:%M")

        numeric = []
        for ts, st in points:
            try:
                numeric.append((ts, float(st)))
            except (TypeError, ValueError):
                pass
        if len(numeric) >= max(3, len(points) // 2):
            vals = [v for _, v in numeric]
            step = max(1, len(numeric) // 24)
            sample = ", ".join(f"{local(ts)}={v:g}" for ts, v in numeric[::step])
            return (
                f"{entity_id}, últimas {hours:g} h, {len(vals)} muestras: min={min(vals):g} max={max(vals):g} "
                f"media={statistics.fmean(vals):.2f} actual={vals[-1]:g}\nMuestreo: {sample}"
            )
        counts: dict[str, int] = {}
        for _, st in points:
            counts[str(st)] = counts.get(str(st), 0) + 1
        changes = "\n".join(f"{local(ts)} → {st}" for ts, st in points[-60:])
        return f"{entity_id}, últimas {hours:g} h. Cambios por estado: {counts}\nÚltimos cambios:\n{changes}"

    async def render_template(self, ctx: ChatContext, template: str) -> str:
        return await self.ha.render_template(template)

    async def list_automations(self, ctx: ChatContext, query: str = "") -> str:
        tz = await self._tz()
        tokens = norm(query).split()
        lines = []
        for s in await self.ha.get_states():
            if not s["entity_id"].startswith("automation."):
                continue
            attrs = s.get("attributes", {})
            alias = attrs.get("friendly_name", "")
            if tokens and not all(t in norm(f"{s['entity_id']} {alias}") for t in tokens):
                continue
            last = attrs.get("last_triggered")
            last_txt = datetime.fromisoformat(last).astimezone(tz).strftime("%d/%m %H:%M") if last else "nunca"
            lines.append(f"{s['entity_id']} | {alias} | {s['state']} | última: {last_txt} | id: {attrs.get('id', '-')}")
        if not lines:
            return "No hay automatizaciones que coincidan."
        return "entity_id | alias | estado | última ejecución | id\n" + "\n".join(lines)

    # ------------------------------------------------------------------ escritura
    async def call_service(self, ctx: ChatContext, domain: str, service: str, entity_id: Any = None,
                           area_id: Any = None, device_id: Any = None, data: Any = None,
                           return_response: bool = False) -> str:
        domain, service = domain.strip().lower(), service.strip().lower()
        if not (_SLUG.match(domain) and _SLUG.match(service)):
            raise ToolError("domain y service deben ser identificadores simples, p. ej. light / turn_on.")
        entity_ids = self._as_list(entity_id)
        payload = self._parse_obj(data, "data") if data not in (None, "", {}) else {}
        target = payload.pop("target", None)
        if isinstance(target, dict):  # la API REST espera los campos de target en el nivel superior
            payload.update(target)
        entity_ids = entity_ids or self._as_list(payload.pop("entity_id", None))
        if entity_ids:
            payload["entity_id"] = entity_ids
        if area_id:
            payload["area_id"] = self._as_list(area_id)
        if device_id:
            payload["device_id"] = self._as_list(device_id)
        sensitive = self._check_domains(domain, entity_ids)
        if sensitive:
            ok = await ctx.confirm(f"¿Ejecutar {domain}.{service}?", to_yaml(payload) if payload else "(sin datos)")
            if not ok:
                return "El usuario ha CANCELADO la acción. No la reintentes salvo que lo pida de nuevo."
        return await self._do_call(domain, service, payload, entity_ids, return_response)

    async def _do_call(self, domain: str, service: str, payload: dict, entity_ids: list[str],
                       return_response: bool) -> str:
        try:
            result = await self.ha.call_service(domain, service, payload, return_response)
        except HAError as exc:
            if exc.status == 400 and not return_response and "response" in exc.message.lower():
                result, return_response = await self.ha.call_service(domain, service, payload, True), True
            else:
                raise
        if return_response and isinstance(result, dict):
            return "OK. Respuesta del servicio:\n" + json.dumps(result.get("service_response"), ensure_ascii=False, default=str)
        msg = f"OK: {domain}.{service} ejecutado."
        if entity_ids:
            await asyncio.sleep(0.8)
            after = []
            for eid in entity_ids[:10]:
                st = await self.ha.get_state(eid)
                if st:
                    after.append(f"{eid}={st.get('state')}")
            if after:
                msg += " Estado ahora: " + ", ".join(after)
        return msg

    async def schedule_service_call(self, ctx: ChatContext, delay_minutes: float, domain: str, service: str,
                                    entity_id: Any = None, data: Any = None, note: str = "") -> str:
        delay = float(delay_minutes)
        if not 0 < delay <= 24 * 60:
            raise ToolError("delay_minutes debe estar entre 0 y 1440. Para más, crea una automatización.")
        domain, service = domain.strip().lower(), service.strip().lower()
        entity_ids = self._as_list(entity_id)
        payload = self._parse_obj(data, "data") if data not in (None, "", {}) else {}
        if entity_ids:
            payload["entity_id"] = entity_ids
        if self._check_domains(domain, entity_ids):
            details = f"Dentro de {delay:g} min:\n{domain}.{service}\n{to_yaml(payload) if payload else ''}"
            if not await ctx.confirm("¿Programar acción sensible?", details):
                return "El usuario ha CANCELADO la programación."
        tz = await self._tz()
        when = datetime.now(tz) + timedelta(minutes=delay)
        call_id = secrets.token_hex(3)
        desc = f"{domain}.{service} {', '.join(entity_ids)} {note}".strip()

        async def runner() -> None:
            try:
                await asyncio.sleep(delay * 60)
                result = await self._do_call(domain, service, payload, entity_ids, False)
                await ctx.send_text(f"⏰ Acción programada ejecutada: {desc}\n{result}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                await ctx.send_text(f"⚠️ Falló la acción programada ({desc}): {exc}")
            finally:
                self.scheduled.pop(call_id, None)

        task = asyncio.create_task(runner(), name=f"scheduled-{call_id}")
        self.scheduled[call_id] = ScheduledCall(call_id, ctx.chat_id, when, desc, task)
        return (f"Programado (id {call_id}) para las {when:%H:%M}: {desc}. "
                "Ojo: si la app se reinicia antes, se pierde.")

    async def scheduled_actions(self, ctx: ChatContext, action: str = "list", id: str = "") -> str:  # noqa: A002
        if action == "cancel":
            item = self.scheduled.get(id)
            if not item or item.chat_id != ctx.chat_id:
                raise ToolError(f"No hay ninguna acción programada con id {id}.")
            item.task.cancel()
            self.scheduled.pop(id, None)
            return f"Cancelada: {item.description}"
        mine = [s for s in self.scheduled.values() if s.chat_id == ctx.chat_id]
        if not mine:
            return "No hay acciones programadas."
        return "\n".join(f"{s.id} | {s.when:%d/%m %H:%M} | {s.description}" for s in sorted(mine, key=lambda s: s.when))

    # ------------------------------------------------------------------ configuración (automatizaciones/scripts)
    async def _resolve_automation_id(self, ref: str) -> str:
        ref = ref.strip()
        if ref.startswith("automation."):
            st = await self.ha.get_state(ref)
            if not st or not st.get("attributes", {}).get("id"):
                raise ToolError(f"{ref} no existe o no es editable (¿definida en YAML sin id?).")
            return str(st["attributes"]["id"])
        return ref

    @staticmethod
    def _script_id(ref: str) -> str:
        sid = ref.strip().removeprefix("script.")
        if not _SLUG.match(sid):
            raise ToolError("El id de un script debe ser snake_case: minúsculas, números y _.")
        return sid

    async def get_config(self, ctx: ChatContext, kind: str, id: str) -> str:  # noqa: A002
        kind = _kind(kind)
        item_id = await self._resolve_automation_id(id) if kind == "automation" else self._script_id(id)
        conf = await self.ha.get_config_item(kind, item_id)
        if conf is None:
            raise ToolError(f"No encuentro la configuración de {kind} '{id}'.")
        return f"id: {item_id}\n{to_yaml(conf)}"

    async def save_config(self, ctx: ChatContext, kind: str, config: Any, id: str = "") -> str:  # noqa: A002
        kind = _kind(kind)
        conf = self._parse_obj(config, "config")
        if kind == "automation":
            item_id = await self._resolve_automation_id(id) if id else str(conf.get("id") or int(time.time() * 1000))
            conf["id"] = item_id
            if not conf.get("alias"):
                raise ToolError("La automatización necesita 'alias'.")
            has_actions = conf.get("actions") or conf.get("action")
            has_triggers = conf.get("triggers") or conf.get("trigger")
            if not (has_actions and has_triggers):
                raise ToolError("La automatización necesita 'triggers' y 'actions'.")
        else:
            item_id = self._script_id(id or str(conf.get("id", "")))
            conf.pop("id", None)
            if not (conf.get("sequence")):
                raise ToolError("El script necesita 'sequence'.")
        existing = await self.ha.get_config_item(kind, item_id)
        verb = "Modificar" if existing else "Crear"
        label = "automatización" if kind == "automation" else "script"
        if self.cfg.confirm_config_changes:
            if not await ctx.confirm(f"{verb} {label}: {conf.get('alias', item_id)}", to_yaml(conf)):
                return f"El usuario ha CANCELADO la operación ({verb.lower()} {label}). No la guardes."
        try:
            await self.ha.save_config_item(kind, item_id, conf)
        except HAError as exc:
            raise ToolError(f"Home Assistant rechazó la configuración: {exc.message}. Corrígela y reintenta.") from exc
        entity = f"script.{item_id}" if kind == "script" else await self._find_automation_entity(item_id)
        return f"OK ({verb.lower()} {label}): {entity or '(entidad aún no visible)'} (id {item_id})."

    async def _find_automation_entity(self, item_id: str) -> str | None:
        for _ in range(10):
            for s in await self.ha.get_states():
                if s["entity_id"].startswith("automation.") and str(s.get("attributes", {}).get("id")) == item_id:
                    return s["entity_id"]
            await asyncio.sleep(0.5)
        return None

    async def delete_config(self, ctx: ChatContext, kind: str, id: str) -> str:  # noqa: A002
        kind = _kind(kind)
        item_id = await self._resolve_automation_id(id) if kind == "automation" else self._script_id(id)
        conf = await self.ha.get_config_item(kind, item_id)
        if conf is None:
            raise ToolError(f"No encuentro {kind} '{id}'.")
        if self.cfg.confirm_config_changes:
            if not await ctx.confirm(f"Borrar {kind}: {conf.get('alias', item_id)}", to_yaml(conf)):
                return "El usuario ha CANCELADO el borrado."
        await self.ha.delete_config_item(kind, item_id)
        return f"Borrado {kind} {item_id}."

    async def create_helper(self, ctx: ChatContext, helper_type: str, name: str, icon: str = "",
                            options: Any = None) -> str:
        helper_type = helper_type.strip().lower()
        if helper_type not in HELPER_TYPES:
            raise ToolError(f"helper_type debe ser uno de: {', '.join(HELPER_TYPES)}")
        payload = self._parse_obj(options, "options") if options not in (None, "", {}) else {}
        payload["name"] = name
        if icon:
            payload["icon"] = icon
        result = await self.ha.ws_call(f"{helper_type}/create", **payload)
        return f"Creado {helper_type}.{result.get('id')} ({name})."

    async def send_camera_snapshot(self, ctx: ChatContext, entity_id: str, caption: str = "") -> str:
        if not entity_id.startswith("camera."):
            raise ToolError("entity_id debe ser una entidad camera.*")
        data = await self.ha.camera_snapshot(entity_id)
        await ctx.send_photo(data, caption or entity_id)
        return "Foto enviada al chat."

    # ------------------------------------------------------------------ definiciones
    def _build_specs(self) -> list[ToolSpec]:
        str_or_list = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
        specs = [
            ToolSpec("search_entities",
                     "Busca entidades de Home Assistant por texto (nombre, entity_id, área, device_class), "
                     "dominio y/o área. Úsala SIEMPRE antes de actuar para obtener entity_id reales.",
                     {"type": "object", "properties": {
                         "query": {"type": "string", "description": "Texto libre, p. ej. 'luz cocina'. Vacío = todas."},
                         "domain": {"type": "string", "description": "Filtra por dominio: light, switch, sensor, climate…"},
                         "area": {"type": "string", "description": "Filtra por nombre de área."},
                         "limit": {"type": "integer", "default": 30}}},
                     self.search_entities),
            ToolSpec("get_states", "Estado completo y atributos de una o varias entidades.",
                     {"type": "object", "properties": {"entity_ids": str_or_list}, "required": ["entity_ids"]},
                     self.get_states),
            ToolSpec("list_services",
                     "Lista los servicios (acciones) de un dominio con sus campos. Consúltalo si no conoces el formato.",
                     {"type": "object", "properties": {"domain": {"type": "string"}}, "required": ["domain"]},
                     self.list_services),
            ToolSpec("call_service",
                     "Ejecuta una acción de Home Assistant (encender, apagar, ajustar, activar escena, lanzar script…). "
                     "Las acciones sensibles piden confirmación al usuario automáticamente.",
                     {"type": "object", "properties": {
                         "domain": {"type": "string", "description": "p. ej. light"},
                         "service": {"type": "string", "description": "p. ej. turn_on"},
                         "entity_id": str_or_list, "area_id": str_or_list, "device_id": str_or_list,
                         "data": {"type": "object", "description": "Datos extra, p. ej. {\"brightness_pct\": 40}"},
                         "return_response": {"type": "boolean", "description": "true para servicios que devuelven datos (p. ej. weather.get_forecasts)"}},
                      "required": ["domain", "service"]},
                     self.call_service),
            ToolSpec("schedule_service_call",
                     "Programa una acción puntual dentro de X minutos (máx. 24 h), p. ej. 'apaga la calefacción en 30 min'. "
                     "Vive en memoria: para algo recurrente crea una automatización.",
                     {"type": "object", "properties": {
                         "delay_minutes": {"type": "number"}, "domain": {"type": "string"}, "service": {"type": "string"},
                         "entity_id": str_or_list, "data": {"type": "object"}, "note": {"type": "string"}},
                      "required": ["delay_minutes", "domain", "service"]},
                     self.schedule_service_call),
            ToolSpec("scheduled_actions", "Lista o cancela acciones programadas con schedule_service_call.",
                     {"type": "object", "properties": {
                         "action": {"type": "string", "enum": ["list", "cancel"]}, "id": {"type": "string"}}},
                     self.scheduled_actions),
            ToolSpec("get_history",
                     "Historial de una entidad en las últimas N horas (estadísticas si es numérica, cambios si no).",
                     {"type": "object", "properties": {
                         "entity_id": {"type": "string"}, "hours": {"type": "number", "default": 24}},
                      "required": ["entity_id"]},
                     self.get_history),
            ToolSpec("render_template",
                     "Evalúa una plantilla Jinja de Home Assistant (solo lectura). Útil para consultas agregadas, "
                     "p. ej. \"{{ states.light | selectattr('state','eq','on') | map(attribute='name') | list }}\".",
                     {"type": "object", "properties": {"template": {"type": "string"}}, "required": ["template"]},
                     self.render_template),
            ToolSpec("list_automations", "Lista automatizaciones con estado, última ejecución e id editable.",
                     {"type": "object", "properties": {"query": {"type": "string"}}},
                     self.list_automations),
            ToolSpec("get_config",
                     "Lee la configuración (YAML) de una automatización o script. id = id interno o entity_id.",
                     {"type": "object", "properties": {
                         "kind": {"type": "string", "enum": ["automation", "script"]}, "id": {"type": "string"}},
                      "required": ["kind", "id"]},
                     self.get_config),
            ToolSpec("save_config",
                     "Crea o modifica una automatización o script en Home Assistant (se pide confirmación). "
                     "Automatización nueva: omite id. Modificar: pasa el id (o entity_id) y la config COMPLETA. "
                     "Script: id obligatorio en snake_case.",
                     {"type": "object", "properties": {
                         "kind": {"type": "string", "enum": ["automation", "script"]},
                         "config": {"type": "object", "description": "Config completa en formato HA (alias, description, triggers, conditions, actions, mode | sequence)."},
                         "id": {"type": "string"}},
                      "required": ["kind", "config"]},
                     self.save_config),
            ToolSpec("delete_config", "Borra una automatización o script (se pide confirmación).",
                     {"type": "object", "properties": {
                         "kind": {"type": "string", "enum": ["automation", "script"]}, "id": {"type": "string"}},
                      "required": ["kind", "id"]},
                     self.delete_config),
            ToolSpec("create_helper",
                     "Crea un ayudante (input_boolean, input_number, input_select, input_text, input_datetime, "
                     "input_button, counter, timer). options según el tipo, p. ej. {\"min\":0,\"max\":30,\"step\":1} "
                     "para input_number u {\"options\":[\"a\",\"b\"]} para input_select.",
                     {"type": "object", "properties": {
                         "helper_type": {"type": "string", "enum": list(HELPER_TYPES)},
                         "name": {"type": "string"}, "icon": {"type": "string", "description": "p. ej. mdi:shield-home"},
                         "options": {"type": "object"}},
                      "required": ["helper_type", "name"]},
                     self.create_helper),
        ]
        if self.cfg.allow_camera_snapshots:
            specs.append(ToolSpec(
                "send_camera_snapshot", "Envía al chat una foto actual de una cámara.",
                {"type": "object", "properties": {"entity_id": {"type": "string"}, "caption": {"type": "string"}},
                 "required": ["entity_id"]},
                self.send_camera_snapshot))
        return specs


def _kind(kind: str) -> str:
    kind = kind.strip().lower()
    if kind not in ("automation", "script"):
        raise ToolError("kind debe ser 'automation' o 'script'.")
    return kind


def _field_summary(meta: dict) -> dict:
    out: dict[str, Any] = {}
    if meta.get("required"):
        out["required"] = True
    if meta.get("example") is not None:
        out["example"] = meta["example"]
    selector = meta.get("selector") or {}
    if selector:
        sel_type, sel_conf = next(iter(selector.items()))
        out["type"] = sel_type
        if isinstance(sel_conf, dict):
            for key in ("min", "max", "unit_of_measurement", "options"):
                if key in sel_conf:
                    out[key] = sel_conf[key]
    if meta.get("description"):
        out["description"] = str(meta["description"])[:120]
    return out
