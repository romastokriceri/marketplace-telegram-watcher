import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, TelegramError
from telegram.request import HTTPXRequest

from base import Item


logger = logging.getLogger(__name__)

_bots: dict[str, Bot] = {}
_bots_lock = asyncio.Lock()

REQUEST_TIMEOUT = HTTPXRequest(
    connect_timeout=5.0,
    read_timeout=15.0,
    write_timeout=15.0,
    pool_timeout=5.0,
)

MAX_RETRIES = 5
RETRY_BACKOFF_SECONDS = 2.0
MAX_RETRY_AFTER_WAIT_SECONDS = 30.0
MIN_INTERVAL_PER_CHAT_SECONDS = 3.1

_last_sent_at: dict[str, float] = {}
_chat_locks: dict[str, asyncio.Lock] = {}
_chat_locks_guard = asyncio.Lock()

# pay.ebay.* host for historical xo?action=create deep links (BIN).
_EBAY_PAY_HOST_BY_SITE = {
    "ebay.com": "pay.ebay.com",
    "www.ebay.com": "pay.ebay.com",
    "ebay.de": "pay.ebay.de",
    "www.ebay.de": "pay.ebay.de",
    "ebay.co.uk": "pay.ebay.co.uk",
    "www.ebay.co.uk": "pay.ebay.co.uk",
    "ebay.fr": "pay.ebay.fr",
    "www.ebay.fr": "pay.ebay.fr",
    "ebay.it": "pay.ebay.it",
    "www.ebay.it": "pay.ebay.it",
    "ebay.es": "pay.ebay.es",
    "www.ebay.es": "pay.ebay.es",
    "ebay.pl": "pay.ebay.pl",
    "www.ebay.pl": "pay.ebay.pl",
    "ebay.at": "pay.ebay.at",
    "www.ebay.at": "pay.ebay.at",
    "ebay.ch": "pay.ebay.ch",
    "www.ebay.ch": "pay.ebay.ch",
}


