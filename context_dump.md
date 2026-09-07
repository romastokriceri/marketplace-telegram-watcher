# PROJECT DUMP — Marketplace Telegram Watcher
<!-- Задача: /approve_extractor + Vinted-екстрактор -->
<!-- Generated: 2026-09-02 00:42 -->

## Agent Instructions
- Не вигадуй шляхи/сигнатури — усе, що треба, вже нижче, повністю або фрагментом.
- ДВІ незалежні задачі в цьому дампі — не змішуй їх в одному патчі:
    (a) fix Vinted 403-шторму — див. Known Issues і vinted_parser.py + scheduler.py нижче;
    (b) нова команда /approve_extractor — див. telegram_bot.py фрагмент + OpenRouter-функція нижче.
- Vinted-файл додано ПОВНІСТЮ — правь саме його, не створюй новий поруч.
- /approve_extractor реєструй ТІЄЮ Ж схемою прав, що й у фрагменті telegram_bot.py нижче (перевірка owner/owner_client), без власного варіанту.
- OpenRouter виклик — переюзай функцію/клієнт з фрагмента нижче, не пиши новий httpx-запит.
- Файли з попереднього забракованого патчу свідомо ВИКЛЮЧЕНІ — не бери їх за зразок.

## Known Issues (діагноз з логів autopost-1, 2026-09-01 21:35–21:44)
- Vinted 403-шторм: ~9 хв суцільних `WARNING Vinted API returned 403; refreshing session once` → `ERROR Vinted session bootstrap failed ... 403 Forbidden for url: https://www.vinted.fr/`, потім саме минулося. Це Datadome anti-bot бан по IP/fingerprint (Vinted навмисно блокує нелюдський трафік), а НЕ разова помилка коду.
- Ймовірна причина ескалації: VINTED_POLL_SECONDS=5 (агресивний інтервал, про ризик якого прямо попереджає README) + КОЖЕН 403 одразу тригерить новий bootstrap-запит без backoff → retry-storm сам себе підживлює.
- У логах видно кілька WARNING в одну й ту саму секунду з різних груп — схоже, що кілька watch-груп бутстраплять Vinted-сесію ПАРАЛЕЛЬНО, замість однієї спільної сесії на процес — це множить кількість запитів до vinted.fr і посилює бан.
- Fix має бути: exponential backoff+jitter на повторні 403 (не миттєвий один retry щоразу), лічильник послідовних 403 з тимчасовим 'сном' vinted-групи, і asyncio.Lock навколо bootstrap-сесії, щоб паралельні групи чекали на спільну сесію, а не плодили власні bootstrap-запити.
- НЕ чіпати kleinanzeigen_parser і VINTED_POLL_SECONDS без окремого запиту — 0 ads по kleinanzeigen схоже на нормальну поведінку (не в скоупі задачі), а зміна інтервалу — свідомий trade-off швидкість/ризик бану, не баг.

## 1. Vinted — парсинг + фетч + session bootstrap (файл з traceback'у)
### vinted_parser.py
```python
import asyncio
import logging
import time
from typing import List

import requests

from base import Item, Parser


logger = logging.getLogger(__name__)


class VintedParser(Parser):
    DOMAIN_HOSTS = {
        "de": "vinted.de",
        "fr": "vinted.fr",
        "uk": "vinted.co.uk",
        "us": "vinted.com",
    }
    DEFAULT_DOMAIN = "de"

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.vinted.de/",
    }
    BOOTSTRAP_HEADERS = {
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        )
    }

    def __init__(
        self,
        session_ttl_minutes: int = 15,
    ):
        self.session_ttl_seconds = max(session_ttl_minutes, 1) * 60
        self._sessions: dict[str, requests.Session] = {}
        self._bootstrapped_at: dict[str, float] = {}
        # прогріваємо дефолтний регіон одразу, як і раніше; інші — лениво при першому запиті
        self._bootstrap_session(self.DEFAULT_DOMAIN, force=True)

    def _host_for(self, domain: str) -> str:
        return self.DOMAIN_HOSTS.get(domain, self.DOMAIN_HOSTS[self.DEFAULT_DOMAIN])

    def _get_session(self, domain: str) -> requests.Session:
        session = self._sessions.get(domain)
        if session is None:
            session = requests.Session()
            session.headers.update(self.DEFAULT_HEADERS)
            self._sessions[domain] = session
        return session

    def _bootstrap_session(self, domain: str, force: bool = False) -> bool:
        now = time.monotonic()
        last = self._bootstrapped_at.get(domain, 0.0)
        if not force and now - last < self.session_ttl_seconds:
            return True

        session = self._get_session(domain)
        host = self._host_for(domain)
        try:
            response = session.get(
                f"https://www.{host}/",
                headers=self.BOOTSTRAP_HEADERS,
                timeout=20,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Vinted session bootstrap failed for %s: %s", host, exc)
            return False

        self._bootstrapped_at[domain] = now
        return True

    def _params(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
    ) -> dict[str, str | int | float]:
        params: dict[str, str | int | float] = {
            "per_page": 20,
            "order": "newest_first",
        }
        if keywords:
            params["search_text"] = " ".join(keywords)
        if price_min is not None:
            params["price_from"] = price_min
        if price_max is not None:
            params["price_to"] = price_max
        if catalog_ids:
            params["catalog_ids"] = catalog_ids
        return params

    async def fetch(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
        domain: str = DEFAULT_DOMAIN,
    ) -> List[Item]:
        params = self._params(keywords, price_min, price_max, catalog_ids)
        return await asyncio.to_thread(self._fetch_sync, params, domain)

    def _fetch_sync(self, params: dict[str, str | int | float], domain: str) -> List[Item]:
        if not self._bootstrap_session(domain):
            return []

        session = self._get_session(domain)
        api_url = f"https://www.{self._host_for(domain)}/api/v2/catalog/items"

        response = session.get(api_url, params=params, timeout=20)
        if response.status_code in (401, 403):
            logger.warning(
                "Vinted API returned %s; refreshing session once",
                response.status_code,
            )
            if not self._bootstrap_session(domain, force=True):
                return []
            response = session.get(api_url, params=params, timeout=20)

        if response.status_code in (401, 403):
            logger.error(
                "Vinted API still returned %s after bootstrap retry; skipping cycle",
                response.status_code,
            )
            return []

        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Vinted API request failed: %s", exc)
            return []

        return self._parse_items(response.json())

    def _parse_items(self, data: dict) -> List[Item]:
        items: List[Item] = []
        for raw in data.get("items", []):
            item = self._parse_item(raw)
            if item is not None:
                items.append(item)
        return items

    @staticmethod
    def _best_photo_url(photo: dict) -> str:
        """Vinted віддає у 'photo' і середній 'url' (напр. f800 preset), і
        'full_size_url' — оригінал без обрізки розміру. Пріоритет — оригінал."""
        return photo.get("full_size_url") or photo.get("url", "")

    def _parse_item(self, raw: dict) -> Item | None:
        price_raw = raw.get("price")
        if isinstance(price_raw, dict):
            amount = price_raw.get("amount", 0)
            currency = price_raw.get("currency_code", "")
        else:
            amount = price_raw or 0
            currency = raw.get("currency", "")

        try:
            price = float(amount)
        except (TypeError, ValueError):
            price = 0.0

        item_id = str(raw.get("id", ""))
        url = raw.get("url", "")
        image_url = ""
        photo = raw.get("photo")
        if isinstance(photo, dict):
            image_url = self._best_photo_url(photo)
        elif raw.get("photos") and isinstance(raw["photos"][0], dict):
            image_url = self._best_photo_url(raw["photos"][0])

        if not item_id or not url:
            return None

        return Item(
            platform="vinted",
            item_id=item_id,
            title=raw.get("title", ""),
            price=price,
            currency=currency,
            url=url,
            image_url=image_url,
        )

    async def aclose(self) -> None:
        for session in self._sessions.values():
            session.close()
```

