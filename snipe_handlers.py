"""
/snipe, /snipes, /cancel_snipe — команди снайпінгу для існуючого бота.

Винесено з telegram_bot.py в окремий модуль, щоб не роздувати вже великий
файл; register(application) викликається з build_application() поруч з
рештою add_handler(...).

Сам постріл (PlaceOffer) тут НЕ відбувається — цей модуль лише перевіряє
лот і пише завдання в snipes.db. Виконує постріл окремий процес
ebay_sniper.py.
"""
import logging
import re
from datetime import datetime

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import accounts_db
import snipes_db
import stats
from config import Config
from ebay_token import ensure_fresh_token
from ebay_trading import EbayTradingError, get_item_status
# _require_access вже реалізує "перевір доступ і сама відповідь на відмову"
# — перевикористовуємо, а не дублюємо той самий патерн.
from telegram_bot import _require_access

logger = logging.getLogger(__name__)

# eBay item ID: у /itm/<...>/<id> або /itm/<id>; іноді юзер просто кине число
ITEM_ID_IN_URL_RE = re.compile(r"/itm/(?:[^/?]+/)?(\d+)")
BARE_ITEM_ID_RE = re.compile(r"^\d{9,15}$")

# Домен посилання -> той самий короткий код маркетплейсу, що й
# ebay_parser.MARKETPLACE_IDS / ebay_trading.SITE_IDS_BY_MARKETPLACE.
# Без цього PlaceOffer/GetItemStatus у сніпері завжди йшли на SiteID
# Німеччини, незалежно від того, з якого домену юзер скопіював посилання.
EBAY_DOMAIN_TO_MARKETPLACE = {
    "ebay.de": "de",
    "ebay.co.uk": "uk",
    "ebay.com": "us",
    "ebay.fr": "fr",
    "ebay.it": "it",
    "ebay.es": "es",
    "ebay.at": "at",
    "ebay.ch": "ch",
}
DEFAULT_MARKETPLACE = "de"


def parse_ebay_item_id(text: str) -> str | None:
    text = text.strip()
    if BARE_ITEM_ID_RE.match(text):
        return text
    match = ITEM_ID_IN_URL_RE.search(text)
    return match.group(1) if match else None


def parse_ebay_marketplace(text: str) -> str:
    """Якщо юзер кинув голий item_id без посилання — маркетплейс невідомий,
    беремо DEFAULT_MARKETPLACE (той самий дефолт, що вже й був у
    ebay_trading.py). Тому користувачам, чиї лоти НЕ на ebay.de, варто
    завжди вставляти повне посилання, а не голий ID."""
    match = re.search(r"ebay\.[a-z.]+", text.strip().lower())
    if not match:
        return DEFAULT_MARKETPLACE
    domain = match.group(0)
    return EBAY_DOMAIN_TO_MARKETPLACE.get(domain, DEFAULT_MARKETPLACE)


def _fmt_end_time(dt: datetime) -> str:
    return dt.strftime("%d.%m %H:%M UTC")