def buy_buttons_enabled(config_flag: bool | None = None) -> bool:
    if config_flag is not None:
        return bool(config_flag)
    return os.getenv("ENABLE_BUY_BUTTON", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def purchase_confirm_enabled() -> bool:
    """Buy (confirm) / purchase_intents — scaffold без реальної оплати.
    За замовчуванням ВИМКНЕНО, щоб не плутати підтвердженнями в DM."""
    return os.getenv("ENABLE_PURCHASE_CONFIRM", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def vinted_checkout_prep_enabled() -> bool:
    """Vinted: кнопка «Придбати» → Playwright Buy (+ Pay якщо VINTED_CHECKOUT_CLICK_PAY)."""
    return os.getenv("VINTED_CHECKOUT_PREP", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def _lock_for_chat(chat_id: str) -> asyncio.Lock:
    lock = _chat_locks.get(chat_id)
    if lock is not None:
        return lock
    async with _chat_locks_guard:
        lock = _chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            _chat_locks[chat_id] = lock
    return lock


@asynccontextmanager
async def _throttled(chat_id: str):
    """Серіалізує виклики Telegram API для одного chat_id і притримує їх,
    щоб не слати частіше за MIN_INTERVAL_PER_CHAT_SECONDS. Паралельні
    post_item() для одного чату більше не летять пачкою — вони чекають
    своєї черги тут, ДО того як взагалі торкнутись мережі."""
    lock = await _lock_for_chat(chat_id)
    async with lock:
        now = time.monotonic()
        wait = MIN_INTERVAL_PER_CHAT_SECONDS - (now - _last_sent_at.get(chat_id, 0.0))
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            yield
        finally:
            _last_sent_at[chat_id] = time.monotonic()


async def _get_bot(bot_token: str) -> Bot:
    """Перевикористовує один Bot (і його httpx-пул з'єднань) на токен,
    замість створення нового Bot() на КОЖЕН пост."""
    bot = _bots.get(bot_token)
    if bot is not None:
        return bot

    async with _bots_lock:
        bot = _bots.get(bot_token)
        if bot is None:
            bot = Bot(token=bot_token, request=REQUEST_TIMEOUT)
            await bot.initialize()
            _bots[bot_token] = bot
    return bot


async def close_all_bots() -> None:
    """Викликати при завершенні роботи (наприклад, з scheduler.close())."""
    for bot in _bots.values():
        try:
            await bot.shutdown()
        except Exception:
            logger.exception("Error shutting down Telegram bot instance")
    _bots.clear()


def _is_valid_item_url(url: str) -> bool:
    """Захист від кнопки, що веде на головну сторінку замість товару:
    якщо item.url порожній або схожий на 'домашню' адресу без шляху —
    не публікуємо кнопку взагалі, а не мовчки лінкуємо на home."""
    if not url:
        return False
    url = url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        return False
    path = url.split("://", 1)[1].split("/", 1)
    if len(path) < 2 or not path[1].strip("/"):
        return False
    return True


def format_listed_ago(published_at_ts: float | None, *, now: float | None = None) -> str | None:
    """Людський вік лоту з unix-ts. None якщо timestamp немає/кривий."""
    if published_at_ts is None:
        return None
    try:
        ts = float(published_at_ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    age = (time.time() if now is None else now) - ts
    if age < 0:
        age = 0.0
    seconds = int(age)
    if seconds < 60:
        return f"Виставлено: {seconds} с тому"
    minutes = seconds // 60
    if minutes < 60:
        return f"Виставлено: {minutes} хв тому"
    hours = minutes // 60
    mins = minutes % 60
    if hours < 48:
        if mins:
            return f"Виставлено: {hours} год {mins} хв тому"
        return f"Виставлено: {hours} год тому"
    days = hours // 24
    return f"Виставлено: {days} дн тому"


def build_caption(item: Item, tag: str | None = None) -> str:
    price = f"{item.price:.2f} {item.currency}".strip()
    lines = []
    if tag == "AI_FILTER_REJECTED":
        lines.append("AI FILTER: NOT PASSED")

    listing = (getattr(item, "listing_type", None) or "FIXED_PRICE").upper()
    is_auction = (item.platform or "").lower() == "ebay" and listing == "AUCTION"

    if is_auction:
        from ebay_parser import normalize_ebay_item_id, suggest_auction_max_bids
        from ebay_trading import bid_increment

        snipe_id = normalize_ebay_item_id(item.item_id) or item.item_id or "ITEM_ID"
        cur = (item.currency or "").strip()
        bids = item.bid_count if item.bid_count is not None else 0
        min_bid = item.minimum_to_bid
        if min_bid is None and item.price > 0:
            min_bid = (
                round(item.price, 2)
                if bids <= 0
                else round(item.price + bid_increment(item.price), 2)
            )
        step = bid_increment(min_bid or item.price or 1.0)
        lines.append("🔨 eBay AUCTION")
        lines.append(item.title)
        lines.append(f"Поточна ставка: {price}" + (f" ({bids} ставок)" if bids else " (ще без ставок)"))
        if min_bid is not None:
            lines.append(f"Мін. наступна ставка: {min_bid:.2f} {cur} (крок ≈ {step:.2f})")
        if item.buy_it_now_price is not None and item.buy_it_now_price > 0:
            lines.append(f"Buy It Now (викуп): {item.buy_it_now_price:.2f} {cur}")
        if item.auction_end_ts:
            from datetime import datetime, timezone

            end = datetime.fromtimestamp(item.auction_end_ts, tz=timezone.utc)
            lines.append(f"Кінець (UTC): {end.strftime('%d.%m %H:%M')}")
        suggestions = suggest_auction_max_bids(
            current_price=item.price or None,
            minimum_to_bid=min_bid,
            currency=cur,
        )
        if suggestions:
            sug = " · ".join(f"{v:g}" for v in suggestions)
            lines.append(f"Пропозиції макс.ліміту: {sug} {cur}")
        lines.extend(
            [
                "«Зробити ставку» → вкажи МАКС. ліміт → бот стежить,",
                "у останні ~2 хв поставить (не вище ліміту). Статус прийде в особисті.",
                f"Або: /snipe {snipe_id} <макс_ставка>",
            ]
        )
    else:
        lines.extend(
            [
                f"New {item.platform.upper()} item",
                item.title,
                f"Price: {price}",
            ]
        )
    listed = format_listed_ago(getattr(item, "published_at_ts", None))
    if listed:
        lines.append(listed)
    if tag:
        lines.append(f"Tag: {tag}")
    if not _is_valid_item_url(item.url):
        lines.append("⚠️ Посилання на товар недоступне")
    return "\n".join(lines)


def _with_query(url: str, **params: str) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({k: v for k, v in params.items() if v is not None})
    return urlunparse(parsed._replace(query=urlencode(query)))


# measured: 2 taps in browser after Telegram opens listing —
# (1) «Buy now» → (2) land on checkout where payment method is chosen.
# tested 2026-09-12 (manual path on vinted.de help + listing UX).
# No public checkout deep link / stable vinted://buy scheme for Telegram
# URL buttons (Bot API allows http/https only). App universal links may
# open the app on the same item page, still needing Buy → checkout.
# TODO: if Vinted ever exposes a documented checkout URL or authenticated
# checkout session link, replace this builder — login wall / shipping
# picker can push past 2 taps for first-time or incomplete profiles.
def build_vinted_buy_url(item: Item) -> str | None:
    if item.platform != "vinted":
        return None
    if item.item_id and _is_valid_item_url(item.url):
        # Prefer canonical /items/{id} from the listing host when possible.
        parsed = urlparse(item.url)
        if "/items/" in parsed.path:
            return item.url
        host = parsed.netloc or "www.vinted.de"
        return f"https://{host}/items/{item.item_id}"
    if _is_valid_item_url(item.url):
        return item.url
    return None


# Buy Now: pay.ebay.*/xo?action=create часто дає «Something went wrong»
# (rxo без повної сесії/shipping). Надійніше — сторінка лоту; юзер 1 тап Buy It Now.
def build_ebay_buy_url(item: Item) -> str | None:
    if item.platform != "ebay":
        return None
    if (item.listing_type or "FIXED_PRICE").upper() == "AUCTION":
        # Аукціон з BIN: ведемо на лот (там і ставка, і Buy It Now).
        if item.buy_it_now_price and item.buy_it_now_price > 0 and _is_valid_item_url(item.url):
            return item.url
        return None
    from ebay_parser import normalize_ebay_item_id

    legacy_id = normalize_ebay_item_id(item.item_id) or item.item_id
    if not legacy_id:
        return None

    if _is_valid_item_url(item.url):
        return item.url

    return f"https://www.ebay.de/itm/{legacy_id}"


# measured: 2 taps — (1) open listing (2) «Nachricht schreiben» compose.
# Kleinanzeigen has no cart/checkout; Buy Now must NOT be shown.
# tested 2026-09-12 against kleinanzeigen.de ad pages (contact is on-ad).
# TODO: no public stable /nachricht deep link without session; listing URL
# is the fastest reliable contact entry.
def build_kleinanzeigen_contact_url(item: Item) -> str | None:
    if item.platform != "kleinanzeigen":
        return None
    if _is_valid_item_url(item.url):
        return item.url
    return None


def build_ebay_auction_url(item: Item) -> str | None:
    """Лінк на сторінку аукціону (ставка / перегляд), не xo Buy Now."""
    if item.platform != "ebay":
        return None
    if (item.listing_type or "").upper() != "AUCTION":
        return None
    if _is_valid_item_url(item.url):
        return item.url
    if item.item_id:
        return f"https://www.ebay.de/itm/{item.item_id}"
    return None


def _ebay_marketplace_from_item(item: Item) -> str:
    host = ""
    if item.url:
        host = urlparse(item.url).netloc.lower()
    mapping = {
        "www.ebay.de": "de",
        "ebay.de": "de",
        "www.ebay.co.uk": "uk",
        "ebay.co.uk": "uk",
        "www.ebay.com": "us",
        "ebay.com": "us",
        "www.ebay.fr": "fr",
        "ebay.fr": "fr",
        "www.ebay.it": "it",
        "ebay.it": "it",
        "www.ebay.es": "es",
        "ebay.es": "es",
        "www.ebay.pl": "pl",
        "ebay.pl": "pl",
    }
    return mapping.get(host, "de")


def build_action_button(
    item: Item, *, enabled: bool | None = None
) -> InlineKeyboardButton | None:
    """Per-platform fastest action URL/callback button (Buy Now / Snipe / contact)."""
    if not buy_buttons_enabled(enabled):
        return None

    platform = (item.platform or "").lower()
    if platform == "vinted":
        # У checkout-prep режимі «Придбати» має бути callback до Playwright.
        # Прямий URL на /items/... лише відкриває лот і маскує поломку intent-а.
        if vinted_checkout_prep_enabled():
            return None
        url = build_vinted_buy_url(item)
        if url:
            return InlineKeyboardButton(text="🛒 Придбати зараз", url=url)
        return None

    if platform == "ebay":
        if (item.listing_type or "FIXED_PRICE").upper() == "AUCTION":
            # Не URL: eBay app лише відкриває лот без форми ставки.
            # Снайп у боті — реальний шлях (потрібен ebay_sniper + OAuth).
            from ebay_parser import normalize_ebay_item_id

            legacy_id = normalize_ebay_item_id(item.item_id)
            if not legacy_id:
                return None
            market = _ebay_marketplace_from_item(item)
            return InlineKeyboardButton(
                text="🔨 Зробити ставку",
                callback_data=f"snipe:ask:{legacy_id}:{market}",
            )
        url = build_ebay_buy_url(item)
        if url:
            return InlineKeyboardButton(text="🛒 Придбати зараз", url=url)
        return None

    if platform == "kleinanzeigen":
        url = build_kleinanzeigen_contact_url(item)
        if url:
            return InlineKeyboardButton(text="💬 Написати продавцю", url=url)
        return None

    return None


def build_keyboard(
    item: Item,
    intent_id: int | None = None,
    *,
    enable_buy_button: bool | None = None,
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    platform = (item.platform or "").lower()
    is_auction = (
        platform == "ebay"
        and (item.listing_type or "FIXED_PRICE").upper() == "AUCTION"
    )

    if _is_valid_item_url(item.url):
        open_label = "Open auction" if is_auction else "Open item"
        rows.append([InlineKeyboardButton(text=open_label, url=item.url)])
    else:
        logger.warning(
            "Skipping Open-item button for %s:%s — invalid/home-page url: %r",
            item.platform,
            item.item_id,
            item.url,
        )

    # Vinted checkout-prep: callback замість прямого URL на лот
    if (
        platform == "vinted"
        and vinted_checkout_prep_enabled()
        and intent_id is not None
        and buy_buttons_enabled(enable_buy_button)
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text="🛒 Придбати",
                    callback_data=f"buy:prep:{intent_id}",
                )
            ]
        )
    else:
        action = build_action_button(item, enabled=enable_buy_button)
        if action is not None:
            rows.append([action])
        # Аукціон з Buy It Now — окрема кнопка на лот (xo deep-link ламається)
        if (
            is_auction
            and buy_buttons_enabled(enable_buy_button)
            and item.buy_it_now_price
            and item.buy_it_now_price > 0
        ):
            bin_url = item.url if _is_valid_item_url(item.url) else None
            if bin_url:
                rows.append(
                    [InlineKeyboardButton(text="🛒 Buy It Now (викуп)", url=bin_url)]
                )

    if intent_id is not None and purchase_confirm_enabled():
        if not (platform == "vinted" and vinted_checkout_prep_enabled()):
            if not is_auction:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text="Buy (confirm)",
                            callback_data=f"buy:ask:{intent_id}",
                        )
                    ]
                )

    if not rows:
        return None
    return InlineKeyboardMarkup(rows)