## 1b. scheduler.py — фрагмент навколо _run_group (де тригериться fetch)
### scheduler.py
```python
# ...рядки 131-238 з 310...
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

        try:
            await stats.record_request_async(group.platform, self.config.stats_db_path)
            items = await parser.fetch(**group.params)
            for item in items:
                if await self.dedupe.is_new(item):
                    posted = await self._post_to_group_owners(item, group)
                    if posted:
                        await self.dedupe.mark_posted(item)
        except Exception:
            logger.exception(
                "Error while running watch group %s",
                [watch.id for watch in group.watches],
            )

    async def _post_to_group_owners(self, item: Item, group: WatchGroup) -> bool:
        relevant = await self._is_relevant(item, group.params)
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

```

## 2. run.py (event loop, де стартують scheduler + bot)
```python
"""
Єдина точка входу vinted_ebay_autopost.
Запускає: ініціалізацію БД (watches + dedupe), Telegram-бот (polling) і Scheduler — паралельно, один event loop.

Запуск:
    python run.py
"""
import asyncio
import logging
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
logger = logging.getLogger("run")

from db import init_db
from dedupe import Dedupe
from scheduler import Scheduler
from telegram_bot import run_bot
from config import load_config


async def main() -> None:
    config = load_config()

    logger.info("Ініціалізація watches DB: %s", config.db_path)
    init_db(config.db_path)

    dedupe = Dedupe(db_path=config.dedupe_db_path)
    await dedupe.init_db()
    logger.info("Dedupe DB готова: %s", config.dedupe_db_path)

    # Scheduler освіжає список watches з цим інтервалом (не плутати з EBAY/VINTED_POLL_SECONDS -
    # ті стосуються самих запитів до API всередині парсерів, якщо парсер це підтримує).
    scheduler = Scheduler(config)

    logger.info("Запуск бота + scheduler паралельно...")
    try:
        await asyncio.gather(
            run_bot(),
            scheduler.run(),
        )
    except asyncio.CancelledError:
        logger.info("Зупинка...")
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Зупинено користувачем (Ctrl+C)")

```

