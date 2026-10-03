"""
Єдина точка входу vinted_ebay_autopost.
Запускає: ініціалізацію БД (watches + dedupe), Telegram-бот (polling) і Scheduler — паралельно, один event loop.

Запуск:
    python run.py
"""
import asyncio
import logging
import os
import sys

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("run.log", encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from debug_dump import install_debug_logging

install_debug_logging()
logger = logging.getLogger("run")

from db import init_db
from dedupe import Dedupe
from nightly_extractors import start_nightly_extractor_scheduler
from scheduler import Scheduler
from telegram_bot import run_bot
from config import load_config


async def main() -> None:
    config = load_config()

    if os.getenv("VINTED_PERSISTENT_BROWSER", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        try:
            from vinted_browser_manager import check_runtime

            await check_runtime()
            logger.info("Playwright Chromium: ready (server/headless checkout)")
        except Exception as exc:
            # Keep catalog/Telegram running, but make checkout's host problem
            # explicit at startup instead of discovering it after a purchase.
            logger.error("Playwright Chromium is not ready: %s", exc)

    logger.info("Ініціалізація watches DB: %s", config.db_path)
    init_db(config.db_path)

    dedupe = Dedupe(db_path=config.dedupe_db_path)
    await dedupe.init_db()
    logger.info("Dedupe DB готова: %s", config.dedupe_db_path)

    scheduler = Scheduler(config)
    extractor_scheduler = start_nightly_extractor_scheduler(config)

    logger.info("Запуск бота + scheduler паралельно...")
    try:
        await asyncio.gather(
            run_bot(),
            scheduler.run(),
        )
    except asyncio.CancelledError:
        logger.info("Зупинка...")
        raise
    finally:
        extractor_scheduler.shutdown(wait=False)
        try:
            from vinted_browser_manager import close_all as close_vinted_browsers

            await close_vinted_browsers()
        except Exception:
            logger.exception("Could not close persistent Vinted browsers")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Зупинено користувачем (Ctrl+C)")
