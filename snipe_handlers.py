"""
/snipe, /snipes, /cancel_snipe — команди снайпінгу для існуючого бота.

Винесено з telegram_bot.py в окремий модуль, щоб не роздувати вже великий
файл; register(application) викликається з build_application() поруч з
рештою add_handler(...).

Сам постріл (PlaceOffer) тут НЕ відбувається — цей модуль лише перевіряє
лот і пише завдання в snipes.db. Виконує постріл окремий процес
ebay_sniper.py.
"""
import asyncio
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

import accounts_db
import snipes_db
import stats
from config import Config
from ebay_token import ensure_fresh_token
from ebay_trading import EbayTradingError, get_item_status
from snipe.provider import is_bidslammer_configured
# _require_access вже реалізує "перевір доступ і сама відповідь на відмову"
# — перевикористовуємо, а не дублюємо той самий патерн.
from telegram_bot import _require_access

logger = logging.getLogger(__name__)

# eBay item ID: у /itm/<...>/<id> або /itm/<id>; іноді юзер просто кине число
# Browse API раніше писав у кнопку v1|123|0 — теж приймаємо.
ITEM_ID_IN_URL_RE = re.compile(r"/itm/(?:[^/?]+/)?(\d+)")
BARE_ITEM_ID_RE = re.compile(r"^\d{9,15}$")
# callback: snipe:ask:<id>:<market> — id цифри АБО v1|digits|0
SNIPE_ASK_RE = re.compile(
    r"^snipe:ask:((?:v1\|)?\d{9,15}(?:\|\d+)?):([a-z]{2})$"
)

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
    "ebay.pl": "pl",
}
DEFAULT_MARKETPLACE = "de"
AWAITING_SNIPE_KEY = "awaiting_snipe"
MAX_BID_ATTEMPTS = 3


def parse_max_bid(text: str, limit: Decimal) -> Decimal:
    """Parse a user's euro ceiling without converting through binary floats."""
    raw = "".join((text or "").split()).replace(",", ".")
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ValueError("Введи суму числом, наприклад 12,50 €.") from None
    if not value.is_finite():
        raise ValueError("Сума має бути скінченним числом.")
    if value <= 0:
        raise ValueError("Максимальна ставка має бути більшою за 0 €.")
    if value > limit:
        raise ValueError(f"Максимальна ставка не може перевищувати {limit} €.")
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

_MARKET_CURRENCY = {
    "de": "EUR",
    "at": "EUR",
    "fr": "EUR",
    "it": "EUR",
    "es": "EUR",
    "uk": "GBP",
    "us": "USD",
    "ch": "CHF",
    "pl": "PLN",
}


def _currency_for_marketplace(marketplace: str) -> str:
    return _MARKET_CURRENCY.get((marketplace or "").lower(), "EUR")


def resolve_ebay_account_chat_id(
    requester_id: int, config: Config
) -> tuple[int | None, str]:
    """Чий eBay-токен для снайпу / перевірки лота.

    OAuth зберігається на особистий Telegram id (DM «Мої акаунти»).
    Кнопка «Снайп» часто в групі → effective_chat.id = id групи →
    has_account(група) = False навіть якщо власниця щойно підключила eBay.

    Порядок: хто натиснув → OWNER_CHAT_ID → OWNER_CLIENT_CHAT_ID.
    """
    candidates: list[int] = []
    for raw in (
        requester_id,
        getattr(config, "owner_chat_id", None),
        getattr(config, "owner_client_chat_id", None),
    ):
        if not raw:
            continue
        cid = int(raw)
        if cid not in candidates:
            candidates.append(cid)

    for cid in candidates:
        if accounts_db.account_usable(
            cid, "ebay", config.accounts_encryption_key, config.accounts_db_path
        ):
            return cid, "ok"

    for cid in candidates:
        if accounts_db.has_account(cid, "ebay", config.accounts_db_path):
            return cid, "corrupt"

    return None, "missing"


def _ebay_missing_message() -> str:
    return (
        "Немає робочого eBay-токена для ставки.\n\n"
        "Підключи eBay у <b>особистому чаті</b> з ботом "
        "(«🔐 Мої акаунти» → Підключити eBay) під Telegram id з "
        "<code>OWNER_CHAT_ID</code> <b>або</b> <code>OWNER_CLIENT_CHAT_ID</code> "
        "(оператор + власниця — обидва підходять).\n"
        "Кнопка «Снайп» у групі ставить завдання боту, не відкриває додаток eBay."
    )