## 3. telegram_bot.py — фрагмент реєстрації адмін-команд (зразок для /approve_extractor)
```python
# ...рядки 48-1040 з 1057...
    "www.vinted.de": "de",
    "vinted.fr": "fr",
    "www.vinted.fr": "fr",
    "vinted.co.uk": "uk",
    "www.vinted.co.uk": "uk",
    "vinted.com": "us",
    "www.vinted.com": "us",
}

EBAY_HOST_TO_MARKET = {
    "ebay.de": "de",
    "www.ebay.de": "de",
    "ebay.co.uk": "uk",
    "www.ebay.co.uk": "uk",
    "ebay.fr": "fr",
    "www.ebay.fr": "fr",
    "ebay.com": "us",
    "www.ebay.com": "us",
}

MENU_NEW_SEARCH = "🔎 Новий пошук"
MENU_MY_WATCHES = "📋 Мої підписки"
MENU_ACCOUNTS = "🔐 Мої акаунти"
MENU_ADMIN = "👥 Користувачі"

ADMIN_ROLES = ("owner", "owner_client")

# context.user_data keys:
#   "pending_watch": {"platform": str, "params": dict, "url": str}
#   "awaiting": "link" | "ebay_keyword" | "new_tag" | None


def main_menu_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [[MENU_NEW_SEARCH, MENU_MY_WATCHES], [MENU_ACCOUNTS]]
    if is_admin:
        rows.append([MENU_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


# ---------- users ----------

async def _get_active_user(chat_id: int, config: Config) -> access.AccessUser | None:
    user = access.get_user(chat_id, config.access_db_path)
    if user is None or not user.active:
        return None
    return user


async def _get_or_create_active_user(
    chat_id: int, username: str, config: Config
) -> access.AccessUser | None:
    """Як _get_active_user, але для щойно побаченого chat_id одразу
    відкриває доступ (без коду запрошення). Якщо користувач вже існує
    і його явно деактивував адмін — доступ НЕ повертається автоматично."""
    user = access.get_user(chat_id, config.access_db_path)
    if user is None:
        access.add_user(
            chat_id=chat_id,
            username=username,
            role="user",
            invited_by=None,
            db_path=config.access_db_path,
        )
        return access.get_user(chat_id, config.access_db_path)
    if not user.active:
        return None
    return user


def _telegram_username(update: Update) -> str:
    effective_user = update.effective_user
    if effective_user is None:
        return ""
    return effective_user.username or effective_user.first_name or ""


async def _require_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> access.AccessUser | None:
    """Перевіряє доступ і сама надсилає повідомлення про відмову, якщо доступу нема.
    Для повністю нового chat_id доступ відкривається автоматично."""
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    username = _telegram_username(update)
    user = await _get_or_create_active_user(chat_id, username, config)
    if user is None:
        await update.effective_message.reply_text("🔒 Доступ призупинено адміністратором.")
        return None
    return user


async def _notify_admins_about_first_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    platform: str,
    link: str,
) -> None:
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    if not access.mark_first_link_notified(chat_id, config.access_db_path):
        return

    username = _telegram_username(update)
    display = f"@{username}" if username else str(chat_id)
    admins = [
        user.chat_id
        for user in access.list_users(config.access_db_path)
        if user.active and user.role in ADMIN_ROLES and user.chat_id != chat_id
    ]
    text = (
        "Новий користувач почав користуватись ботом:\n"
        f"{html.escape(display)} · id:{chat_id}\n"
        f"Платформа: {html.escape(platform)}\n"
        f"Посилання: {html.escape(link)}"
    )
    for admin_chat_id in sorted(set(admins)):
        try:
            await context.bot.send_message(chat_id=admin_chat_id, text=text)
        except Exception:
            logger.exception("Could not notify admin %s about new user %s", admin_chat_id, chat_id)


# ---------- парсинг лінків ----------

def parse_vinted_link(url: str) -> dict:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    domain = VINTED_HOST_TO_DOMAIN.get(host, "de")
    qs = parse_qs(parsed.query)
    params: dict = {"domain": domain}

    keywords = qs.get("search_text", [""])[0]
    if keywords:
        params["keywords"] = [k.strip() for k in keywords.split() if k.strip()]

    if "price_from" in qs:
        try:
            params["price_min"] = float(qs["price_from"][0])
        except ValueError:
            pass
    if "price_to" in qs:
        try:
            params["price_max"] = float(qs["price_to"][0])
        except ValueError:
            pass

    if "catalog[]" in qs:
        params["catalog_ids"] = ",".join(qs["catalog[]"])
    elif "catalog_ids" in qs:
        params["catalog_ids"] = qs["catalog_ids"][0]

    return params


def parse_ebay_link(url: str) -> dict:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    marketplace = EBAY_HOST_TO_MARKET.get(host, "de")
    qs = parse_qs(parsed.query)
    params: dict = {"marketplace": marketplace}

    nkw = qs.get("_nkw", [""])[0]
    if nkw:
        params["keywords"] = [k.strip() for k in nkw.split() if k.strip()]

    if "_udlo" in qs:
        try:
            params["price_min"] = float(qs["_udlo"][0])
        except ValueError:
            pass
    if "_udhi" in qs:
        try:
            params["price_max"] = float(qs["_udhi"][0])
        except ValueError:
            pass

    if "_sacat" in qs and qs["_sacat"][0] not in ("", "0"):
        params["category_ids"] = qs["_sacat"][0]

    return params


def parse_kleinanzeigen_link(url: str) -> dict:
    """Kleinanzeigen кодує ціну і ключове слово в шляху, не в query:
    /s-<keyword>/preis:<min>:<max>/k0

    Використовується лише для показу короткого підсумку (ключові слова,
    ціна) користувачу. Реальний запит до Kleinanzeigen робиться по
    ПОВНОМУ оригінальному посиланню (watch.url) — з усіма фільтрами
    (район, кімнати, площа тощо), які цей парсер не розбирає.
    """
    parsed = urlparse(url)
    path = parsed.path

    params: dict = {}

    price_match = re.search(r"/preis:(\d*):(\d*)/", path)
    if price_match:
        lo, hi = price_match.groups()
        if lo:
            params["price_min"] = float(lo)
        if hi:
            params["price_max"] = float(hi)

    keyword_match = re.search(r"/s-([^/]+)/", path)
    if keyword_match:
        slug = keyword_match.group(1)
        if slug not in ("preis", "k0"):
            params["keywords"] = [w for w in slug.split("-") if w]

    return params


# ---------- форматування ----------

def _price_range_str(params: dict) -> str:
    price_min = params.get("price_min")
    price_max = params.get("price_max")
    if price_min is None and price_max is None:
        return "будь-яка"
    lo = f"{price_min:g}" if price_min is not None else "0"
    hi = f"{price_max:g}" if price_max is not None else "∞"
    return f"€{lo}-{hi}"


PLATFORM_ICONS = {"vinted": "🛍", "ebay": "🅴", "kleinanzeigen": "📦"}


def watch_summary_text(platform: str, params: dict) -> str:
    icon = PLATFORM_ICONS.get(platform, "🔎")
    keywords = " ".join(params.get("keywords", []))
    if platform == "kleinanzeigen":
        keyword_line = keywords or "(враховано весь фільтр з посилання)"
    else:
        keyword_line = keywords or "—"
    return (
        f"{icon} <b>{platform.capitalize()}</b>\n"
        f"🔑 Ключові слова: {keyword_line}\n"
        f"💶 Ціна: {_price_range_str(params)}"
    )


def format_watch_line(watch: Watch) -> str:
    icon = PLATFORM_ICONS.get(watch.platform, "🔎")
    status = "▶️" if watch.active else "⏸"
    pets_mark = " 🐾" if watch.platform == "kleinanzeigen" and watch.require_pets_allowed else ""
    try:
        params = json.loads(watch.params_json)
    except json.JSONDecodeError:
        params = {}
    keywords = " ".join(params.get("keywords", []))
    return f"{status} {icon} {keywords} · {_price_range_str(params)}{pets_mark}"


def watch_action_keyboard(watch_id: int, active: bool) -> InlineKeyboardMarkup:
    toggle_label = "⏸ Призупинити" if active else "▶️ Активувати"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(toggle_label, callback_data=f"watch:toggle:{watch_id}"),
                InlineKeyboardButton("🗑 Видалити", callback_data=f"watch:delconfirm:{watch_id}"),
            ]
        ]
    )


def tags_keyboard(tags: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"🏷 {tag}", callback_data=f"newwatch:tag:{tag}")] for tag in tags]
    rows.append([InlineKeyboardButton("➕ Новий тег", callback_data="newwatch:newtag")])
    return InlineKeyboardMarkup(rows)


def tag_group_keyboard(watches: list[Watch], tag: str) -> InlineKeyboardMarkup:
    rows = []
    for w in watches:
        label = format_watch_line(w)
        rows.append(
            [
                InlineKeyboardButton(label, callback_data=f"watch:toggle:{w.id}"),
                InlineKeyboardButton("🗑", callback_data=f"watch:delconfirm:{w.id}"),
            ]
        )
    safe_tag = tag.replace(":", "∶")
    rows.append([InlineKeyboardButton("⏸ Призупинити весь тег", callback_data=f"tag:pauseall:{safe_tag}")])
    return InlineKeyboardMarkup(rows)


def delete_confirm_keyboard(watch_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Так, видалити", callback_data=f"watch:delyes:{watch_id}"),
                InlineKeyboardButton("❌ Скасувати", callback_data=f"watch:delno:{watch_id}"),
            ]
        ]
    )


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Додати користувача", callback_data="admin:add")],
            [InlineKeyboardButton("📋 Список користувачів", callback_data="admin:list")],
            [InlineKeyboardButton("📊 Статистика запитів", callback_data="admin:stats")],
        ]
    )


def user_row_keyboard(u: access.AccessUser) -> InlineKeyboardMarkup:
    if u.role in ADMIN_ROLES:
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Адміністратор", callback_data="admin:noop")]])
    if u.active:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("🗑 Видалити доступ", callback_data=f"admin:deact:{u.chat_id}")]]
        )
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("♻️ Повернути доступ", callback_data=f"admin:react:{u.chat_id}")]]
    )


def accounts_menu_keyboard(chat_id: int, config: Config) -> InlineKeyboardMarkup:
    """Меню 'Мої акаунти': кожен користувач підключає СВІЙ eBay-акаунт
    через OAuth (авторизація на сайті eBay, бот не бачить пароль).
    Vinted поки не показуємо тут — для нього немає офіційного OAuth."""
    rows = []
    ebay_linked = accounts_db.has_account(chat_id, "ebay", config.accounts_db_path)
    if ebay_linked:
        rows.append(
            [InlineKeyboardButton("✅ eBay підключено", callback_data="account:noop")]
        )
        rows.append(
            [InlineKeyboardButton("🗑 Відключити eBay", callback_data="account:unlink:ebay")]
        )
    else:
        auth_url = build_authorize_url(chat_id, config)
        rows.append([InlineKeyboardButton("➕ Підключити eBay", url=auth_url)])
    return InlineKeyboardMarkup(rows)


# ---------- /start і access ----------

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    username = update.effective_user.username or update.effective_user.first_name or ""

    context.user_data["awaiting"] = None
    context.user_data.pop("pending_watch", None)

    existing = access.get_user(chat_id, config.access_db_path)
    code = context.args[0] if context.args else None

    if existing is not None:
        if not existing.active:
            await update.effective_message.reply_text("🔒 Доступ призупинено адміністратором.")
            return
        await update.effective_message.reply_text(
            "З поверненням! Обери дію знизу 👇",
            reply_markup=main_menu_keyboard(existing.role in ADMIN_ROLES),
        )
        return

    if code:
        invite = access.get_invite(code, config.access_db_path)
        if invite is None:
            await update.effective_message.reply_text("Код невалідний або відкликаний.")
            return

        access.add_user(
            chat_id=chat_id,
            username=username,
            role="user",
            invited_by=invite["created_by"],
            db_path=config.access_db_path,
        )
        cloned = clone_watches(invite["source_chat_id"], chat_id, config.db_path)

        await update.effective_message.reply_text(
            f"✅ Доступ надано! Склоновано {cloned} підписок.\n\nОбери дію знизу 👇",
            reply_markup=main_menu_keyboard(False),
        )
        return

    # немає коду запрошення — новий користувач все одно отримує доступ одразу,
    # просто без клонованих підписок
    access.add_user(
        chat_id=chat_id,
        username=username,
        role="user",
        invited_by=None,
        db_path=config.access_db_path,
    )
    await update.effective_message.reply_text(
        "Привіт! Доступ відкрито.\n\nОбери дію знизу 👇",
        reply_markup=main_menu_keyboard(False),
    )


# ---------- текстові повідомлення ----------

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return

    text = (update.effective_message.text or "").strip()

    if text == MENU_NEW_SEARCH:
        context.user_data["awaiting"] = "link"
        await update.effective_message.reply_text("Встав посилання на пошук Vinted, eBay або Kleinanzeigen.")
        return

    if text == MENU_MY_WATCHES:
        await show_my_watches(update, context, user)
        return

    if text == MENU_ACCOUNTS:
        await show_accounts_menu(update, context, user)
        return

    if text == MENU_ADMIN:
        if user.role not in ADMIN_ROLES:
            return
        await update.effective_message.reply_text("Керування користувачами:", reply_markup=admin_menu_keyboard())
        return

    awaiting = context.user_data.get("awaiting")
    if awaiting == "ebay_keyword":
        await _handle_ebay_keyword(update, context, text)
        return
    if awaiting == "new_tag":
        await _handle_new_tag(update, context, text, user)
        return

    await _handle_link(update, context, text)


async def _handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if VINTED_LINK_RE.search(text):
        platform = "vinted"
        params = parse_vinted_link(text)
    elif EBAY_LINK_RE.search(text):
        platform = "ebay"
        params = parse_ebay_link(text)
    elif KLEINANZEIGEN_LINK_RE.search(text):
        platform = "kleinanzeigen"
        params = parse_kleinanzeigen_link(text)
    else:
        await update.effective_message.reply_text(
            "Це не схоже на посилання Vinted, eBay або Kleinanzeigen 🤔\n"
            "Скопіюй посилання зі сторінки пошуку і встав сюди."
        )
        return

    context.user_data["pending_watch"] = {"platform": platform, "params": params, "url": text}
    context.user_data["awaiting"] = None

    if platform == "kleinanzeigen":
        # повне посилання (з усіма фільтрами користувача — район, кімнати,
        # площа тощо) вже збережене в url і буде використане напряму
        # планувальником; keywords тут потрібні лише для підсумку і НЕ
        # блокують створення watch, якщо їх не вдалось розпізнати
        await _show_summary_and_ask_tag(update, context)
        return

    if not params.get("keywords"):
        if platform == "ebay":
            context.user_data["awaiting"] = "ebay_keyword"
            await update.effective_message.reply_text(
                "В посиланні нема ключового слова. Напиши текстом що шукати."
            )
            return
        context.user_data.pop("pending_watch", None)
        await update.effective_message.reply_text(
            "Не вдалось знайти ключове слово в посиланні Vinted. Спробуй інше посилання."
        )
        return

    await _show_summary_and_ask_tag(update, context)


async def _handle_ebay_keyword(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if not text:
        await update.effective_message.reply_text("Напиши хоч одне слово.")
        return

    pending = context.user_data.get("pending_watch")
    if not pending:
        context.user_data["awaiting"] = None
        await update.effective_message.reply_text("Почни спочатку — тисни 🔎 Новий пошук.")
        return

    pending["params"]["keywords"] = [k.strip() for k in text.split() if k.strip()]
    context.user_data["awaiting"] = None
    await _show_summary_and_ask_tag(update, context)


async def _show_summary_and_ask_tag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data["pending_watch"]
    summary = watch_summary_text(pending["platform"], pending["params"])
    await update.effective_message.reply_text(summary, parse_mode="HTML")

    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    tags = get_tags(config.db_path, owner_chat_id=chat_id)
    await update.effective_message.reply_text("Обери тег 🏷", reply_markup=tags_keyboard(tags))


async def tag_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    user = await _get_active_user(update.effective_chat.id, context.application.bot_data["config"])
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    pending = context.user_data.get("pending_watch")
    if not pending:
        await query.edit_message_text("Сесія застаріла, тисни 🔎 Новий пошук ще раз.")
        return

    data = query.data or ""
    if data == "newwatch:newtag":
        context.user_data["awaiting"] = "new_tag"
        await query.edit_message_text("Напиши назву нового тегу:")
        return

    tag = data.split(":", 2)[2]
    watch_id = _save_watch(context, tag, update.effective_chat.id)
    await query.edit_message_text(
        f"✅ Готово (ID:{watch_id})\nТег «{tag}» — стежу за новими лотами.",
        reply_markup=watch_action_keyboard(watch_id, active=True),
    )


async def _handle_new_tag(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, user: access.AccessUser) -> None:
    tag = text.strip()
    if not tag:
        await update.effective_message.reply_text("Назва не може бути порожньою. Спробуй ще раз.")
        return

    context.user_data["awaiting"] = None
    watch_id = _save_watch(context, tag, user.chat_id)
    await update.effective_message.reply_text(
        f"✅ Готово (ID:{watch_id})\nТег «{tag}» — стежу за новими лотами.",
        reply_markup=watch_action_keyboard(watch_id, active=True),
    )


def _save_watch(context: ContextTypes.DEFAULT_TYPE, tag: str, owner_chat_id: int) -> int:
    pending = context.user_data.pop("pending_watch")
    config: Config = context.application.bot_data["config"]
    return create_watch(
        platform=pending["platform"],
        params_json=json.dumps(pending["params"], ensure_ascii=False),
        owner_chat_id=owner_chat_id,
        tag=tag,
        url=pending.get("url", ""),
        db_path=config.db_path,
    )


# ---------- мої підписки ----------

async def show_my_watches(update: Update, context: ContextTypes.DEFAULT_TYPE, user: access.AccessUser) -> None:
    config: Config = context.application.bot_data["config"]
    watches = get_watches(config.db_path, owner_chat_id=user.chat_id)

    if not watches:
        await update.effective_message.reply_text(
            "Списків поки немає. Тисни 🔎 Новий пошук щоб додати перший.",
            reply_markup=main_menu_keyboard(user.role in ADMIN_ROLES),
        )
        return

    grouped: dict[str, list[Watch]] = {}
    for w in watches:
        grouped.setdefault(w.tag or "Без тегу", []).append(w)

    for tag, items in grouped.items():
        await update.effective_message.reply_text(
            f"📁 <b>{tag}</b>",
            parse_mode="HTML",
            reply_markup=tag_group_keyboard(items, tag),
        )


async def watch_action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    data = query.data or ""
    parts = data.split(":", 2)
    action = parts[1]
    watch_id = int(parts[2])

    # захист: юзер керує тільки СВОЇМИ watches
    own_watches = {w.id: w for w in get_watches(config.db_path, owner_chat_id=chat_id)}
    watch = own_watches.get(watch_id)
    if watch is None:
        await query.edit_message_text("Цей watch не знайдено (можливо, вже видалено).")
        return

    if action == "toggle":
        new_active = not watch.active
        set_active(watch_id, new_active, config.db_path)
        await query.edit_message_reply_markup(reply_markup=watch_action_keyboard(watch_id, new_active))

    elif action == "delconfirm":
        await query.edit_message_reply_markup(reply_markup=delete_confirm_keyboard(watch_id))

    elif action == "delyes":
        delete_watch(watch_id, config.db_path)
        await query.edit_message_text(f"🗑 Watch #{watch_id} видалено.")

    elif action == "delno":
        await query.edit_message_reply_markup(reply_markup=watch_action_keyboard(watch_id, watch.active))


async def tag_pauseall_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    safe_tag = (query.data or "").split(":", 2)[2]
    tag = safe_tag.replace("∶", ":")

    watches = get_watches(config.db_path, owner_chat_id=chat_id)
    matched = [w for w in watches if w.tag == tag and w.active]
    for w in matched:
        set_active(w.id, False, config.db_path)

    await query.edit_message_text(f"⏸ Призупинено {len(matched)} підписок у тегу «{tag}».")


# ---------- мої акаунти (OAuth) ----------

async def show_accounts_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, user: access.AccessUser) -> None:
    config: Config = context.application.bot_data["config"]
    await update.effective_message.reply_text(
        "🔐 <b>Мої акаунти</b>\n\n"
        "Підключіть свій eBay-акаунт, щоб покупки йшли від вашого імені, "
        "а не через акаунт власника бота. Бот ніколи не бачить ваш пароль — "
        "авторизація відбувається напряму на сайті eBay.",
        parse_mode="HTML",
        reply_markup=accounts_menu_keyboard(user.chat_id, config),
    )


async def account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    data = query.data or ""
    if data == "account:noop":
        return

    if data == "account:unlink:ebay":
        accounts_db.delete_account(chat_id, "ebay", config.accounts_db_path)
        await query.edit_message_text(
            "🗑 eBay-акаунт відключено.",
            reply_markup=accounts_menu_keyboard(chat_id, config),
        )
        return


# ---------- адмінка: користувачі ----------

async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None or user.role not in ADMIN_ROLES:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    data = query.data or ""
    action = data.split(":", 1)[1] if ":" in data else ""

    if action == "noop":
        return

    if action == "add":
        code = access.generate_invite(created_by=chat_id, source_chat_id=chat_id, db_path=config.access_db_path)
        bot_username = (await context.bot.get_me()).username
        link = f"https://t.me/{bot_username}?start={code}"
        await query.edit_message_text(
            f"Код запрошення: <b>{code}</b>\nПосилання: {link}\n\n"
            f"Новий юзер отримає копію твоїх поточних активних підписок.",
            parse_mode="HTML",
        )
        return

    if action == "list":
        users = access.list_users(config.access_db_path)
        if not users:
            await query.edit_message_text("Користувачів поки немає.")
            return
        await query.edit_message_text("📋 Список користувачів:")
        for u in users:
            status = "🟢" if u.active else "🔴"
            label = f"{status} {u.username or u.chat_id} · {u.role} · id:{u.chat_id}"
            await context.bot.send_message(
                chat_id=chat_id, text=label, reply_markup=user_row_keyboard(u)
            )
        return

    if action == "stats":
        import stats as stats_module
        ebay_rpm = stats_module.requests_per_minute("ebay", config.stats_db_path)
        vinted_rpm = stats_module.requests_per_minute("vinted", config.stats_db_path)
        await query.edit_message_text(
            f"📊 Запитів/хв:\neBay: {ebay_rpm}\nVinted: {vinted_rpm}"
        )
        return

    if action.startswith("deact:"):
        target_chat_id = int(action.split(":", 1)[1])
        target = access.get_user(target_chat_id, config.access_db_path)
        if target and target.role in ADMIN_ROLES:
            await query.edit_message_text("Не можна прибрати доступ адміністратору.")
            return
        access.deactivate_user(target_chat_id, config.access_db_path)
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("♻️ Повернути доступ", callback_data=f"admin:react:{target_chat_id}")]]
            )
        )
        return

    if action.startswith("react:"):
        target_chat_id = int(action.split(":", 1)[1])
        access.reactivate_user(target_chat_id, config.access_db_path)
        await query.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🗑 Видалити доступ", callback_data=f"admin:deact:{target_chat_id}")]]
            )
        )
        return


# ---------- fallback текстові команди ----------

def _watch_id_from_args(args: list[str]) -> int | None:
    if len(args) != 1:
        return None
    try:
        return int(args[0])
    except ValueError:
        return None


async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    await show_my_watches(update, context, user)


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_active_by_id(update, context, active=False)


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_active_by_id(update, context, active=True)


async def _set_active_by_id(update: Update, context: ContextTypes.DEFAULT_TYPE, active: bool) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    watch_id = _watch_id_from_args(context.args)
    if watch_id is None:
        cmd = "resume" if active else "pause"
        await update.effective_message.reply_text(f"Формат: /{cmd} <id>")
        return

    config: Config = context.application.bot_data["config"]
    own_ids = {w.id for w in get_watches(config.db_path, owner_chat_id=user.chat_id)}
    if watch_id not in own_ids:
        await update.effective_message.reply_text("Не знайдено серед твоїх підписок.")
        return

    set_active(watch_id, active, config.db_path)
    state = "активовано" if active else "призупинено"
    await update.effective_message.reply_text(f"Watch #{watch_id} {state}")


async def pause_tag_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    if not context.args:
        await update.effective_message.reply_text("Формат: /pause_tag <назва>")
        return
    tag = " ".join(context.args)
    config: Config = context.application.bot_data["config"]
    watches = get_watches(config.db_path, owner_chat_id=user.chat_id)
    matched = [w for w in watches if w.tag == tag and w.active]
    for w in matched:
        set_active(w.id, False, config.db_path)
    await update.effective_message.reply_text(f"Призупинено {len(matched)} watch(es) у тегу «{tag}».")


async def remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    watch_id = _watch_id_from_args(context.args)
    if watch_id is None:
        await update.effective_message.reply_text("Формат: /remove <id>")
        return

    config: Config = context.application.bot_data["config"]
    own_ids = {w.id for w in get_watches(config.db_path, owner_chat_id=user.chat_id)}
    if watch_id not in own_ids:
        await update.effective_message.reply_text("Не знайдено серед твоїх підписок.")
        return

    delete_watch(watch_id, config.db_path)
    await update.effective_message.reply_text(f"Watch #{watch_id} видалено")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    dedupe_path = config.dedupe_db_path

    try:
        with sqlite3.connect(dedupe_path) as conn:
            total = conn.execute("SELECT COUNT(*) FROM posted_items").fetchone()[0]
            today = conn.execute(
                "SELECT COUNT(*) FROM posted_items WHERE date(posted_at) = date('now')"
            ).fetchone()[0]
    except sqlite3.OperationalError:
        await update.effective_message.reply_text("Ще немає даних (dedupe DB порожня або не знайдена).")
        return

    await update.effective_message.reply_text(f"📊 Сьогодні знайдено: {today}\nВсього за весь час: {total}")


async def whoami_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    username = _telegram_username(update)
    text = f"Твій chat_id: <code>{chat_id}</code>"
    if username:
        text += f"\nUsername: @{username}"
    await update.effective_message.reply_text(text, parse_mode="HTML")

async def register_topic_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Викликати ВСЕРЕДИНІ потрібної теми супергрупи:
    /register_topic <vinted|ebay|kleinanzeigen|ai_rejected|system> <owner_chat_id>
    owner_chat_id береться через /whoami тієї людини, чий фід сюди прив'язуємо."""
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id
    caller_access = access.get_user(caller, config.access_db_path)
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        return  # тихо ігноруємо в групі — не палимо адмінські команди стороннім

    if len(context.args) != 2 or context.args[0] not in group_topics.TOPIC_KEYS:
        await update.effective_message.reply_text(
            f"Формат: /register_topic <{'|'.join(group_topics.TOPIC_KEYS)}> <owner_chat_id>"
        )
        return

    topic_key, owner_arg = context.args
    thread_id = update.effective_message.message_thread_id
    if thread_id is None:
        await update.effective_message.reply_text("Цю команду треба писати ВСЕРЕДИНІ конкретної теми, не в General.")
        return

    group_topics.set_topic(
        owner_chat_id=int(owner_arg),
        topic_key=topic_key,
        group_chat_id=update.effective_chat.id,
        message_thread_id=thread_id,
        db_path=config.group_topics_db_path,
    )
    await update.effective_message.reply_text(f"✅ Тема «{topic_key}» прив'язана до owner {owner_arg}.")


async def require_pets_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Персональний перемикач: постити з Kleinanzeigen лише оголошення,
    де в описі згадано, що господар не проти домашніх тварин.
    Впливає ТІЛЬКИ на watch того, хто викликав команду, — не на клієнтів,
    навіть якщо вони склонували собі той самий watch за інвайтом."""
    user = await _require_access(update, context)
    if user is None:
        return
    watch_id = _watch_id_from_args(context.args)
    if watch_id is None:
        await update.effective_message.reply_text("Формат: /require_pets <id>")
        return

    config: Config = context.application.bot_data["config"]
    own_watches = {w.id: w for w in get_watches(config.db_path, owner_chat_id=user.chat_id)}
    watch = own_watches.get(watch_id)
    if watch is None:
        await update.effective_message.reply_text("Не знайдено серед твоїх підписок.")
        return
    if watch.platform != "kleinanzeigen":
        await update.effective_message.reply_text("Цей фільтр працює тільки для Kleinanzeigen.")
        return

    new_value = not watch.require_pets_allowed
    set_require_pets_allowed(watch_id, new_value, config.db_path)
    state = (
        "увімкнено ✅ (постить лише оголошення, де тварини дозволені)"
        if new_value
        else "вимкнено"
    )
    await update.effective_message.reply_text(f"Фільтр тварин для watch #{watch_id}: {state}")


#--------тимчасовий блок ----------
async def debug_any_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info(
        "DEBUG update: chat_id=%s chat_type=%s user_id=%s thread_id=%s text=%r",
        update.effective_chat.id if update.effective_chat else None,
        update.effective_chat.type if update.effective_chat else None,
        update.effective_user.id if update.effective_user else None,
        update.effective_message.message_thread_id if update.effective_message else None,
        update.effective_message.text if update.effective_message else None,
    )
    
# ---------- застосунок ----------

def build_application(config: Config) -> Application:
    application = Application.builder().token(config.telegram_bot_token).build()
    application.bot_data["config"] = config

    accounts_db.init_db(config.accounts_db_path)

    # сідимо owner / owner_client з .env при кожному старті
    access.ensure_seed_user(config.owner_chat_id, "owner", "owner", config.access_db_path)
    access.ensure_seed_user(config.owner_client_chat_id, "owner_client", "owner_client", config.access_db_path)
    
    
    application.add_handler(MessageHandler(filters.ALL, debug_any_update), group=-1)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", start_command))
    application.add_handler(CommandHandler("list", list_command))
    application.add_handler(CommandHandler("pause", pause_command))
    application.add_handler(CommandHandler("resume", resume_command))
    application.add_handler(CommandHandler("pause_tag", pause_tag_command))
    application.add_handler(CommandHandler("remove", remove_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("whoami", whoami_command))
    application.add_handler(CommandHandler("require_pets", require_pets_command))
    application.add_handler(CommandHandler("register_topic", register_topic_command))

    application.add_handler(CallbackQueryHandler(tag_callback, pattern=r"^newwatch:"))
    application.add_handler(CallbackQueryHandler(tag_pauseall_callback, pattern=r"^tag:pauseall:"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin:"))
    application.add_handler(CallbackQueryHandler(account_callback, pattern=r"^account:"))
    application.add_handler(CallbackQueryHandler(watch_action_callback, pattern=r"^watch:"))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    return application


async def run_bot() -> None:
    """Async entrypoint — сумісний з asyncio.gather в run.py (без run_polling())."""
    config = load_config()
    application = build_application(config)

    await application.initialize()
    await application.start()
```

