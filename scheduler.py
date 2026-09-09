import asyncio
import json
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import access
import ai_filter_prefs
import group_topics
import stats
from ai_filter import AiFilter
from base import Item, Parser
from config import Config, load_config
from db import Watch, get_active_watches
from dedupe import Dedupe
from ebay_parser import EbayParser
from kleinanzeigen_parser import KleinanzeigenParser
from telegram_poster import post_item
from vinted_parser import VintedParser


logger = logging.getLogger(__name__)

NIGHT_PAUSE_PLATFORMS = frozenset({"ebay"})
AI_REJECTED_TAG = "AI_FILTER_REJECTED"


@dataclass
class WatchGroup:
    platform: str
    params: dict
    watches: list[Watch]


class Scheduler:
    def __init__(self, config: Config):
        self.config = config
        self.dedupe = Dedupe(db_path=config.dedupe_db_path)
        self.ai_filter = AiFilter(
            api_key=config.openrouter_api_key,
            models=config.openrouter_models or None,
            enabled=config.ai_filter_enabled,
        )
        # 09.09.2026: раніше ai_filter_prefs.py (перемикач /ai_filter off на
        # юзера) існував, мав робочу схему й функції, але ніде не викликався
        # — перемикач не мав жодного ефекту незалежно від того, що юзер
        # собі вставляв. config.ai_filter_prefs_db_path вже є в Config
        # (AI_FILTER_PREFS_DB_PATH з .env) — просто ніхто його не читав.
        self.ai_filter_prefs_db_path = config.ai_filter_prefs_db_path
        if config.ai_filter_enabled and not self.ai_filter.enabled:
            logger.warning(
                "AI_FILTER_ENABLED=1 in config, but AiFilter.enabled is False "
                "(OPENROUTER_API_KEY is empty/missing) — EVERY item will be "
                "treated as relevant, nothing will ever be routed to "
                "'ai_rejected', and the AI filter will silently do nothing. "
                "Set OPENROUTER_API_KEY in .env to actually enable filtering."
            )
        elif config.ai_filter_enabled:
            logger.info(
                "AI filter enabled, models=%s", self.ai_filter.models
            )
        self.parsers: dict[str, Parser] = {
            "ebay": EbayParser(
                app_id=config.ebay_client_id,
                app_secret=config.ebay_client_secret,
            ),
            "vinted": VintedParser(),
            "kleinanzeigen": KleinanzeigenParser(),
        }
        self._tasks: dict[int, asyncio.Task] = {}
        self._watch_platform: dict[int, str] = {}
        self.tz = self._resolve_timezone(config.timezone)

    def _resolve_timezone(self, tz_name: str):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                logger.warning(
                    "Could not load timezone %r; falling back to fixed UTC+1",
                    tz_name,
                )
        return timezone(timedelta(hours=1))

    async def init(self) -> None:
        await self.dedupe.init_db()
        stats.init_stats_db(self.config.stats_db_path)
        group_topics.init_db(self.config.group_topics_db_path)
        # 09.09.2026: init_db тут раніше не викликався взагалі — таблиця
        # ai_filter_prefs могла просто не існувати на диску.
        ai_filter_prefs.init_db(self.ai_filter_prefs_db_path)

    async def sync_watches(self) -> None:
        watches = await get_active_watches(self.config.db_path)
        active_ids = {watch.id for watch in watches}

        for watch_id, task in list(self._tasks.items()):
            if watch_id not in active_ids:
                task.cancel()
                del self._tasks[watch_id]
                self._watch_platform.pop(watch_id, None)

        for watch in watches:
            self._watch_platform[watch.id] = watch.platform
            if watch.id not in self._tasks or self._tasks[watch.id].done():
                self._tasks[watch.id] = asyncio.create_task(self._watch_loop(watch))

    async def run(self) -> None:
        await self.init()
        while True:
            await self.sync_watches()
            await asyncio.sleep(30)

    async def _watch_loop(self, watch: Watch) -> None:
        while True:
            now = datetime.now(self.tz)
            if watch.platform in NIGHT_PAUSE_PLATFORMS and self._is_night(now):
                sleep_s = self._seconds_until_day_start(now)
                logger.info(
                    "Night pause (%02d:00-%02d:00) for %s watch %s: sleeping %.0f min",
                    self.config.night_start_hour,
                    self.config.day_start_hour,
                    watch.platform,
                    watch.id,
                    sleep_s / 60,
                )
                await asyncio.sleep(sleep_s)
                continue

            await self._run_watch(watch)
            interval = self._current_interval(watch.platform)
            jitter = (
                random.uniform(0, self.config.poll_jitter_seconds)
                if self.config.poll_jitter_seconds > 0
                else 0
            )
            await asyncio.sleep(interval + jitter)

    def _is_night(self, now: datetime) -> bool:
        night_start = self.config.night_start_hour
        day_start = self.config.day_start_hour
        if night_start == day_start:
            return False
        hour = now.hour
        if night_start > day_start:
            return hour >= night_start or hour < day_start
        return day_start <= hour < night_start

    def _seconds_until_day_start(self, now: datetime) -> float:
        target = now.replace(
            hour=self.config.day_start_hour,
            minute=0,
            second=0,
            microsecond=0,
        )
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()

    def _day_duration_hours(self) -> float:
        day_start = self.config.day_start_hour
        night_start = self.config.night_start_hour
        if night_start == day_start:
            return 24.0
        if night_start > day_start:
            return night_start - day_start
        return 24 - (day_start - night_start)

    def _current_interval(self, platform: str) -> float:
        if platform == "ebay":
            active_ebay = max(
                sum(1 for p in self._watch_platform.values() if p == "ebay"), 1
            )
            day_seconds = self._day_duration_hours() * 3600
            interval = active_ebay * day_seconds / self.config.ebay_daily_budget
            return max(interval, 15.0)

        if platform == "vinted":
            return max(self.config.vinted_poll_seconds, 1.0)

        if platform == "kleinanzeigen":
            return max(self.config.kleinanzeigen_poll_seconds, 1.0)

        return 60.0

    async def _run_watch(self, watch: Watch) -> None:
        await self._run_group(
            WatchGroup(
                platform=watch.platform,
                params=json.loads(watch.params_json or "{}"),
                watches=[watch],
            )
        )

    def _group_watches(self, watches: list[Watch]) -> dict[str, WatchGroup]:
        groups: dict[str, WatchGroup] = {}
        for watch in watches:
            params = json.loads(watch.params_json or "{}")
            key = json.dumps(
                {"platform": watch.platform, "params": params},
                sort_keys=True,
                separators=(",", ":"),
            )
            group = groups.get(key)
            if group is None:
                groups[key] = WatchGroup(
                    platform=watch.platform,
                    params=params,
                    watches=[watch],
                )
            else:
                group.watches.append(watch)
        return groups

    async def _run_group(self, group: WatchGroup) -> None:
        parser = self.parsers.get(group.platform)
        if parser is None:
            logger.warning("No parser configured for platform %s", group.platform)
            return

        # fetch_detail (наразі є тільки в KleinanzeigenParser) заходить на
        # сторінку конкретного оголошення й доповнює item описом/фото/
        # категорією. За задумом мав викликатись лише для НОВИХ товарів —
        # раніше цей виклик був відсутній у пайплайні взагалі, тож уся ця
        # логіка ніколи не виконувалась. getattr — щоб не ламати парсери
        # (Vinted/eBay), які цього методу не мають.
        fetch_detail = getattr(parser, "fetch_detail", None)

        try:
            await stats.record_request_async(group.platform, self.config.stats_db_path)
            items = await parser.fetch(**group.params)
            for item in items:
                if await self.dedupe.is_new(item):
                    if fetch_detail is not None:
                        try:
                            item = await fetch_detail(item)
                        except Exception:
                            logger.exception(
                                "fetch_detail failed for %s:%s; posting without "
                                "detail enrichment",
                                item.platform,
                                item.item_id,
                            )
                    posted = await self._post_to_group_owners(item, group)
                    if posted:
                        await self.dedupe.mark_posted(item)
        except Exception:
            logger.exception(
                "Error while running watch group %s",
                [watch.id for watch in group.watches],
            )

    async def _post_to_group_owners(self, item: Item, group: WatchGroup) -> bool:
        # 09.09.2026: групи наразі завжди мають рівно 1 watch (_run_watch
        # завжди огортає одиночний watch у WatchGroup; _group_watches, що
        # міг би об'єднати кількох власників в одну групу, ніде не
        # викликається в поточному пайплайні). Тому безпечно рахувати
        # relevant/ai_filter-prefs один раз на групу за власником першого
        # (єдиного) watch. Якщо колись _group_watches почне реально
        # використовуватись для кількох власників в одній групі — це
        # припущення стане неправильним і relevant/prefs треба буде рахувати
        # окремо на кожного watch у циклі нижче.
        owner_chat_id = group.watches[0].owner_chat_id if group.watches else None
        relevant = await self._is_relevant(item, group.params, owner_chat_id)
        posted_any = False

        for watch in group.watches:
            if not self._owner_can_receive(watch):
                continue
            tag = AI_REJECTED_TAG if not relevant else watch.tag or None
            destination = self._post_destination(watch, group.platform, relevant)
            posted = await post_item(
                item,
                self.config.telegram_bot_token,
                str(destination[0]),
                tag=tag,
                message_thread_id=destination[1],
            )
            posted_any = posted_any or posted

        return posted_any

    def _post_destination(
        self, watch: Watch, platform: str, relevant: bool
    ) -> tuple[int, int | None]:
        topic_key = platform if relevant else "ai_rejected"
        destination = group_topics.get_destination(
            watch.owner_chat_id,
            topic_key,
            self.config.group_topics_db_path,
        )
        if destination is not None:
            return destination

        if not relevant:
            fallback_destination = group_topics.get_destination(
                watch.owner_chat_id,
                platform,
                self.config.group_topics_db_path,
            )
            if fallback_destination is not None:
                logger.warning(
                    "No 'ai_rejected' topic configured for owner_chat_id=%s: "
                    "AI-rejected item for watch %s is falling back into the "
                    "regular '%s' topic instead of being separated out",
                    watch.owner_chat_id,
                    watch.id,
                    platform,
                )
                return fallback_destination

        return watch.owner_chat_id, None

    def _owner_can_receive(self, watch: Watch) -> bool:
        if not watch.owner_chat_id:
            logger.warning("Watch %s has no owner_chat_id, skipping post", watch.id)
            return False

        user = access.get_user(watch.owner_chat_id, self.config.access_db_path)
        if user is not None and not user.active:
            logger.info(
                "Watch %s owner %s is inactive, skipping post",
                watch.id,
                watch.owner_chat_id,
            )
            return False
        return True

    async def _is_relevant(
        self, item: Item, params: dict, owner_chat_id: int | None
    ) -> bool:
        if not self.ai_filter.enabled:
            return True

        # 09.09.2026: раніше цей перемикач ніде не перевірявся — юзер міг
        # вимкнути собі AI-фільтр через /ai_filter off, і це не мало жодного
        # ефекту, бо ai_filter_prefs.py не викликався звідси взагалі.
        if owner_chat_id is not None and not ai_filter_prefs.is_enabled(
            owner_chat_id, self.ai_filter_prefs_db_path
        ):
            return True

        keywords = params.get("keywords", [])
        try:
            # 09.09.2026: image_url раніше не передавався взагалі — усі
            # "vision"-моделі фактично класифікували лише за назвою
            # оголошення, фото ніколи не йшло в запит.
            return await self.ai_filter.is_relevant(
                keywords, item.title, image_url=getattr(item, "image_url", None)
            )
        except Exception:
            logger.exception("AI filter crashed unexpectedly; treating as relevant")
            return True

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

        for parser in self.parsers.values():
            aclose = getattr(parser, "aclose", None)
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
