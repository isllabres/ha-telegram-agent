from __future__ import annotations

import asyncio
import logging
import signal

from .backends import make_backend
from .config import Config
from .ha_client import HAClient
from .telegram_bot import TelegramAgentBot
from .tools import ToolRegistry

log = logging.getLogger("ha_agent")


async def main() -> None:
    cfg = Config.load()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "telegram.ext.Updater", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    log.info("Conectando con Home Assistant (%s, modo %s)…", cfg.ha_rest_url, cfg.ha_auth_mode)
    ha = HAClient(cfg.ha_rest_url, cfg.ha_ws_url, cfg.ha_token)
    await ha.start()
    ha_conf = await ha.wait_until_ready()
    log.info("Home Assistant %s en «%s» listo. Backend LLM: %s (%s)",
             ha_conf.get("version"), ha_conf.get("location_name"), cfg.llm_backend, cfg.model)

    registry = ToolRegistry(ha, cfg)
    backend = make_backend(cfg, ha, registry)
    if hasattr(backend, "self_check"):
        await backend.self_check()
    bot = TelegramAgentBot(cfg, ha, backend)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        await bot.run(stop)
    finally:
        await backend.close()
        await ha.close()
        log.info("Detenido.")


if __name__ == "__main__":
    asyncio.run(main())
