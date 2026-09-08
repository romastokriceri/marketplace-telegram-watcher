import asyncio
import json
import logging
import random

import ai_filter_prefs
from ai_filter import AiFilter
from config import Config, load_config
from db import Watch, get_active_watches
from dedupe import Dedupe
from ebay_parser import EbayParser
from kleinanzeigen_parser import KleinanzeigenParser
from telegram_poster import post_item
from vinted_parser import VintedParser
import stats


logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, config: Config):
        self.config = config
        self.dedupe = Dedupe(db_path=config.dedupe_db_path)

        # Кеш парсерів по домену/маркетплейсу - НЕ один статичний інстанс,
        # бо watches різних юзерів можуть бути на різних доменах Vinted/eBay.
        self._vinted_parsers: dict[str, VintedParser] = {}
        self._ebay_parsers: dict[str, EbayParser] = {}
        self._kleinanzeigen_parser = KleinanzeigenParser()

        self.ai_filter = AiFilter(
            api_key=config.openrouter_api_key,
            enabled=config.ai_filter_enabled,
        )

        self._tasks: dict[int, asyncio.Task] = {}

    async def init(self) -> None:
        await self.dedupe.init_db()
        stats.init_stats_db(self.config.stats_db_path)
        ai_filter_prefs.init_db(self.config.ai_filter_prefs_db_path)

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
            logger.info("Scheduler refresh cycle started")
            await self.sync_watches()
            await asyncio.sleep(30)

    async def _watch_loop(self, watch: Watch) -> None:
        while True:
            try:
                await self._run_watch(watch)
                interval = self._interval_for(watch.platform)
            except Exception:
                # Раніше AttributeError (напр. відсутнє поле в Config) тут
                # тихо вбивав цикл watch-а назавжди. Тепер логуємо і не даємо
                # таску померти - опитування продовжиться зі стандартним інтервалом.
                logger.exception(
                    "Unhandled error in watch loop for watch %s (platform %s)",
                    watch.id,
                    watch.platform,
                )
                interval = 300

            jitter = (
                random.uniform(0, self.config.poll_jitter_seconds)
                if self.config.poll_jitter_seconds > 0
                else 0
            )
            await asyncio.sleep(interval + jitter)

    def _get_parser_and_params(self, watch: Watch, raw_params: dict):
        """Повертає (parser, params_для_fetch). Вилучає domain/marketplace
        з params - це параметри конструктора парсера, а не fetch()."""
        params = dict(raw_params)

        if watch.platform == "vinted":
            domain = params.pop("domain", "de")
            parser = self._vinted_parsers.get(domain)
            if parser is None:
                parser = VintedParser(domain=domain)
                self._vinted_parsers[domain] = parser
            return parser, params

        if watch.platform == "ebay":
            marketplace = params.pop("marketplace", "de")
            parser = self._ebay_parsers.get(marketplace)
            if parser is None:
                parser = EbayParser(
                    client_id=self.config.ebay_client_id,
                    client_secret=self.config.ebay_client_secret,
                    marketplace=marketplace,
                )
                self._ebay_parsers[marketplace] = parser
            return parser, params

        if watch.platform == "kleinanzeigen":
            return self._kleinanzeigen_parser, params

        return None, params

    async def _run_watch(self, watch: Watch) -> None:
        raw_params = json.loads(watch.params_json or "{}")
        parser, params = self._get_parser_and_params(watch, raw_params)

        if parser is None:
            logger.warning(
                "No parser configured for watch %s platform %s",
                watch.id,
                watch.platform,
            )
            return

        if watch.owner_chat_id is None:
            logger.warning("Watch %s has no owner_chat_id, skipping post", watch.id)

        try:
            # базова назва платформи для статистики, БЕЗ домену
            await stats.record_request_async(watch.platform, self.config.stats_db_path)

            logger.info(
                "Watch %s (%s): fetching with params=%s owner_chat_id=%s",
                watch.id, watch.platform, params, watch.owner_chat_id,
            )

            items = await parser.fetch(**params)
            logger.info(
                "Watch %s (%s): fetched %d item(s)",
                watch.id, watch.platform, len(items),
            )

            keywords = params.get("keywords") or []
            # Глобально ai_filter.enabled контролюється лише наявністю
            # OPENROUTER_API_KEY/AI_FILTER у .env; is_enabled() накладає
            # ще й персональний перемикач власника watch-а (/ai_filter off),
            # який за замовчуванням УВІМКНЕНО, доки юзер сам не вимкнув.
            filter_active = self.ai_filter.enabled and (
                watch.owner_chat_id is None
                or ai_filter_prefs.is_enabled(
                    watch.owner_chat_id, self.config.ai_filter_prefs_db_path
                )
            )

            new_count = 0
            posted_count = 0
            filtered_count = 0
            for item in items:
                if await self.dedupe.is_new(item):
                    new_count += 1
                    if watch.owner_chat_id is None:
                        logger.warning(
                            "Watch %s: new item %s found but owner_chat_id is None, cannot post",
                            watch.id, item.item_id,
                        )
                        continue

                    if filter_active:
                        relevant = await self.ai_filter.is_relevant(
                            keywords, item.title, item.image_url or None
                        )
                        if not relevant:
                            filtered_count += 1
                            logger.info(
                                "Watch %s: item %s filtered out by AI filter (title=%r)",
                                watch.id, item.item_id, item.title,
                            )
                            # Позначаємо як опубліковане, щоб не ганяти той
                            # самий нерелевантний лот крізь AI-фільтр щоразу
                            # заново на наступних циклах опитування.
                            await self.dedupe.mark_posted(item)
                            continue

                    posted = await post_item(
                        item,
                        self.config.telegram_bot_token,
                        str(watch.owner_chat_id),
                    )
                    if posted:
                        posted_count += 1
                        await self.dedupe.mark_posted(item)
                    else:
                        logger.warning(
                            "Watch %s: post_item returned False for item %s",
                            watch.id, item.item_id,
                        )

            logger.info(
                "Watch %s (%s): %d new, %d filtered, %d posted",
                watch.id, watch.platform, new_count, filtered_count, posted_count,
            )
        except Exception:
            logger.exception("Error while running watch %s", watch.id)

    def _interval_for(self, platform: str) -> int:
        if platform == "ebay":
            return self.config.ebay_poll_seconds
        if platform == "vinted":
            return self.config.vinted_poll_seconds
        if platform == "kleinanzeigen":
            return self.config.kleinanzeigen_poll_seconds
        return min(self.config.ebay_poll_seconds, self.config.vinted_poll_seconds)

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

        for vinted_parser in self._vinted_parsers.values():
            aclose = getattr(vinted_parser, "aclose", None)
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
