import asyncio
import json
import logging
import random

from base import Parser
from config import Config, load_config
from db import Watch, get_active_watches
from dedupe import Dedupe
from ebay_parser import EbayParser
from telegram_poster import post_item
from vinted_parser import VintedParser


logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, config: Config):
        self.config = config
        self.dedupe = Dedupe(db_path=config.db_path)
        self.parsers: dict[str, Parser] = {
            "ebay": EbayParser(
                app_id=config.ebay_client_id,
                app_secret=config.ebay_client_secret,
            ),
            "vinted": VintedParser(),
        }
        self._tasks: dict[int, asyncio.Task] = {}

    async def init(self) -> None:
        await self.dedupe.init_db()

    async def sync_watches(self) -> None:
        watches = await get_active_watches(self.config.db_path)
        active_ids = {watch.id for watch in watches}

        for watch_id, task in list(self._tasks.items()):
            if watch_id not in active_ids:
                task.cancel()
                del self._tasks[watch_id]

        for watch in watches:
            if watch.id not in self._tasks or self._tasks[watch.id].done():
                self._tasks[watch.id] = asyncio.create_task(self._watch_loop(watch))

    async def run(self) -> None:
        await self.init()
        while True:
            await self.sync_watches()
            await asyncio.sleep(30)

    async def _watch_loop(self, watch: Watch) -> None:
        while True:
            await self._run_watch(watch)
            interval = self._interval_for(watch.platform)
            jitter = (
                random.uniform(0, self.config.poll_jitter_seconds)
                if self.config.poll_jitter_seconds > 0
                else 0
            )
            await asyncio.sleep(interval + jitter)

    async def _run_watch(self, watch: Watch) -> None:
        parser = self.parsers.get(watch.platform)
        if parser is None:
            logger.warning(
                "No parser configured for watch %s platform %s",
                watch.id,
                watch.platform,
            )
            return

        try:
            params = json.loads(watch.params_json or "{}")
            items = await parser.fetch(**params)
            for item in items:
                if await self.dedupe.is_new(item):
                    posted = await post_item(
                        item,
                        self.config.telegram_bot_token,
                        self.config.telegram_chat_id,
                    )
                    if posted:
                        await self.dedupe.mark_posted(item)
        except Exception:
            logger.exception("Error while running watch %s", watch.id)

    def _interval_for(self, platform: str) -> int:
        if platform == "ebay":
            return self.config.ebay_poll_seconds
        if platform == "vinted":
            return self.config.vinted_poll_seconds
        return min(self.config.ebay_poll_seconds, self.config.vinted_poll_seconds)

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

        vinted = self.parsers.get("vinted")
        aclose = getattr(vinted, "aclose", None)
        if aclose is not None:
            await aclose()


async def run_scheduler(config: Config) -> None:
    scheduler = Scheduler(config)
    await scheduler.run()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_scheduler(load_config()))


if __name__ == "__main__":
    main()