def parse_ebay_item_id(text: str) -> str | None:
    from ebay_parser import normalize_ebay_item_id

    text = text.strip()
    if BARE_ITEM_ID_RE.match(text):
        return text
    normalized = normalize_ebay_item_id(text)
    if normalized:
        return normalized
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


async def _schedule_snipe_for_user(
    *,
    chat_id: int,
    config: Config,
    item_id: str,
    max_bid: float,
    marketplace: str,
    currency: str = "EUR",
) -> str:
    """Створює снайп або повертає текст помилки/успіху для reply.

    chat_id — власник eBay-токена (див. resolve_ebay_account_chat_id), не id групи.
    """
    if not accounts_db.account_usable(
        chat_id, "ebay", config.accounts_encryption_key, config.accounts_db_path
    ):
        if accounts_db.has_account(chat_id, "ebay", config.accounts_db_path):
            return (
                "eBay-сесія пошкоджена (ключ/токен не читається). "
                "У «🔐 Мої акаунти» → підключити eBay знову, інакше аукціон "
                "перевірити не вийде."
            )
        return _ebay_missing_message()

    token = await ensure_fresh_token(chat_id, config)
    if token is None:
        return (
            "Не вдалось отримати дійсний токен eBay (протух refresh або мережа "
            "до api.ebay.com). Перепідключи акаунт у «🔐 Мої акаунти»."
        )

    try:
        status = await get_item_status(
            item_id, token, config.ebay_environment, marketplace=marketplace
        )
    except EbayTradingError as exc:
        return f"Не вдалось отримати лот з eBay: {exc}"

    if status.listing_status != "Active":
        return (
            f"Лот {item_id} має статус «{status.listing_status}» — "
            "не активний, снайп не має сенсу."
        )

    warn = ""
    floor = status.minimum_to_bid
    if floor is None and status.current_price is not None:
        from ebay_trading import bid_increment

        floor = (
            status.current_price
            if status.bid_count <= 0
            else round(status.current_price + bid_increment(status.current_price), 2)
        )
    if floor is not None and max_bid + 1e-9 < floor:
        warn = (
            f"⚠️ Мін. ставка зараз {floor} {status.currency or currency} — "
            f"ліміт {max_bid} {currency} її не перекриває. Снайп усе одно "
            f"записано, але постріл скасується, якщо до кінця не наздоженеш.\n"
        )
    elif status.current_price is not None and max_bid <= status.current_price:
        warn = (
            f"⚠️ Поточна ціна вже {status.current_price} {status.currency} — "
            f"ліміт {max_bid} {currency} її не перекриває.\n"
        )

    snipe_id = snipes_db.create_snipe(
        owner_chat_id=chat_id,
        item_id=item_id,
        max_bid=max_bid,
        item_end_time=status.end_time.isoformat(),
        currency=currency,
        title=status.title or "",
        fire_offset_ms=config.snipe_default_fire_offset_ms,
        marketplace=marketplace,
        db_path=config.snipes_db_path,
    )

    min_line = (
        f"Мін. ставка: {floor} {status.currency or currency}\n"
        if floor is not None
        else ""
    )
    return (
        f"{warn}"
        f"✅ <b>Снайп #{snipe_id} активний</b> — бот стежить і пострілить сам.\n"
        f"Лот: {status.title or item_id}\n"
        f"Поточна: {status.current_price} {status.currency} "
        f"({status.bid_count} ставок)\n"
        f"{min_line}"
        f"Твій макс. ліміт: <b>{max_bid} {currency}</b>\n"
        f"Кінець: {_fmt_end_time(status.end_time)}\n"
        f"Постріл за ~{config.snipe_default_fire_offset_ms / 1000:.0f}с до кінця.\n\n"
        f"У особисті прийде: «вікно пострілу» → «ставку відправлено» → "
        f"виграш/програш.\n"
        f"Список: /snipes · скасувати: /cancel_snipe {snipe_id}"
    )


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
        await update.effective_message.reply_text(
            "Максимальна ставка має бути числом, напр. 145.50"
        )
        return

    currency = context.args[2].upper() if len(context.args) > 2 else _currency_for_marketplace(marketplace)
    requester = update.effective_user.id if update.effective_user else user.chat_id
    owner_id, status = resolve_ebay_account_chat_id(requester, config)
    if owner_id is None:
        await update.effective_message.reply_text(
            _ebay_missing_message(), parse_mode="HTML"
        )
        return
    if status == "corrupt":
        await update.effective_message.reply_text(
            "eBay-сесія пошкоджена. У «🔐 Мої акаунти» → підключити eBay знову."
        )
        return
    text = await _schedule_snipe_for_user(
        chat_id=owner_id,
        config=config,
        item_id=item_id,
        max_bid=max_bid,
        marketplace=marketplace,
        currency=currency,
    )
    await update.effective_message.reply_text(text, parse_mode="HTML")


