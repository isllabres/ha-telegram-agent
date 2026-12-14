"""Capa de Telegram: autorización, conversación, confirmaciones con botones y avisos desde HA."""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
from collections import defaultdict

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import InvalidToken, NetworkError, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .backends import Backend
from .config import Config
from .ha_client import HAClient
from .prompts import stamp
from .stt import STTError, Transcriber, to_wav16k
from .voice import VoiceBridge

log = logging.getLogger(__name__)

CONFIRM_TIMEOUT = 180
TG_LIMIT = 4000

HELP = (
    "Hola 👋 Soy el agente de tu Home Assistant. Escríbeme en lenguaje natural, por ejemplo:\n"
    "- ¿Qué luces hay encendidas?\n"
    "- Apaga todo en la planta baja\n"
    "- ¿Cuánto ha producido hoy la solar?\n"
    "- Crea una automatización que me avise si la puerta del jardín se queda abierta 10 minutos\n"
    "- Apaga la calefacción dentro de una hora\n\n"
    "También puedes mandarme notas de voz.\n"
    "Las acciones sensibles y los cambios de automatizaciones te los pediré confirmar con un botón.\n"
    "/reset empieza una conversación nueva."
)


def _chunks(text: str, size: int = TG_LIMIT) -> list[str]:
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            parts.append(line[:size])
            line = line[size:]
        if len(current) + len(line) > size:
            parts.append(current)
            current = ""
        current += line
    if current.strip():
        parts.append(current)
    return parts or ["(vacío)"]


