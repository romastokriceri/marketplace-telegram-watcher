import asyncio
import json
import logging
import re
import sqlite3
from urllib.parse import parse_qs, urlparse

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import access
from config import Config, load_config
from db import Watch, clone_watches, create_watch, delete_watch, get_tags, get_watches, set_active

logger = logging.getLogger(__name__)

VINTED_LINK_RE = re.compile(r"vinted\.[\w.]+/catalog", re.IGNORECASE)
EBAY_LINK_RE = re.compile(r"ebay\.[\w.]+/sch", re.IGNORECASE)
KLEINANZEIGEN_LINK_RE = re.compile(r"kleinanzeigen\.de/s-", re.IGNORECASE)

VINTED_HOST_TO_DOMAIN = {
    "vinted.de": "de",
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
MENU_ADMIN = "👥 Користувачі"

ADMIN_ROLES = ("owner", "owner_client")

# context.user_data keys:
#   "pending_watch": {"platform": str, "params": dict, "url": str}
#   "awaiting": "link" | "ebay_keyword" | "new_tag" | None


def main_menu_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [[MENU_NEW_SEARCH, MENU_MY_WATCHES]]
    if is_admin:
        rows.append([MENU_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


# ---------- access gate ----------

async def _get_active_user(chat_id: int, config: Config) -> access.AccessUser | None:
    user = access.get_user(chat_id, config.access_db_path)
    if user is None or not user.active:
        return None
    return user


async def _require_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> access.AccessUser | None:
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    user = await _get_active_user(chat_id, config)
    if user is None:
        await update.effective_message.reply_text(
            "🔒 Немає доступу. Попроси код запрошення у власника бота."
        )
        return None
    return user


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
    return (
        f"{icon} <b>{platform.capitalize()}</b>\n"
        f"🔑 Ключові слова: {keywords or '—'}\n"
        f"💶 Ціна: {_price_range_str(params)}"
    )


def format_watch_line(watch: Watch) -> str:
    icon = PLATFORM_ICONS.get(watch.platform, "🔎")
    status = "▶️" if watch.active else "⏸"
    try:
        params = json.loads(watch.params_json)
    except json.JSONDecodeError:
        params = {}
    keywords = " ".join(params.get("keywords", []))
    return f"{status} {icon} {keywords} · {_price_range_str(params)}"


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


# ---------- /start і access ----------

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    username = update.effective_user.username or update.effective_user.first_name or ""

    context.user_data["awaiting"] = None
    context.user_data.pop("pending_watch", None)

    user = await _get_active_user(chat_id, config)
    if user is not None:
        await update.effective_message.reply_text(
            "З поверненням! Обери дію знизу 👇",
            reply_markup=main_menu_keyboard(user.role in ADMIN_ROLES),
        )
        return

    code = context.args[0] if context.args else None
    if not code:
        await update.effective_message.reply_text(
            "🔒 Немає доступу. Попроси код запрошення у власника бота\n"
            "(4-значний код або посилання з кодом)."
        )
        return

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


# ---------- текстові повідомлення ----------

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return

    text = (update.effective_message.text or "").strip()

    if text == MENU_NEW_SEARCH:
        context.user_data["awaiting"] = "link"
        await update.effective_message.reply_text("Встав посилання на пошук Vinted або eBay.")
        return

    if text == MENU_MY_WATCHES:
        await show_my_watches(update, context, user)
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


# ---------- застосунок ----------

def build_application(config: Config) -> Application:
    application = Application.builder().token(config.telegram_bot_token).build()
    application.bot_data["config"] = config

    # сідимо owner / owner_client з .env при кожному старті
    access.ensure_seed_user(config.owner_chat_id, "owner", "owner", config.access_db_path)
    access.ensure_seed_user(config.owner_client_chat_id, "owner_client", "owner_client", config.access_db_path)

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", start_command))
    application.add_handler(CommandHandler("list", list_command))
    application.add_handler(CommandHandler("pause", pause_command))
    application.add_handler(CommandHandler("resume", resume_command))
    application.add_handler(CommandHandler("pause_tag", pause_tag_command))
    application.add_handler(CommandHandler("remove", remove_command))
    application.add_handler(CommandHandler("stats", stats_command))

    application.add_handler(CallbackQueryHandler(tag_callback, pattern=r"^newwatch:"))
    application.add_handler(CallbackQueryHandler(tag_pauseall_callback, pattern=r"^tag:pauseall:"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin:"))
    application.add_handler(CallbackQueryHandler(watch_action_callback, pattern=r"^watch:"))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    return application


async def run_bot() -> None:
    """Async entrypoint — сумісний з asyncio.gather в run.py (без run_polling())."""
    config = load_config()
    application = build_application(config)

    await application.initialize()
    await application.start()
    await application.updater.start_polling()
    logger.info("Telegram bot polling started")
    try:
        await asyncio.Event().wait()
    finally:
        await application.updater.stop()
        await application.stop()
        await application.shutdown()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()