async def _ask_max_bid(message, context, pending: dict, prompt: str | None = None) -> None:
    context.user_data[AWAITING_SNIPE_KEY] = pending
    limit = context.application.bot_data["config"].ebay_sniper_max_bid_limit
    await message.reply_text(prompt or f"Введи максимальну ставку в € (до {limit} €).")


async def snipe_ask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    if not is_bidslammer_configured(config.ebay_sniper_provider) or not config.enable_buy_button:
        return
    match = SNIPE_ASK_RE.match(query.data or "")
    if not match:
        await query.message.reply_text("Не вдалося розпізнати лот.")
        return
    from ebay_parser import normalize_ebay_item_id
    item_id = normalize_ebay_item_id(match.group(1)) or match.group(1)
    title_source = (query.message.caption or query.message.text or "").splitlines()
    title = title_source[0].strip() if title_source else item_id
    existing = snipes_db.get_active_provider_snipe(
        item_id, "bidslammer", config.snipes_db_path
    )
    pending = {
        "item_id": item_id,
        "title": title,
        "marketplace": match.group(2),
        "owner_chat_id": user.chat_id,
        "attempts": 0,
    }
    if existing and existing.status == "pending":
        # The first add is still in flight: it is not editable yet.
        await query.message.reply_text(
            "Снайп для цього лота ще створюється. Зачекай хвилину й натисни ще раз."
        )
        return
    if existing:
        pending["edit_snipe_id"] = existing.id
        pending["previous_bid"] = str(existing.max_bid)
        await _ask_max_bid(
            query.message, context, pending,
            f"Для цього лота вже є снайп з max {existing.max_bid:.2f} €. "
            f"Введи нову максимальну ставку (до {config.ebay_sniper_max_bid_limit} €).",
        )
    else:
        await _ask_max_bid(query.message, context, pending)


async def snipe_amount_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data.get(AWAITING_SNIPE_KEY)
    if not pending:
        return
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    try:
        bid = parse_max_bid(update.effective_message.text or "", config.ebay_sniper_max_bid_limit)
    except ValueError as exc:
        pending["attempts"] = int(pending.get("attempts", 0)) + 1
        if pending["attempts"] >= MAX_BID_ATTEMPTS:
            context.user_data.pop(AWAITING_SNIPE_KEY, None)
            await update.effective_message.reply_text(
                f"{exc} Спроби завершилися, введення снайпу скасовано."
            )
        else:
            await update.effective_message.reply_text(
                f"{exc} Спробуй ще раз ({MAX_BID_ATTEMPTS - pending['attempts']} спроби)."
            )
        return
    pending["max_bid"] = bid
    context.user_data[AWAITING_SNIPE_KEY] = pending
    title = escape(pending.get("title") or pending["item_id"])
    edit_label = "Змінити max bid" if pending.get("edit_snipe_id") else "Поставити"
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton(text="✅ Так", callback_data="snipe:confirm:yes"),
        InlineKeyboardButton(text="❌ Ні", callback_data="snipe:confirm:no"),
    ]])
    await update.effective_message.reply_text(
        f"Снайп: {title}, max {bid:.2f} €. {edit_label}?", reply_markup=keyboard
    )


