import asyncio
import logging
import time
from contextlib import asynccontextmanager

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

# Flood control найчастіше "лікується" реальним очікуванням (Telegram сам
# каже скільки саме — 10-12с у наших логах), не фіксованим бекоффом. Тому
# MAX_RETRIES піднято: 2 спроби були гарантовано замало, якщо кожне
# очікування — 10+ секунд, а не 2-4.
MAX_RETRIES = 5
RETRY_BACKOFF_SECONDS = 2.0  # тільки для НЕ-flood-control помилок
# Верхня межа очікування за одну RetryAfter-відповідь, щоб один "гарячий"
# чат/сплеск не міг заблокувати воркер на довільно довгий час.
MAX_RETRY_AFTER_WAIT_SECONDS = 30.0

# Telegram Bot API офіційно дозволяє ~1 повідомлення/сек у приватний чат,
# але супергрупи мають значно жорсткіший практичний ліміт — приблизно
# 20 повідомлень/хв на весь чат (незалежно від тем/топіків усередині нього).
# 1.1с (~54/хв) був розрахований під приватний чат і систематично пробивав
# групову стелю — звідси лавини RetryAfter, коли кілька watches постили в
# один і той самий супергруповий chat_id одночасно. 3.1с (~19/хв) вкладається
# в реальний ліміт групи з невеликим запасом.
MIN_INTERVAL_PER_CHAT_SECONDS = 3.1

_last_sent_at: dict[str, float] = {}
_chat_locks: dict[str, asyncio.Lock] = {}
_chat_locks_guard = asyncio.Lock()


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
            # Час фіксуємо і після невдалого виклику: сам факт HTTP-запиту
            # до Telegram API вже "коштує" ліміту, незалежно від результату.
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


def build_caption(item: Item, tag: str | None = None) -> str:
    price = f"{item.price:.2f} {item.currency}".strip()
    lines = []
    if tag == "AI_FILTER_REJECTED":
        lines.append("AI FILTER: NOT PASSED")
    lines.extend(
        [
            f"New {item.platform.upper()} item",
            item.title,
            f"Price: {price}",
        ]
    )
    if tag:
        lines.append(f"Tag: {tag}")
    if not _is_valid_item_url(item.url):
        lines.append("⚠️ Посилання на товар недоступне")
    return "\n".join(lines)


def build_keyboard(item: Item) -> InlineKeyboardMarkup | None:
    if not _is_valid_item_url(item.url):
        logger.warning(
            "Skipping button for %s:%s — invalid/home-page url: %r",
            item.platform,
            item.item_id,
            item.url,
        )
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text="Buy / open item", url=item.url)]]
    )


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
) -> bool:
    """message_thread_id: якщо задано — постить у конкретну тему супергрупи
    (форум-тему). None — звичайний чат/приватка, без теми (як і раніше)."""
    chat_id = str(chat_id or "").strip()
    if not chat_id:
        logger.error("Failed to post %s:%s: chat_id is empty", item.platform, item.item_id)
        return False

    bot = await _get_bot(bot_token)
    reply_markup = build_keyboard(item)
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