async def _send(
    bot: Bot,
    item: Item,
    chat_id: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None,
    message_thread_id: int | None,
) -> None:
    if item.image_url:
        try:
            async with _throttled(chat_id):
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=item.image_url,
                    caption=caption,
                    reply_markup=reply_markup,
                    message_thread_id=message_thread_id,
                )
            return
        except RetryAfter:
            # Чат уже під flood control — негайний fallback на send_message
            # був би другим приреченим викликом у той самий чат. Пропускаємо
            # fallback і даємо зовнішньому retry-циклу в post_item() почекати
            # реальний retry_after, а не подвоювати навантаження зараз.
            raise
        except TelegramError as exc:
            logger.warning(
                "Photo post failed for %s:%s, retrying as text: %s",
                item.platform,
                item.item_id,
                exc,
            )

    async with _throttled(chat_id):
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            reply_markup=reply_markup,
            message_thread_id=message_thread_id,
        )


async def post_item(
    item: Item,
    bot_token: str,
    chat_id: str,
    tag: str | None = None,
    message_thread_id: int | None = None,
    *,
    purchase_intents_db_path: str | None = None,
    enable_buy_button: bool | None = None,
) -> bool:
    """message_thread_id: якщо задано — постить у конкретну тему супергрупи
    (форум-тему). None — звичайний чат/приватка, без теми (як і раніше)."""
    chat_id = str(chat_id or "").strip()
    if not chat_id:
        logger.error("Failed to post %s:%s: chat_id is empty", item.platform, item.item_id)
        return False

    intent_id: int | None = None
    need_intent = purchase_intents_db_path and (
        purchase_confirm_enabled()
        or (
            (item.platform or "").lower() == "vinted"
            and vinted_checkout_prep_enabled()
        )
    )
    if need_intent:
        try:
            import purchase_intents

            seller = ""
            meta = getattr(item, "seller_meta", None) or {}
            if meta.get("login"):
                seller = str(meta["login"])
            elif meta.get("id") is not None:
                seller = str(meta["id"])
            try:
                posted_chat = int(chat_id)
            except ValueError:
                posted_chat = 0
            intent_id = purchase_intents.create_offered(
                platform=item.platform,
                item_id=item.item_id,
                title=item.title,
                price=item.price,
                currency=item.currency,
                url=item.url,
                posted_chat_id=posted_chat,
                seller_hint=seller,
                db_path=purchase_intents_db_path,
            )
        except Exception:
            logger.exception(
                "Could not create purchase intent for %s:%s",
                item.platform,
                item.item_id,
            )

    if (
        (item.platform or "").lower() == "vinted"
        and vinted_checkout_prep_enabled()
        and intent_id is None
    ):
        logger.error(
            "Vinted checkout button disabled for %s:%s: purchase intent was not created; "
            "refusing direct listing URL",
            item.platform,
            item.item_id,
        )

    bot = await _get_bot(bot_token)
    reply_markup = build_keyboard(
        item, intent_id=intent_id, enable_buy_button=enable_buy_button
    )
    caption = build_caption(item, tag)

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            await _send(bot, item, chat_id, caption, reply_markup, message_thread_id)
            logger.info("Posted %s:%s to Telegram", item.platform, item.item_id)
            return True
        except RetryAfter as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                wait = min(exc.retry_after + 0.5, MAX_RETRY_AFTER_WAIT_SECONDS)
                logger.warning(
                    "Flood control for %s:%s (attempt %s/%s): Telegram asked "
                    "for %ss, waiting %ss",
                    item.platform,
                    item.item_id,
                    attempt,
                    MAX_RETRIES,
                    exc.retry_after,
                    wait,
                )
                await asyncio.sleep(wait)
            continue
        except TelegramError as exc:
            last_error = exc
        except Exception as exc:  # noqa: BLE001
            last_error = exc

        if attempt < MAX_RETRIES:
            logger.warning(
                "Post attempt %s/%s failed for %s:%s (%s), retrying in %ss",
                attempt,
                MAX_RETRIES,
                item.platform,
                item.item_id,
                last_error,
                RETRY_BACKOFF_SECONDS,
            )
            await asyncio.sleep(RETRY_BACKOFF_SECONDS * attempt)

    logger.error("Failed to post %s:%s: %s", item.platform, item.item_id, last_error)
    return False


async def send_alert(bot_token: str, chat_id: str, text: str) -> bool:
    """Пряме приватне сповіщення (без теми, без кнопок) — для критичних
    збоїв, коли платформа падає кілька разів поспіль. Йде owner'у напряму
    в особисті, а не в групу з темами."""
    chat_id = str(chat_id or "").strip()
    if not chat_id:
        return False
    bot = await _get_bot(bot_token)
    try:
        async with _throttled(chat_id):
            await bot.send_message(chat_id=chat_id, text=text)
        return True
    except Exception:
        logger.exception("Failed to send alert to %s", chat_id)
        return False
