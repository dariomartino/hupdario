"""Punto di ingresso dell'app Hup locale."""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp
from aiohttp import web

from . import config
from .brain import Brain
from .ha import HAClient
from .llm import make_llm
from .memory import Memory
from .telegram import TelegramBot
from .web import make_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("hup")


async def keep_running(name: str, job) -> None:
    """Tiene in vita un servizio: se si interrompe per un errore riparte, senza fermare gli altri."""
    while True:
        try:
            await job()
        except Exception:  # noqa: BLE001
            log.exception("%s si è interrotto, riparte tra 30 secondi", name)
        await asyncio.sleep(30)


async def main() -> None:
    cfg = config.load()
    async with aiohttp.ClientSession() as session:
        ha = HAClient(session)
        llm = make_llm(session, cfg)
        mem = Memory(os.path.join(cfg.data_dir, "hup.db"))
        brain = Brain(cfg, ha, llm, mem)

        ha.on("state_changed", brain.on_state_changed)
        ha.on("hup_feedback", brain.on_feedback_event)
        ha.on("mobile_app_notification_action", brain.on_notification_action)
        ha.on("hup_command", brain.on_command)
        ha.on("homeassistant_started", brain.on_ha_started)
        await brain.sync_speaker_select()

        services = [("Eventi", ha.run_events), ("Ciclo principale", brain.run)]

        if cfg.telegram_bot_token:
            bot = TelegramBot(session, cfg.telegram_bot_token, cfg.telegram_chat_id,
                              lambda text: brain.chat(text, source="telegram"), mem)
            brain.telegram_text = bot.send_text
            brain.telegram_photo = bot.send_photo
            services.append(("Telegram", bot.run))
        else:
            log.info("Telegram non configurato")

        runner = web.AppRunner(make_app(brain))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8099).start()
        log.info("Hup locale avviato: stanze %s, AI %s", [r.name for r in cfg.rooms], cfg.llm_provider)
        mem.log("avvio", f"Avviato ({cfg.llm_provider})")
        await asyncio.gather(*(keep_running(name, job) for name, job in services))


if __name__ == "__main__":
    asyncio.run(main())