async def snipe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return

    config: Config = context.application.bot_data["config"]

    if len(context.args) < 2:
        await update.effective_message.reply_text(
            "Формат: /snipe <посилання_або_item_id> <максимальна_ставка> [валюта]\n"
            "Напр.: /snipe https://www.ebay.de/itm/123456789012 145.50"
        )
        return

    item_id = parse_ebay_item_id(context.args[0])
    if item_id is None:
        await update.effective_message.reply_text(
            "Не розпізнав item ID. Встав повне посилання на лот (.../itm/...) або сам ID."
        )
        return

    marketplace = parse_ebay_marketplace(context.args[0])

    try:
        max_bid = float(context.args[1].replace(",", "."))
    except ValueError:
        await update.effective_message.reply_text("Максимальна ставка має бути числом, напр. 145.50")
        return

    currency = context.args[2].upper() if len(context.args) > 2 else "EUR"

    if not accounts_db.has_account(user.chat_id, "ebay", config.accounts_db_path):
        await update.effective_message.reply_text(
            "Спершу підключи свій eBay-акаунт: меню «🔐 Мої акаунти → Підключити eBay». "
            "Ставка робиться від твого імені, тому потрібна саме твоя авторизація."
        )
        return

    token = await ensure_fresh_token(user.chat_id, config)
    if token is None:
        await update.effective_message.reply_text(
            "Не вдалось отримати дійсний токен eBay. Перепідключи акаунт у «🔐 Мої акаунти»."
        )
        return

    try:
        status = await get_item_status(item_id, token, config.ebay_environment, marketplace=marketplace)
    except EbayTradingError as exc:
        await update.effective_message.reply_text(f"Не вдалось отримати лот з eBay: {exc}")
        return

    if status.listing_status != "Active":
        await update.effective_message.reply_text(
            f"Лот {item_id} має статус «{status.listing_status}» — не активний, снайп не має сенсу."
        )
        return

    if status.current_price is not None and max_bid <= status.current_price:
        await update.effective_message.reply_text(
            f"⚠️ Поточна ціна вже {status.current_price} {status.currency} — "
            f"твій ліміт {max_bid} {currency} її не перекриває. Все одно збережу завдання, "
            "але або підніми ліміт, або скасуй: /cancel_snipe <id> (id прийде наступним повідомленням)."
        )

    snipe_id = snipes_db.create_snipe(
        owner_chat_id=user.chat_id,
        item_id=item_id,
        max_bid=max_bid,
        item_end_time=status.end_time.isoformat(),
        currency=currency,
        title=status.title or "",
        fire_offset_ms=config.snipe_default_fire_offset_ms,
        marketplace=marketplace,
        db_path=config.snipes_db_path,
    )

    await update.effective_message.reply_text(
        f"🎯 Снайп #{snipe_id} заплановано\n"
        f"Лот: {status.title or item_id}\n"
        f"Поточна ціна: {status.current_price} {status.currency} ({status.bid_count} ставок)\n"
        f"Твій ліміт: {max_bid} {currency}\n"
        f"Кінець: {_fmt_end_time(status.end_time)}\n"
        f"Постріл за {config.snipe_default_fire_offset_ms / 1000:.1f}с до кінця.\n"
        f"Скасувати: /cancel_snipe {snipe_id}"
    )


async def snipes_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return

    config: Config = context.application.bot_data["config"]
    snipes = snipes_db.get_snipes_for_owner(user.chat_id, config.snipes_db_path)
    if not snipes:
        await update.effective_message.reply_text("Немає запланованих снайпів.")
        return

    icons = {
        snipes_db.STATUS_PENDING: "⏳",
        snipes_db.STATUS_FIRED: "🎯",
        snipes_db.STATUS_WON: "✅",
        snipes_db.STATUS_LOST: "❌",
        snipes_db.STATUS_FAILED: "⚠️",
        snipes_db.STATUS_CANCELLED: "🚫",
    }
    lines = [
        f"{icons.get(s.status, '•')} #{s.id} {s.title or s.item_id} · "
        f"до {s.max_bid} {s.currency} · {s.item_end_time[:16]}"
        for s in snipes
    ]
    await update.effective_message.reply_text("\n".join(lines))


async def cancel_snipe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return

    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /cancel_snipe <id>")
        return

    config: Config = context.application.bot_data["config"]
    snipe_id = int(context.args[0])
    ok = snipes_db.cancel_snipe(snipe_id, user.chat_id, config.snipes_db_path)
    if ok:
        await stats.record_snipe_outcome_async("cancelled", config.stats_db_path)
    await update.effective_message.reply_text(
        f"Снайп #{snipe_id} скасовано." if ok else
        "Не знайдено серед твоїх активних снайпів (або вже вистрілив)."
    )


def register(application) -> None:
    application.add_handler(CommandHandler("snipe", snipe_command))
    application.add_handler(CommandHandler("snipes", snipes_list_command))
    application.add_handler(CommandHandler("cancel_snipe", cancel_snipe_command))