class TelegramChatContext:
    """Implementa ChatContext para un chat concreto."""

    def __init__(self, bot_app: "TelegramAgentBot", chat_id: int):
        self.app = bot_app
        self.chat_id = chat_id
        self.awaiting_confirmation = False
        self.voice_request: str | None = None  # petición de Siri en curso (si la hay)

    @property
    def bot(self):
        return self.app.application.bot

    async def send_text(self, text: str, silent: bool = False) -> None:
        for part in _chunks(text):
            await self.bot.send_message(self.chat_id, part, disable_notification=silent)

    async def send_photo(self, data: bytes, caption: str) -> None:
        await self.bot.send_photo(self.chat_id, photo=data, caption=caption[:1000])

    async def confirm(self, title: str, details: str) -> bool:
        cid = secrets.token_hex(4)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.app.pending[cid] = (self.chat_id, fut)
        body = details if len(details) < 3500 else details[:3500] + "\n…"
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirmar", callback_data=f"cf:{cid}:1"),
            InlineKeyboardButton("❌ Cancelar", callback_data=f"cf:{cid}:0"),
        ]])
        message = await self.bot.send_message(
            self.chat_id,
            f"⚠️ <b>{html.escape(title)}</b>\n<pre>{html.escape(body)}</pre>",
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )
        self.awaiting_confirmation = True
        if self.voice_request and self.app.voice:  # Siri no tiene botones: contesta ya y sigue en Telegram
            request_id, self.voice_request = self.voice_request, None
            try:
                await self.app.voice.publish(request_id, "Necesito que lo confirmes en Telegram.")
            except Exception:  # noqa: BLE001
                log.warning("No pude avisar a Siri de la confirmación pendiente")
        try:
            return await asyncio.wait_for(fut, timeout=CONFIRM_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                await message.edit_reply_markup(reply_markup=None)
                await self.bot.send_message(self.chat_id, "⌛ Sin respuesta: acción cancelada.")
            except TelegramError:
                pass
            return False
        finally:
            self.awaiting_confirmation = False
            self.app.pending.pop(cid, None)


class TelegramAgentBot:
    def __init__(self, cfg: Config, ha: HAClient, backend: Backend):
        self.cfg = cfg
        self.ha = ha
        self.backend = backend
        self.pending: dict[str, tuple[int, asyncio.Future]] = {}
        self.contexts: dict[int, TelegramChatContext] = {}
        self.locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.voice = VoiceBridge(self, ha)
        self.transcriber = Transcriber(cfg, ha)
        self.application = (
            Application.builder().token(cfg.telegram_token).concurrent_updates(True).build()
        )
        private = filters.ChatType.PRIVATE
        self.application.add_handler(CommandHandler(["start", "help", "ayuda"], self.on_start, filters=private))
        self.application.add_handler(CommandHandler(["reset", "nuevo"], self.on_reset, filters=private))
        self.application.add_handler(CallbackQueryHandler(self.on_callback, pattern=r"^cf:"))
        self.application.add_handler(
            MessageHandler(private & filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, self.on_message)
        )
        self.application.add_handler(MessageHandler(
            private & (filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE) & filters.UpdateType.MESSAGE, self.on_audio
        ))
        self.application.add_error_handler(self.on_error)

    # ------------------------------------------------------------------ helpers
    def _authorized(self, update: Update) -> bool:
        user = update.effective_user
        if user and user.id in self.cfg.allowed_user_ids:
            return True
        if user:
            log.warning("Ignorado mensaje de usuario no autorizado: id=%s (@%s)", user.id, user.username)
        return False

    def ctx_for(self, chat_id: int) -> TelegramChatContext:
        return self._ctx(chat_id)

    def _ctx(self, chat_id: int) -> TelegramChatContext:
        if chat_id not in self.contexts:
            self.contexts[chat_id] = TelegramChatContext(self, chat_id)
        return self.contexts[chat_id]

    async def _typing(self, ctx: TelegramChatContext) -> None:
        while True:
            if not ctx.awaiting_confirmation:
                try:
                    await self.application.bot.send_chat_action(ctx.chat_id, ChatAction.TYPING)
                except TelegramError:
                    pass
            await asyncio.sleep(4)

    # ------------------------------------------------------------------ handlers
    async def on_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._authorized(update):
            await update.effective_message.reply_text(HELP)

    async def on_reset(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._authorized(update):
            await self.backend.reset(update.effective_chat.id)
            await update.effective_message.reply_text("🧹 Conversación reiniciada.")

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update) or update.effective_chat.type != ChatType.PRIVATE:
            return
        await self.run_agent(update.effective_chat.id, update.effective_message.text or "",
                             notify_busy=update.effective_message.reply_text)

    async def on_audio(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update) or update.effective_chat.type != ChatType.PRIVATE:
            return
        msg = update.effective_message
        media = msg.voice or msg.audio or msg.video_note
        if media.duration and media.duration > self.cfg.max_voice_seconds:
            await msg.reply_text(f"El audio dura más de {self.cfg.max_voice_seconds} s; mándame uno más corto.")
            return
        await self.application.bot.send_chat_action(msg.chat_id, ChatAction.TYPING)
        try:
            data = bytes(await (await media.get_file()).download_as_bytearray())
            filename = getattr(media, "file_name", None) or ("video.mp4" if msg.video_note else "voice.ogg")
            if getattr(self.backend, "supports_audio", False):  # modelo multimodal: el audio va directo
                wav = await asyncio.to_thread(to_wav16k, data)
                await self.run_agent(msg.chat_id, "[nota de voz adjunta]", notify_busy=msg.reply_text, audio=wav)
                return
            text = await self.transcribe(data, filename)
        except STTError as exc:
            await msg.reply_text(f"⚠️ {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("Error transcribiendo audio")
            await msg.reply_text(f"⚠️ No pude transcribir el audio: {exc}")
            return
        if not text:
            await msg.reply_text("No he entendido nada en el audio.")
            return
        await msg.reply_text(f"🎙️ «{text}»", disable_notification=True)
        await self.run_agent(msg.chat_id, f"[audio] {text}", notify_busy=msg.reply_text)

    async def transcribe(self, data: bytes, filename: str) -> str:
        return await self.transcriber.transcribe(data, filename)

    async def run_agent(self, chat_id: int, text: str, notify_busy=None, audio: bytes | None = None) -> None:
        lock = self.locks[chat_id]
        if lock.locked() and notify_busy:
            await notify_busy("⏳ Termino lo anterior y voy con esto.")
        async with lock:
            ctx = self._ctx(chat_id)
            typing = asyncio.create_task(self._typing(ctx))
            try:
                tz = (await self.ha.get_config()).get("time_zone", "UTC")
                if audio is not None:
                    answer = await self.backend.ask(ctx, f"{stamp(tz)} {text}", audio=audio)  # type: ignore[call-arg]
                else:
                    answer = await self.backend.ask(ctx, f"{stamp(tz)} {text}")
            except Exception as exc:  # noqa: BLE001
                log.exception("Error procesando mensaje")
                answer = f"⚠️ Error: {exc}"
            finally:
                typing.cancel()
            await ctx.send_text(answer)

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not self._authorized(update):
            await query.answer()
            return
        try:
            _, cid, value = query.data.split(":")
        except ValueError:
            await query.answer()
            return
        entry = self.pending.get(cid)
        if entry is None or entry[0] != query.message.chat.id:
            await query.answer("Esta confirmación ya no es válida.")
            await query.edit_message_reply_markup(reply_markup=None)
            return
        accepted = value == "1"
        fut = entry[1]
        if not fut.done():
            fut.set_result(accepted)
        await query.answer("Confirmado" if accepted else "Cancelado")
        status = "\n\n✅ <b>Confirmado</b>" if accepted else "\n\n❌ <b>Cancelado</b>"
        try:
            await query.edit_message_text(query.message.text_html + status, parse_mode=ParseMode.HTML)
        except TelegramError:
            await query.edit_message_reply_markup(reply_markup=None)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Error en Telegram: %s", context.error, exc_info=context.error)

    # ------------------------------------------------------------------ avisos desde Home Assistant
    async def on_ha_notify(self, event: dict) -> None:
        data = event.get("data") or {}
        message = str(data.get("message") or "").strip()
        title = str(data.get("title") or "").strip()
        targets = data.get("user_ids") or data.get("user_id")
        if targets:
            ids = targets if isinstance(targets, list) else [targets]
            recipients = [int(i) for i in ids if int(i) in self.cfg.allowed_user_ids]
        else:
            recipients = sorted(self.cfg.allowed_user_ids)
        text = "🔔 " + (f"{title}\n{message}" if title else message or "(aviso sin texto)")
        photo = None
        camera = data.get("camera_entity")
        if camera and self.cfg.allow_camera_snapshots:
            try:
                photo = await self.ha.camera_snapshot(str(camera))
            except Exception as exc:  # noqa: BLE001
                text += f"\n(no pude obtener la foto de {camera}: {exc})"
        for uid in recipients:
            try:
                if photo:
                    await self.application.bot.send_photo(uid, photo=photo, caption=text[:1000])
                else:
                    for part in _chunks(text):
                        await self.application.bot.send_message(uid, part)
            except TelegramError as exc:
                log.warning("No pude avisar a %s: %s (¿ha hablado antes con el bot?)", uid, exc)

    # ------------------------------------------------------------------ ciclo de vida
    async def run(self, stop: asyncio.Event) -> None:
        self.ha.on_event(self.cfg.notify_event, self.on_ha_notify)
        await self.voice.setup()
        if getattr(self.backend, "supports_audio", False):
            log.info("Notas de voz: nativas, el audio va directo a %s", self.cfg.model)
        else:
            log.info("Notas de voz: %s", await self.transcriber.resolve())
        # Si la casa arranca sin internet, reintenta en vez de morir.
        delay = 5.0
        while True:
            try:
                await self.application.initialize()
                break
            except InvalidToken as exc:
                raise SystemExit("telegram_token no válido: revísalo en @BotFather.") from exc
            except NetworkError as exc:
                log.warning("Telegram no accesible (%s); reintento en %.0fs", exc, delay)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    delay = min(delay * 2, 300)
        try:
            await self.application.bot.set_my_commands([
                BotCommand("start", "Ayuda y ejemplos"),
                BotCommand("reset", "Empezar una conversación nueva"),
            ])
            await self.application.start()
            # drop_pending_updates: nunca ejecutar órdenes viejas acumuladas mientras el bot estaba parado.
            await self.application.updater.start_polling(drop_pending_updates=True)
            log.info("Bot @%s escuchando (usuarios autorizados: %s)",
                     self.application.bot.username, sorted(self.cfg.allowed_user_ids))
            if not self.cfg.allowed_user_ids:
                log.warning("allowed_user_ids vacío: escribe al bot y copia aquí tu id desde este log.")
            await stop.wait()
            await self.application.updater.stop()
            await self.application.stop()
        finally:
            await self.transcriber.close()
            await self.application.shutdown()