async def snipe_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    pending = context.user_data.get(AWAITING_SNIPE_KEY)
    if not pending or "max_bid" not in pending:
        await query.message.reply_text("Сесія введення ставки завершилась. Натисни «🎯 Снайпити» ще раз.")
        return
    if (query.data or "").endswith(":no"):
        context.user_data.pop(AWAITING_SNIPE_KEY, None)
        await query.message.reply_text("Снайп скасовано.")
        return
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    from snipe import bidslammer_adapter as adapter
    from snipe_connect import resolve_user_bidslammer_api_key

    user_api_key = resolve_user_bidslammer_api_key(user.chat_id, config)
    api_kwargs = {"api_key": user_api_key} if user_api_key else {}
    bid = pending["max_bid"]
    edit_id = pending.get("edit_snipe_id")
    if edit_id:
        previous = pending.get("previous_bid")
        try:
            result = await asyncio.to_thread(
                adapter.edit, pending["item_id"], bid,
                _bidslammer_delay_seconds(config),
                Decimal(previous) if previous is not None else None,
                **api_kwargs,
            )
        except ValueError as exc:  # rejected locally, nothing was deleted
            context.user_data.pop(AWAITING_SNIPE_KEY, None)
            await query.message.reply_text(f"Зміну не виконано: {exc}. Старий снайп не чіпали.")
            return
        title = escape(pending["title"])
        if result.state == adapter.EDIT_UPDATED:
            snipes_db.update_provider_bid(edit_id, bid, "bidslammer", config.snipes_db_path)
            reply = f"Max bid змінено: {title}, {bid:.2f} €."
        elif result.state in (adapter.EDIT_UNCHANGED, adapter.EDIT_RESTORED):
            # DB keeps the old max_bid: it matches what is live at BidSlammer.
            reply = (
                f"Нову ставку не прийнято, лишився старий снайп "
                f"({title}, max {float(previous or 0):.2f} €). "
                + _provider_error_message(result.error_code, result.message)
            )
        elif result.state == adapter.EDIT_LOST:
            snipes_db.set_provider_result(
                edit_id, "error", result.status, "SnipeLost",
                "bidslammer", config.snipes_db_path,
            )
            reply = (
                f"⚠️ Снайп для {title} зараз НЕ активний: стару ставку видалено, "
                "а нову BidSlammer не прийняв. Постав снайп заново."
            )
        else:  # EDIT_UNKNOWN: do not guess, step 2 (reconcile) will settle it
            reply = (
                f"⚠️ Не вдалося підтвердити стан снайпу для {title}. "
                "Перевір Dashboard BidSlammer, перш ніж покладатися на нього."
            )
    else:
        offset_ms = config.snipe_default_fire_offset_ms
        snipe_id, existing = snipes_db.create_provider_pending(
            int(pending["owner_chat_id"]), pending["item_id"], pending["title"],
            bid, offset_ms, pending["marketplace"], "bidslammer", config.snipes_db_path,
        )
        if existing:
            context.user_data.pop(AWAITING_SNIPE_KEY, None)
            await query.message.reply_text(
                f"Для цього лота вже є снайп max {existing.max_bid:.2f} €. "
                "Відкрий /snipes, щоб змінити max bid."
            )
            return
        delay = _bidslammer_delay_seconds(config)
        result = await asyncio.to_thread(
            _add_and_record, snipe_id, pending["item_id"], bid, delay, config.snipes_db_path,
            user_api_key,
        )
        if result.ok:
            reply = (
                f"Снайп поставлено: {escape(pending['title'])}, max {bid:.2f} €. "
                f"BidSlammer підтвердив ставку. Lead time: {delay} с."
            )
        else:
            reply = _provider_error_message(result.error_code, result.message)
    context.user_data.pop(AWAITING_SNIPE_KEY, None)
    await query.message.reply_text(reply)


