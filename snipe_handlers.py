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

from telegram import ForceReply, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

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


async def snipe_ask_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «Снайп» під аукціоном → питає макс. ставку."""
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return

    data = query.data or ""
    match = SNIPE_ASK_RE.match(data)
    if not match:
        await query.message.reply_text("Невідома кнопка снайпу.")
        return

    item_id, marketplace = match.group(1), match.group(2)
    # Старі пости: callback ще з v1|…|0 — нормалізуємо для Trading API
    from ebay_parser import normalize_ebay_item_id

    item_id = normalize_ebay_item_id(item_id) or item_id
    config: Config = context.application.bot_data["config"]
    requester = update.effective_user.id if update.effective_user else user.chat_id
    owner_id, status = resolve_ebay_account_chat_id(requester, config)
    if owner_id is None:
        await query.message.reply_text(_ebay_missing_message(), parse_mode="HTML")
        return
    if status == "corrupt":
        await query.message.reply_text(
            "eBay-сесія пошкоджена. У «🔐 Мої акаунти» → підключити eBay знову."
        )
        return

    context.user_data[AWAITING_SNIPE_KEY] = {
        "item_id": item_id,
        "marketplace": marketplace,
        "currency": _currency_for_marketplace(marketplace),
        "owner_chat_id": owner_id,
    }
    cur = context.user_data[AWAITING_SNIPE_KEY]["currency"]

    # Підтягнути живий стан лоту → мін.ставка + пропозиції
    status_lines = ""
    placeholder = "45.50"
    try:
        from ebay_token import ensure_fresh_token
        from ebay_trading import get_item_status
        from ebay_parser import suggest_auction_max_bids

        token = await ensure_fresh_token(owner_id, config)
        if token:
            st = await get_item_status(
                item_id, token, config.ebay_environment, marketplace=marketplace
            )
            floor = st.minimum_to_bid
            if floor is None and st.current_price is not None:
                from ebay_trading import bid_increment

                floor = (
                    st.current_price
                    if st.bid_count <= 0
                    else round(st.current_price + bid_increment(st.current_price), 2)
                )
            sug = suggest_auction_max_bids(
                current_price=st.current_price,
                minimum_to_bid=floor,
                currency=st.currency or cur,
            )
            if sug:
                placeholder = f"{sug[0]:g}"
            status_lines = (
                f"Зараз: <b>{st.current_price} {st.currency}</b> "
                f"({st.bid_count} ставок)\n"
                f"Мін. ставка: <b>{floor} {st.currency or cur}</b>\n"
                f"Кінець: {_fmt_end_time(st.end_time)}\n"
            )
            if sug:
                status_lines += (
                    "Пропозиції макс.ліміту: "
                    + " · ".join(f"<code>{v:g}</code>" for v in sug)
                    + f" {st.currency or cur}\n"
                )
            if st.currency:
                context.user_data[AWAITING_SNIPE_KEY]["currency"] = st.currency
                cur = st.currency
    except Exception:
        logger.debug("snipe_ask live status failed", exc_info=True)

    await query.message.reply_text(
        f"Яку <b>максимальну</b> суму ставимо на "
        f"<code>{item_id}</code> ({marketplace.upper()}, {cur})?\n\n"
        f"{status_lines}"
        f"Це стеля proxy-ставки: eBay візьме лише стільки, скільки треба ≤ ліміту.\n"
        f"У кінці лоту в особисті прийде статус пострілу / виграш / програш.\n\n"
        f"Напиши лише число, напр. <code>{placeholder}</code>",
        parse_mode="HTML",
        reply_markup=ForceReply(
            selective=True, input_field_placeholder=placeholder
        ),
    )


async def snipe_amount_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data.get(AWAITING_SNIPE_KEY)
    if not pending:
        return

    # Щоб group=0 handle_text не з’їв число як «лінк»
    context.user_data["_snipe_text_consumed"] = True

    user = await _require_access(update, context)
    if user is None:
        return

    raw = (update.effective_message.text or "").strip().replace(",", ".")
    try:
        max_bid = float(raw)
    except ValueError:
        await update.effective_message.reply_text(
            "Потрібне число, напр. 45.50 — або скасуй командою /start."
        )
        return

    context.user_data.pop(AWAITING_SNIPE_KEY, None)
    config: Config = context.application.bot_data["config"]
    requester = update.effective_user.id if update.effective_user else user.chat_id
    owner_id = pending.get("owner_chat_id")
    if not owner_id:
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
        chat_id=int(owner_id),
        config=config,
        item_id=pending["item_id"],
        max_bid=max_bid,
        marketplace=pending.get("marketplace") or DEFAULT_MARKETPLACE,
        currency=pending.get("currency") or "EUR",
    )
    await update.effective_message.reply_text(text, parse_mode="HTML")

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
    application.add_handler(
        CallbackQueryHandler(snipe_ask_callback, pattern=r"^snipe:ask:")
    )
    # group=-1 раніше за звичайний handle_text: якщо чекаємо суму снайпу — з’їдаємо
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, snipe_amount_reply),
        group=-1,
    )
