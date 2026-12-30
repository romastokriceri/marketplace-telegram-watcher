import asyncio
import json
import logging
import os
import random
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import access
import ai_filter_prefs
import group_topics
import stats
import night_mode
from ai_filter import AiFilter
from base import Item, Parser
from config import Config, load_config
from db import Watch, get_active_watches
from dedupe import Dedupe
from ebay_parser import EbayParser
from kleinanzeigen_parser import KleinanzeigenParser
from seller_filters import parse_seller_rating, seller_filter_reason
from telegram_poster import post_item
from text_prefilter import text_verdict
from vinted_parser import VintedParser

# 09.09.2026: photo_prefilter.py потребує важких залежностей
# (torch/open_clip/pillow), яких може не бути встановлено (це опційна
# фіча, вмикається через PHOTO_PREFILTER_ENABLED). За тим самим
# fail-safe принципом, що й решта інтеграцій тут — відсутність
# залежностей не має валити увесь бот, лише вимикати саме цю фічу з
# явним попередженням у лог (див. Scheduler.__init__).
try:
    from photo_prefilter import ClipVerdict, PhotoPrefilter, passes_basic_checks
    _PHOTO_PREFILTER_IMPORT_ERROR: Exception | None = None
except Exception as exc:  # ImportError, OSError (torch c10.dll), etc.
    ClipVerdict = None  # type: ignore[assignment,misc]
    PhotoPrefilter = None  # type: ignore[assignment,misc]
    passes_basic_checks = None  # type: ignore[assignment]
    _PHOTO_PREFILTER_IMPORT_ERROR = exc


logger = logging.getLogger(__name__)