def _bidslammer_delay_seconds(config: Config) -> int:
    """BidSlammer API only permits lead time 1..15 seconds."""
    return min(15, max(1, int(config.snipe_default_fire_offset_ms // 1000)))


def _add_and_record(
    snipe_id: int, item_id: str, bid: Decimal, delay: int, db_path: str,
    api_key: str | None = None,
):
    """Run adapter.add and always leave the pending row in a final state.

    Any exception from the adapter becomes an ``error`` row, so a 'pending'
    row can never block the lot. ``expected_status='pending'`` keeps a
    cancellation that happened meanwhile from being overwritten.
    """
    from snipe import bidslammer_adapter as adapter

    try:
        api_kwargs = {"api_key": api_key} if api_key else {}
        result = adapter.add(item_id, bid, delay, **api_kwargs)
    except Exception as exc:  # noqa: BLE001 - must never leave a pending row
        # Log only the exception type: its text may contain request details.
        logger.error("BidSlammer add crashed item=%s snipe=%s type=%s",
                     item_id, snipe_id, type(exc).__name__)
        result = adapter.SnipeResult(False, "error", "ProviderRejected", "")
    if result.ok:
        snipes_db.set_provider_result(
            snipe_id, "scheduled", result.status, "", "bidslammer",
            db_path, expected_status="pending",
        )
    else:
        snipes_db.set_provider_result(
            snipe_id, "error", result.status, result.error_code or "ProviderRejected",
            "bidslammer", db_path, expected_status="pending",
        )
    return result


def _provider_error_message(code: str | None, detail: str = "") -> str:
    if code == "AuthFailed":
        return "BidSlammer відхилив API-ключ. Відкрий Preferences → API і перевір Power Pack та ключ."
    if code == "Network":
        return "BidSlammer тимчасово недоступний. Ставку не створено — спробуй ще раз."
    if code == "BidTooLow":
        return "BidSlammer відхилив ставку: вона нижча за мінімально допустиму."
    if code == "ItemEnded":
        return "BidSlammer повідомив, що аукціон уже завершився."
    if code == "RateLimited":
        return "BidSlammer тимчасово обмежив API. Ставку не створено."
    suffix = f" Деталі: {escape(detail)}" if detail else ""
    return "BidSlammer не підтвердив створення ставки. Перевір /snipes або Dashboard." + suffix


async def snipe_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    raw_id = (query.data or "").rsplit(":", 1)[-1]
    snipe = next((s for s in snipes_db.get_provider_snipes_for_owner(user.chat_id, "bidslammer", config.snipes_db_path) if str(s.id) == raw_id), None)
    if not snipe:
        await query.message.reply_text("Активний снайп не знайдено.")
        return
    if snipe.status != "scheduled":
        await query.message.reply_text("Снайп ще створюється. Змінити max bid можна, коли він стане активним.")
        return
    await _ask_max_bid(query.message, context, {
        "item_id": snipe.item_id, "title": snipe.title or snipe.item_id,
        "marketplace": snipe.marketplace, "owner_chat_id": user.chat_id,
        "edit_snipe_id": snipe.id, "previous_bid": str(snipe.max_bid),
        "attempts": 0,
    }, f"Введи новий max bid для {snipe.title or snipe.item_id} (до {config.ebay_sniper_max_bid_limit} €).")


async def snipe_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    raw_id = (query.data or "").rsplit(":", 1)[-1]
    snipe = next((s for s in snipes_db.get_provider_snipes_for_owner(user.chat_id, "bidslammer", config.snipes_db_path) if str(s.id) == raw_id), None)
    if not snipe:
        await query.message.reply_text("Активний снайп не знайдено.")
        return
    from snipe import bidslammer_adapter as adapter
    from snipe_connect import resolve_user_bidslammer_api_key

    user_api_key = resolve_user_bidslammer_api_key(user.chat_id, config)
    api_kwargs = {"api_key": user_api_key} if user_api_key else {}
    result = await asyncio.to_thread(adapter.remove, snipe.item_id, **api_kwargs)
    if result.ok:
        snipes_db.cancel_provider_snipe(snipe.id, user.chat_id, "bidslammer", config.snipes_db_path)
        await query.message.reply_text(f"Снайп {snipe.item_id} скасовано.")
    else:
        await query.message.reply_text(_provider_error_message(result.error_code, result.message))


async def snipes_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    snipes = snipes_db.get_provider_snipes_for_owner(user.chat_id, "bidslammer", config.snipes_db_path)
    stale = snipes_db.get_stale_provider_snipes("bidslammer", user.chat_id, config.snipes_db_path)
    if not snipes and not stale:
        await update.effective_message.reply_text("Немає активних снайпів BidSlammer.")
        return
    rows = []
    lines = []
    for snipe in snipes:
        label = snipe.title or snipe.item_id
        if snipe.status == "pending":
            # No buttons while the first add is in flight (edit/cancel would race it).
            lines.append(f"⏳ {label} · max {snipe.max_bid:.2f} € · ще створюється")
            continue
        lines.append(f"🎯 {label} · max {snipe.max_bid:.2f} €")
        rows.append([
            InlineKeyboardButton("Змінити max bid", callback_data=f"snipe:edit:{snipe.id}"),
            InlineKeyboardButton("Скасувати", callback_data=f"snipe:cancel:{snipe.id}"),
        ])
    for snipe in stale:
        lines.append(
            f"⚠️ {snipe.title or snipe.item_id} · max {snipe.max_bid:.2f} € · "
            "стан невідомий (після збою бот не підтвердив ставку). "
            "Бот перевірить у BidSlammer сам; можеш й своє перевірити у Dashboard."
        )
    await update.effective_message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
    )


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
    config = application.bot_data["config"]
    if not is_bidslammer_configured(config.ebay_sniper_provider) or not config.enable_buy_button:
        return
    snipes_db.init_db(config.snipes_db_path)
    # Nothing can be in flight right after start, so any leftover 'pending'
    # row is from a crash and must not keep blocking its lot.
    stale = snipes_db.fail_pending("bidslammer", config.snipes_db_path)
    if stale:
        logger.warning("Marked %s stale BidSlammer pending snipe(s) as error", stale)
    application.add_handler(CommandHandler("snipes", snipes_list_command))
    application.add_handler(CallbackQueryHandler(snipe_ask_callback, pattern=r"^snipe:ask:"))
    application.add_handler(CallbackQueryHandler(snipe_confirm_callback, pattern=r"^snipe:confirm:"))
    application.add_handler(CallbackQueryHandler(snipe_edit_callback, pattern=r"^snipe:edit:"))
    application.add_handler(CallbackQueryHandler(snipe_cancel_callback, pattern=r"^snipe:cancel:"))