## 4. .env — тільки назви змінних (без значень)
```
TIMEZONE
OPENROUTER_MODEL
OPENROUTER_API_KEY
OWNER_CHAT_ID
VINTED_POLL_SECONDS
KLEINANZEIGEN_POLL_SECONDS
```

## 4b. Існуючий OpenRouter-клієнт/функція (де це вже робить AI_FILTER_ENABLED) — переюзати, не писати заново
### tests\test_smoke.py
```python
def make_config(tmp_path) -> Config:
    return Config(
        ebay_client_id="client-id",
        ebay_client_secret="client-secret",
        telegram_bot_token="token",
        telegram_chat_id="chat",
        telegram_chat_id_filtered="",
        db_path=str(tmp_path / "watches.db"),
        dedupe_db_path=str(tmp_path / "dedupe.db"),
        access_db_path=str(tmp_path / "access.db"),
        stats_db_path=str(tmp_path / "stats.db"),
        owner_chat_id=111,
        owner_client_chat_id=222,
        ebay_ru_name="",
        ebay_oauth_scope="scope",
        ebay_environment="production",
        oauth_state_secret="secret",
        oauth_callback_port=8443,
        oauth_callback_base_url="https://example.test",
        accounts_db_path=str(tmp_path / "accounts.db"),
        accounts_encryption_key="",
        ebay_daily_budget=4800,
        ebay_poll_seconds=300,
        vinted_poll_seconds=300,
        kleinanzeigen_poll_seconds=60,
        poll_jitter_seconds=0,
        ai_filter_enabled=False,
        openrouter_api_key="",
        openrouter_model="meta-llama/llama-3.3-70b-instruct:free",
        day_start_hour=0,
        night_start_hour=0,
        day_target_rpm=0,
        timezone="Europe/Berlin",
        group_topics_db_path=str(tmp_path / "group_topics.db"),
    )

# ---

def test_config_env_names(monkeypatch):
    expected = {
        "EBAY_CLIENT_ID",
        "EBAY_CLIENT_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_CHAT_ID_FILTERED",
        "DB_PATH",
        "DEDUPE_DB_PATH",
        "ACCESS_DB_PATH",
        "STATS_DB_PATH",
        "OWNER_CHAT_ID",
        "OWNER_CLIENT_CHAT_ID",
        "EBAY_RU_NAME",
        "EBAY_OAUTH_SCOPE",
        "EBAY_ENVIRONMENT",
        "OAUTH_STATE_SECRET",
        "OAUTH_CALLBACK_PORT",
        "OAUTH_CALLBACK_BASE_URL",
        "ACCOUNTS_DB_PATH",
        "ACCOUNTS_ENCRYPTION_KEY",
        "EBAY_DAILY_BUDGET",
        "EBAY_POLL_SECONDS",
        "VINTED_POLL_SECONDS",
        "KLEINANZEIGEN_POLL_SECONDS",
        "POLL_JITTER_SECONDS",
        "AI_FILTER_ENABLED",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
        "DAY_START_HOUR",
        "NIGHT_START_HOUR",
        "DAY_TARGET_RPM",
        "TIMEZONE",
        "GROUP_TOPICS_DB_PATH",
    }
    env_example_keys = {
        line.split("=", 1)[0]
        for line in open(".env.example", encoding="utf-8")
        if line.strip() and not line.startswith("#")
    }

    for key in expected:
        monkeypatch.setenv(key, {
            "EBAY_CLIENT_ID": "client-id",
            "EBAY_CLIENT_SECRET": "client-secret",
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHAT_ID": "chat",
            "TELEGRAM_CHAT_ID_FILTERED": "filtered",
            "DB_PATH": "data/watches.db",
            "DEDUPE_DB_PATH": "data/dedupe.db",
            "ACCESS_DB_PATH": "data/access.db",
            "STATS_DB_PATH": "data/stats.db",
            "OWNER_CHAT_ID": "111",
            "OWNER_CLIENT_CHAT_ID": "222",
            "EBAY_RU_NAME": "runame",
            "EBAY_OAUTH_SCOPE": "scope",
            "EBAY_ENVIRONMENT": "production",
            "OAUTH_STATE_SECRET": "secret",
            "OAUTH_CALLBACK_PORT": "8444",
            "OAUTH_CALLBACK_BASE_URL": "https://example.test",
            "ACCOUNTS_DB_PATH": "data/accounts.db",
            "ACCOUNTS_ENCRYPTION_KEY": "key",
            "EBAY_DAILY_BUDGET": "1234",
            "EBAY_POLL_SECONDS": "11",
            "VINTED_POLL_SECONDS": "22",
            "KLEINANZEIGEN_POLL_SECONDS": "33",
            "POLL_JITTER_SECONDS": "3",
            "AI_FILTER_ENABLED": "1",
            "OPENROUTER_API_KEY": "openrouter-key",
            "OPENROUTER_MODEL": "test-model",
            "DAY_START_HOUR": "7",
            "NIGHT_START_HOUR": "23",
            "DAY_TARGET_RPM": "1.5",
            "TIMEZONE": "Europe/Berlin",
            "GROUP_TOPICS_DB_PATH": "data/group_topics.db",
        }[key])

    config = load_config()

    assert env_example_keys == expected
    assert config.ebay_client_id == "client-id"
    assert config.ebay_client_secret == "client-secret"
    assert config.telegram_bot_token == "token"
    assert config.telegram_chat_id == "chat"
    assert config.telegram_chat_id_filtered == "filtered"
    assert config.db_path == "data/watches.db"
    assert config.dedupe_db_path == "data/dedupe.db"
    assert config.access_db_path == "data/access.db"
    assert config.stats_db_path == "data/stats.db"
    assert config.owner_chat_id == 111
    assert config.owner_client_chat_id == 222
    assert config.ebay_ru_name == "runame"
    assert config.ebay_oauth_scope == "scope"
    assert config.ebay_environment == "production"
    assert config.oauth_state_secret == "secret"
    assert config.oauth_callback_port == 8444
    assert config.oauth_callback_base_url == "https://example.test"
    assert config.accounts_db_path == "data/accounts.db"
    assert config.accounts_encryption_key == "key"
    assert config.ebay_daily_budget == 1234
    assert config.ebay_poll_seconds == 11
    assert config.vinted_poll_seconds == 22
    assert config.kleinanzeigen_poll_seconds == 33
    assert config.poll_jitter_seconds == 3
    assert config.ai_filter_enabled is True
    assert config.openrouter_api_key == "openrouter-key"
    assert config.openrouter_model == "test-model"
    assert config.day_start_hour == 7
    assert config.night_start_hour == 23
    assert config.day_target_rpm == 1.5
    assert config.timezone == "Europe/Berlin"
    assert config.group_topics_db_path == "data/group_topics.db"
```