# README / .env: нічна пауза стосується всіх трьох платформ одночасно
# (економія eBay-квоти + менше IP/fingerprint-ризику для скрейпу вночі).
NIGHT_PAUSE_PLATFORMS = frozenset({"ebay", "vinted", "kleinanzeigen"})
AI_REJECTED_TAG = "AI_FILTER_REJECTED"
PHOTO_PREFILTER_DOWNLOAD_TIMEOUT_SECONDS = 10.0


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
            api_key=config.omnirouter_api_key,
            models=config.omnirouter_models or None,
            enabled=config.ai_filter_enabled,
            base_url=config.omnirouter_base_url,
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
                "(OMNIROUTER_API_KEY is empty/missing) — EVERY item will be "
                "treated as relevant, nothing will ever be routed to "
                "'ai_rejected', and the AI filter will silently do nothing. "
                "Set OMNIROUTER_API_KEY in .env to actually enable filtering."
            )
        elif config.ai_filter_enabled:
            logger.info(
                "AI filter enabled via OmniRouter, base_url=%s models=%s",
                self.ai_filter.base_url,
                self.ai_filter.models,
            )

        # 09.09.2026: локальний CLIP-пре-фільтр фото (див. photo_prefilter.py)
        # — відсіює завідомо нерелевантні фото (колекційні картки, скріншоти,
        # людей, лого, порожні фото) ще ДО виклику лімітованого/платного
        # vision-LLM у ai_filter.py, без жодного мережевого запиту. Сенс має
        # лише разом з увімкненим AI-фільтром (інакше нема що економити).
        # CLIP: модуль може імпортуватись, але torch.dll падає (WinError 126).
        # Перевіряємо deps одразу, щоб не валитись на першому watch.
        if config.photo_prefilter_enabled and PhotoPrefilter is not None:
            try:
                from photo_prefilter import clip_deps_available

                if not clip_deps_available():
                    raise ImportError(
                        _PHOTO_PREFILTER_IMPORT_ERROR
                        or "torch/open_clip failed to load (often missing VC++ Redistributable)"
                    )
            except Exception as exc:
                self.photo_prefilter_enabled = False
                logger.warning(
                    "PHOTO_PREFILTER_ENABLED=1, but CLIP deps failed (%s) — "
                    "DISABLED. On Windows install VC++ Redistributable: "
                    "https://aka.ms/vs/17/release/vc_redist.x64.exe "
                    "then: pip install torch open_clip_torch pillow. "
                    "Or set PHOTO_PREFILTER_ENABLED=0",
                    exc,
                )
            else:
                self.photo_prefilter_enabled = True
                logger.info(
                    "Photo pre-filter enabled (local CLIP zero-shot, no API calls)"
                )
        else:
            self.photo_prefilter_enabled = False
            if config.photo_prefilter_enabled and PhotoPrefilter is None:
                logger.warning(
                    "PHOTO_PREFILTER_ENABLED=1, but photo_prefilter.py dependencies "
                    "are not importable (%s) — photo pre-filtering is DISABLED. "
                    "Windows: install VC++ Redistributable "
                    "(https://aka.ms/vs/17/release/vc_redist.x64.exe) + "
                    "pip install open_clip_torch torch pillow. "
                    "Or set PHOTO_PREFILTER_ENABLED=0",
                    _PHOTO_PREFILTER_IMPORT_ERROR,
                )
        # Кеш PhotoPrefilter per унікальний набір keywords — побудова
        # text-embedding для нового набору keywords дешева, але сама CLIP-
        # модель (~350MB ваг) кешується всередині photo_prefilter._load_clip
        # окремо і спільно для всіх записів цього словника.
        self._photo_prefilters: dict[tuple[str, ...], "PhotoPrefilter"] = {}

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
        # watch_id → вже зробили startup seed (не постимо backlog після простою)
        self._startup_seeded_watches: set[int] = set()
        # перший фетч після night pause — seed без постів (як startup)
        self._morning_seed_watches: set[int] = set()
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
            if (
                night_mode.is_enabled()
                and watch.platform in NIGHT_PAUSE_PLATFORMS
                and not (watch.platform == "ebay" and self.config.ebay_run_at_night)
                and self._is_night(now)
            ):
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
                # Ранок: не викидати нічний backlog catalog у TG
                self._morning_seed_watches.add(watch.id)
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
            # Running eBay overnight must spend the same daily Browse budget
            # over 24h, not consume a daytime-sized budget twice as fast.
            active_hours = 24.0 if self.config.ebay_run_at_night else self._day_duration_hours()
            day_seconds = active_hours * 3600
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

    def _should_skip_vinted_seller(self, item: Item) -> bool:
        """Зворотна сумісність: делегує в seller_filters для vinted."""
        from seller_filters import should_skip_seller

        return should_skip_seller(item.platform, getattr(item, "seller_meta", None))

    def _should_skip_seller(self, item: Item) -> bool:
        from seller_filters import should_skip_seller

        return should_skip_seller(item.platform, getattr(item, "seller_meta", None))

    def _sort_items_for_delivery(self, platform: str, items: list) -> list:
        """Keep Vinted's freshest/catalog order, with known ratings first.

        HTML fallback items often do not have seller metadata until detail
        enrichment. Those items stay in their original order and are placed
        after items with a known rating; they are never discarded just because
        the rating is unavailable.
        """
        if platform != "vinted":
            return items
        if os.getenv("VINTED_SORT_BY_RATING", "1").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return items
        if not any(parse_seller_rating(getattr(item, "seller_meta", None)) is not None for item in items):
            return items
        return sorted(
            items,
            key=lambda item: (
                parse_seller_rating(getattr(item, "seller_meta", None)) is not None,
                parse_seller_rating(getattr(item, "seller_meta", None)) or -1.0,
            ),
            reverse=True,
        )

    async def _seed_dedupe_items(self, items: list) -> None:
        many = getattr(self.dedupe, "mark_posted_many", None)
        if many is not None:
            await many(items)
            return
        for item in items:
            await self.dedupe.mark_posted(item)

    async def _run_group(self, group: WatchGroup) -> None:
        parser = self.parsers.get(group.platform)
        if parser is None:
            logger.warning("No parser configured for platform %s", group.platform)
            return

        # fetch_detail: KA (опис/pets/Aktiv seit) і Vinted HTML-enrich
        # (published_at / seller). Для Vinted MUST бути ДО max-age — інакше
        # html_itembox без ts fail-open і власниця бачить «Виставлено: 2 год».
        fetch_detail = getattr(parser, "fetch_detail", None)

        try:
            await stats.record_request_async(group.platform, self.config.stats_db_path)
            items = await parser.fetch(**group.params)
            logger.info(
                "Fetched %s item(s) for %s group watches=%s params=%s",
                len(items),
                group.platform,
                [w.id for w in group.watches],
                {k: group.params.get(k) for k in ("keywords", "domain", "catalog_ids", "price_min", "price_max")},
            )

            # Після рестарту/простою: перший фетч лише сідить dedupe —
            # інакше HTML/API викине десятки «нових» лотів годиної давності.
            if self.config.startup_seed_dedupe:
                seed_ids = [
                    w.id
                    for w in group.watches
                    if w.id not in self._startup_seeded_watches
                ]
                if seed_ids:
                    await self._seed_dedupe_items(items)
                    for wid in seed_ids:
                        self._startup_seeded_watches.add(wid)
                    logger.info(
                        "Startup seed dedupe: marked %d %s item(s) without posting "
                        "(watches=%s). Далі — лише свіжі появи.",
                        len(items),
                        group.platform,
                        seed_ids,
                    )
                    return

            # Перший фетч після night pause — те саме, що startup seed.
            morning_ids = [
                w.id for w in group.watches if w.id in self._morning_seed_watches
            ]
            if morning_ids:
                await self._seed_dedupe_items(items)
                for wid in morning_ids:
                    self._morning_seed_watches.discard(wid)
                logger.info(
                    "Morning seed after night pause: marked %d %s item(s) without "
                    "posting (watches=%s).",
                    len(items),
                    group.platform,
                    morning_ids,
                )
                return

            # Після довгого 403/Datadome cooldown — сіємо backlog, але свіжі
            # лоти (≤ VINTED_RESEED_FRESH_SECONDS) все одно постимо.
            domain = str(group.params.get("domain") or "de")
            consume_reseed = getattr(parser, "consume_reseed_pending", None)
            if consume_reseed is not None and consume_reseed(domain):
                try:
                    fresh_s = float(
                        os.getenv("VINTED_RESEED_FRESH_SECONDS", "120").strip() or "120"
                    )
                except ValueError:
                    fresh_s = 120.0
                now_seed = time.time()
                keep: list = []
                seed_old: list = []
                for item in items:
                    pub = getattr(item, "published_at_ts", None)
                    if (
                        pub is not None
                        and fresh_s > 0
                        and (now_seed - float(pub)) <= fresh_s
                    ):
                        keep.append(item)
                        continue
                    seed_old.append(item)
                if seed_old:
                    await self._seed_dedupe_items(seed_old)
                logger.info(
                    "Post-cooldown reseed: seeded %d, keep fresh %d %s "
                    "(domain=%s fresh≤%.0fs watches=%s)",
                    len(seed_old),
                    len(keep),
                    group.platform,
                    domain,
                    fresh_s,
                    [w.id for w in group.watches],
                )
                items = keep
                if not items:
                    return

            max_age_s = max(0, int(self.config.item_max_age_minutes)) * 60
            now_ts = time.time()
            # Vinted: якщо є published_at — ріжемо по віку. Без ts після enrich
            # за замовчуванням fail-closed (VINTED_MAX_AGE_REQUIRE_TS=1), інакше
            # після cooldown у чат летять лоти без «Виставлено: N хв» уже застарілі.
            require_ts = False
            if group.platform == "vinted" and max_age_s > 0:
                require_ts = os.getenv(
                    "VINTED_MAX_AGE_REQUIRE_TS", "1"
                ).strip().lower() in {"1", "true", "yes", "on"}

            for item in self._sort_items_for_delivery(group.platform, items):
                atomic_claim = False
                try:
                    # Claim before enrichment/AI/Telegram. Separate is_new +
                    # mark_posted calls let parallel watch loops post the same
                    # listing twice before either one writes the dedupe row.
                    try_claim = getattr(self.dedupe, "try_claim", None)
                    if callable(try_claim):
                        atomic_claim = True
                        if not await try_claim(item):
                            logger.debug(
                                "Skip duplicate %s:%s (atomic claim lost)",
                                item.platform,
                                item.item_id,
                            )
                            continue
                    elif not await self.dedupe.is_new(item):
                        continue

                    # 1) Pre-enrich fast skip (0 HTTP requests):
                    #    - вже застарілий за віком з каталогу
                    #    - продавець уже провалює фільтр або знайдений у SellerCache
                    if item.published_at_ts is not None and self._should_skip_stale(
                        item, now_ts=now_ts, require_ts=False
                    ):
                        await self.dedupe.mark_posted(item)
                        await stats.record_item_filtered_async(
                            item.platform, "age", self.config.stats_db_path
                        )
                        continue

                    if item.platform == "vinted":
                        apply_cache = getattr(parser, "apply_cached_seller_meta", None)
                        if callable(apply_cache):
                            apply_cache(item)
                        if self._should_skip_seller(item):
                            logger.info(
                                "Skip %s %s before enrich: seller filter %s",
                                item.platform,
                                item.item_id,
                                getattr(item, "seller_meta", None),
                            )
                            await stats.record_item_found_async(
                                item.platform, self.config.stats_db_path
                            )
                            await stats.record_item_filtered_async(
                                item.platform, "seller", self.config.stats_db_path
                            )
                            await self.dedupe.mark_posted(item)
                            continue

                    # 2) enrich (Vinted published_at / seller / KA detail)
                    if fetch_detail is not None:
                        try:
                            item = await fetch_detail(item)
                        except Exception:
                            logger.exception(
                                "fetch_detail failed for %s:%s; continuing",
                                item.platform,
                                item.item_id,
                            )

                    # HTML-only (VINTED_API_CATALOG=0): details API теж 404 →
                    # без ts fail-closed вбиває всі «нові» лоти. Новий у dedupe
                    # + newest catalog → вважаємо свіжим (first-seen).
                    if (
                        group.platform == "vinted"
                        and getattr(item, "published_at_ts", None) is None
                        and os.getenv("VINTED_API_CATALOG", "1").strip().lower()
                        in {"0", "false", "no", "off"}
                        and os.getenv("VINTED_HTML_ASSUME_FRESH", "1")
                        .strip()
                        .lower()
                        in {"1", "true", "yes", "on"}
                    ):
                        item.published_at_ts = time.time()
                        logger.info(
                            "Vinted %s: no published_at after enrich — "
                            "assume fresh (HTML-only mode)",
                            item.item_id,
                        )

                    # 2) max-age AFTER enrich
                    if self._should_skip_stale(item, now_ts=now_ts, require_ts=require_ts):
                        await self.dedupe.mark_posted(item)
                        await stats.record_item_filtered_async(
                            item.platform, "age", self.config.stats_db_path
                        )
                        continue

                    await stats.record_item_found_async(
                        item.platform, self.config.stats_db_path
                    )
                    if self._should_skip_seller(item):
                        reason = seller_filter_reason(
                            item.platform, getattr(item, "seller_meta", None)
                        )
                        logger.info(
                            "Skip %s %s: seller filter (%s) %s",
                            item.platform,
                            item.item_id,
                            reason,
                            getattr(item, "seller_meta", None),
                        )
                        await stats.record_item_filtered_async(
                            item.platform, "seller", self.config.stats_db_path
                        )
                        await self.dedupe.mark_posted(item)
                        continue
                    posted, relevant = await self._post_to_group_owners(item, group)
                    if posted or not relevant:
                        # Відфільтровані теж mark_posted — інакше кожен цикл
                        # знову рахує filtered і спамить ai_rejected.
                        await self.dedupe.mark_posted(item)
                        if posted and relevant:
                            detail = ""
                            if (
                                item.platform == "ebay"
                                and getattr(item, "listing_type", "") == "AUCTION"
                            ):
                                detail = "AUCTION"
                            await stats.record_item_posted_async(
                                item.platform,
                                self.config.stats_db_path,
                                detail=detail,
                            )
                    elif atomic_claim:
                        # Telegram failed for a relevant item: release the
                        # claim so a later poll can retry it once.
                        await self.dedupe.unclaim(item)
                except Exception:
                    if atomic_claim:
                        try:
                            await self.dedupe.unclaim(item)
                        except Exception:
                            logger.exception(
                                "Could not release dedupe claim for %s:%s",
                                item.platform,
                                item.item_id,
                            )
                    raise
        except Exception as exc:
            # Мережеві збої (httpx ConnectTimeout тощо) — не повний CRITICAL traceback
            # у Better Stack кожні N секунд.
            name = type(exc).__name__
            msg = str(exc)
            transient = name in {
                "ConnectError",
                "ConnectTimeout",
                "ReadTimeout",
                "WriteTimeout",
                "PoolTimeout",
                "NetworkError",
                "TimeoutException",
                "ProxyError",
                "CurlError",
                "RequestsError",
                "RequestException",
                "ConnectionError",
                "OperationalError",
            } or "ConnectError" in msg or "All connection attempts failed" in msg or (
                "curl: (7)" in msg.lower()
                or "curl: (" in msg.lower()
                or "connect tunnel failed" in msg.lower()
                or "response 402" in msg.lower()
                or "could not connect to server" in msg.lower()
                or "database is locked" in msg.lower()
                or "getaddrinfo failed" in msg.lower()
            )
            # httpx / curl_cffi обгортки
            mod = type(exc).__module__ or ""
            if "httpx" in mod or "httpcore" in mod or "curl_cffi" in mod:
                transient = True
            if transient:
                logger.warning(
                    "Watch group %s network error (%s): %s",
                    [watch.id for watch in group.watches],
                    name,
                    msg[:300],
                )
            else:
                logger.exception(
                    "Error while running watch group %s",
                    [watch.id for watch in group.watches],
                )

    async def _post_to_group_owners(self, item: Item, group: WatchGroup) -> tuple[bool, bool]:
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
        tag_for_relevance = group.watches[0].tag if group.watches else None
        relevant, filter_reason = await self._is_relevant(
            item, group.params, owner_chat_id, tag_for_relevance
        )
        if not relevant and filter_reason:
            await stats.record_item_filtered_async(
                item.platform, filter_reason, self.config.stats_db_path
            )

        # AI 429/504 може тримати лот хвилинами — повторна перевірка віку
        # ПЕРЕД відправкою в TG (інакше «свіжий» стає годинним у чаті).
        require_ts = False
        max_age_s = max(0, int(self.config.item_max_age_minutes)) * 60
        if item.platform == "vinted" and max_age_s > 0:
            require_ts = os.getenv(
                "VINTED_MAX_AGE_REQUIRE_TS", "1"
            ).strip().lower() in {"1", "true", "yes", "on"}
        if self._should_skip_stale(item, now_ts=time.time(), require_ts=require_ts):
            await stats.record_item_filtered_async(
                item.platform, "age", self.config.stats_db_path
            )
            return False, False

        posted_any = False

        for watch in group.watches:
            if not self._owner_can_receive(watch):
                continue
            tag = AI_REJECTED_TAG if not relevant else watch.tag or None
            bot_token, chat_id, thread_id = self._resolve_feed_target(
                watch, group.platform, relevant, item
            )
            posted = await post_item(
                item,
                bot_token,
                chat_id,
                tag=tag,
                message_thread_id=thread_id,
                purchase_intents_db_path=self.config.purchase_intents_db_path,
                enable_buy_button=self.config.enable_buy_button,
            )
            posted_any = posted_any or posted

        return posted_any, relevant

    def _should_skip_stale(
        self,
        item: Item,
        *,
        now_ts: float,
        require_ts: bool,
    ) -> bool:
        """True = не постити (застарілий або немає ts при fail-closed)."""
        max_age_s = max(0, int(self.config.item_max_age_minutes)) * 60
        if max_age_s <= 0:
            return False
        pub = getattr(item, "published_at_ts", None)
        if pub is not None:
            age = now_ts - float(pub)
            if age > max_age_s:
                logger.info(
                    "Skip stale %s %s: age %.0fs > max %ss",
                    item.platform,
                    item.item_id,
                    age,
                    max_age_s,
                )
                return True
            return False
        if require_ts:
            logger.info(
                "Skip %s %s: no published_at_ts after enrich (fail-closed max-age)",
                item.platform,
                item.item_id,
            )
            return True
        return False

    def _post_destination(
        self, watch: Watch, platform: str, relevant: bool, item: Item | None = None
    ) -> tuple[int, int | None]:
        # 10.09.2026: eBay-аукціони (Item.listing_type == "AUCTION", див.
        # ebay_parser._resolve_listing_type). За замовчуванням ідуть у той
        # самий груповий "ebay"-топік, що й fixed-price (EBAY_AUCTION_TO_OWNER_DM=0).
        # Якщо True — DM власнику watch (окрема швидка реакція /snipe).
        if (
            item is not None
            and platform == "ebay"
            and getattr(item, "listing_type", "FIXED_PRICE") == "AUCTION"
            and self.config.ebay_auction_to_owner_dm
        ):
            return watch.owner_chat_id, None

    def _resolve_feed_target(
        self, watch: Watch, platform: str, relevant: bool, item: Item | None = None
    ) -> tuple[str, str, int | None]:
        """Resolve (bot_token, chat_id, message_thread_id) for posting an item.

        When FEED_ROUTING_MODE=split_bots, Vinted and eBay items are routed to
        their dedicated feed bots (direct chats, no topic_id) if configured.
        Otherwise falls back to the main bot and group/topic destination.
        """
        mode = getattr(self.config, "feed_routing_mode", "main")
        if mode == "split_bots":
            if platform == "vinted":
                token = getattr(self.config, "vinted_feed_bot_token", "")
                if token:
                    chat_id = getattr(self.config, "vinted_feed_chat_id", "") or str(
                        watch.owner_chat_id
                    )
                    return token, chat_id, None
            elif platform == "ebay":
                token = getattr(self.config, "ebay_feed_bot_token", "")
                if token:
                    chat_id = getattr(self.config, "ebay_feed_chat_id", "") or str(
                        watch.owner_chat_id
                    )
                    return token, chat_id, None

        dest_chat_id, thread_id = self._post_destination(
            watch, platform, relevant, item
        )
        return self.config.telegram_bot_token, str(dest_chat_id), thread_id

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

    def _resolve_feed_target(
        self, watch: Watch, platform: str, relevant: bool, item: Item | None = None
    ) -> tuple[str, str, int | None]:
        """Resolve (bot_token, chat_id, message_thread_id) for posting an item.

        When FEED_ROUTING_MODE=split_bots, Vinted and eBay items are routed to
        their dedicated feed bots (direct chats, no topic_id) if configured.
        Otherwise falls back to the main bot and group/topic destination.
        """
        mode = getattr(self.config, "feed_routing_mode", "main")
        if mode == "split_bots":
            if platform == "vinted":
                token = getattr(self.config, "vinted_feed_bot_token", "")
                if token:
                    chat_id = getattr(self.config, "vinted_feed_chat_id", "") or str(
                        watch.owner_chat_id
                    )
                    return token, chat_id, None
            elif platform == "ebay":
                token = getattr(self.config, "ebay_feed_bot_token", "")
                if token:
                    chat_id = getattr(self.config, "ebay_feed_chat_id", "") or str(
                        watch.owner_chat_id
                    )
                    return token, chat_id, None

        dest_chat_id, thread_id = self._post_destination(
            watch, platform, relevant, item
        )
        return self.config.telegram_bot_token, str(dest_chat_id), thread_id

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

    def _get_photo_prefilter(self, keywords: list[str]) -> "PhotoPrefilter | None":
        """Лениво будує і кешує PhotoPrefilter для конкретного набору
        keywords (звідси автоматично генеруються positive_prompts). Без
        keywords (напр. Kleinanzeigen-watch, збережений лише як готовий
        url без розпізнаного слова) будувати CLIP-промпти нема з чого —
        пре-фільтр для такого watch просто пропускається (fallback на
        звичайний ai_filter, як і раніше)."""
        if not keywords:
            return None
        key = tuple(sorted(k.lower() for k in keywords))
        prefilter = self._photo_prefilters.get(key)
        if prefilter is not None:
            return prefilter

        # Keywords можуть бути короткими тегами ("млп") — CLIP їх погано
        # розуміє. Додаємо сирі keywords + англ. формулювання.
        positive_prompts = []
        for kw in keywords:
            kw = (kw or "").strip()
            if not kw:
                continue
            positive_prompts.append(f"a photo of {kw}")
            positive_prompts.append(f"a product photo of {kw} toy or figure for sale")
        if not positive_prompts:
            positive_prompts = ["a product photo of the item for sale"]
        try:
            prefilter = PhotoPrefilter(positive_prompts=positive_prompts)
        except Exception:
            logger.exception(
                "Photo pre-filter: failed to build CLIP prompts for "
                "keywords=%s; skipping pre-filter for this watch",
                keywords,
            )
            return None
        self._photo_prefilters[key] = prefilter
        return prefilter

    async def _download_image(self, url: str) -> Path | None:
        try:
            async with httpx.AsyncClient(
                timeout=PHOTO_PREFILTER_DOWNLOAD_TIMEOUT_SECONDS
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
        except Exception as exc:
            logger.warning("Photo pre-filter: failed to download %s: %s", url, exc)
            return None

        suffix = Path(urlparse(url).path).suffix or ".jpg"
        tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
        try:
            tmp.write(response.content)
        finally:
            tmp.close()
        return Path(tmp.name)

    async def _photo_prefilter_verdict(
        self, item: Item, keywords: list[str]
    ) -> bool | None:
        """None = спірно → AI.
        True = CLIP впевнено: той товар → accept без AI.
        False = CLIP впевнено: сміття → reject без AI.
        """
        if not self.photo_prefilter_enabled:
            return None

        image_url = getattr(item, "image_url", None)
        if not image_url:
            return None

        prefilter = self._get_photo_prefilter(keywords)
        if prefilter is None:
            return None

        path = await self._download_image(image_url)
        if path is None:
            return None

        try:
            basic_ok = await asyncio.to_thread(passes_basic_checks, path)
            if not basic_ok:
                return None
            verdict: ClipVerdict = await asyncio.to_thread(prefilter.classify, path)
        except Exception:
            logger.exception(
                "Photo pre-filter: classify failed for %s:%s; skipping pre-filter",
                item.platform,
                item.item_id,
            )
            return None
        finally:
            path.unlink(missing_ok=True)

        if verdict.hard_reject:
            logger.info(
                "Photo pre-filter: rejected %s:%s before AI "
                "(label=%r, score=%.2f)",
                item.platform,
                item.item_id,
                verdict.label,
                verdict.score,
            )
            return False

        if verdict.confident_accept:
            logger.info(
                "Photo pre-filter: accepted %s:%s before AI "
                "(label=%r, score=%.2f)",
                item.platform,
                item.item_id,
                verdict.label,
                verdict.score,
            )
            return True

        logger.info(
            "Photo pre-filter: ambiguous %s:%s → AI "
            "(label=%r, score=%.2f, positive=%s)",
            item.platform,
            item.item_id,
            verdict.label,
            verdict.score,
            verdict.is_positive,
        )
        return None

    async def _is_relevant(
        self,
        item: Item,
        params: dict,
        owner_chat_id: int | None,
        tag: str | None = None,
    ) -> tuple[bool, str | None]:
        """(relevant, filter_reason). reason: text|photo|ai|None."""
        if not self.ai_filter.enabled:
            return True, None

        # 09.09.2026: раніше цей перемикач ніде не перевірявся — юзер міг
        # вимкнути собі AI-фільтр через /ai_filter off, і це не мало жодного
        # ефекту, бо ai_filter_prefs.py не викликався звідси взагалі.
        # 11.09.2026: якщо у watch є тег — перевіряємо персональний виняток
        # по тегу (/ai_filter_tags), який сам по собі вже враховує
        # глобальний /ai_filter (is_tag_enabled falls back на is_enabled
        # всередині). Без тегу (напр. Kleinanzeigen-watch без розпізнаного
        # тегу) per-tag виключень бути не може — дивимось лише глобальний
        # перемикач, як і раніше.
        if owner_chat_id is not None:
            filter_enabled_for_target = (
                ai_filter_prefs.is_tag_enabled(
                    owner_chat_id, tag, self.ai_filter_prefs_db_path
                )
                if tag
                else ai_filter_prefs.is_enabled(
                    owner_chat_id, self.ai_filter_prefs_db_path
                )
            )
            if not filter_enabled_for_target:
                return True, None

        keywords = params.get("keywords", [])

        # Шар 1 — text (дешево). True/False = фінал; None = спір → шар 2/AI.
        text_result = text_verdict(item.title, keywords)
        if text_result is not None:
            logger.info(
                "Text pre-filter: %s %s:%s before photo/AI (title=%r)",
                "accepted" if text_result else "rejected",
                item.platform,
                item.item_id,
                item.title,
            )
            return (True, None) if text_result else (False, "text")

        # Шар 2 — CLIP. True/False = фінал без AI; None = спір → AI.
        photo_verdict = await self._photo_prefilter_verdict(item, keywords)
        if photo_verdict is False:
            return False, "photo"
        if photo_verdict is True:
            return True, None

        # Шар 3 — vision LLM лише для спірних (text None + CLIP None/off).
        try:
            logger.info(
                "AI filter: contested %s:%s title=%r",
                item.platform,
                item.item_id,
                item.title,
            )
            ok = await self.ai_filter.is_relevant(
                keywords, item.title, image_url=getattr(item, "image_url", None)
            )
            return (True, None) if ok else (False, "ai")
        except Exception:
            logger.exception("AI filter crashed unexpectedly; treating as relevant")
            return True, None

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
