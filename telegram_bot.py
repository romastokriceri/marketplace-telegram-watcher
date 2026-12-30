import mac_test
import asyncio
import html
import json
import logging
import re
import sqlite3
import group_topics
from urllib.parse import parse_qs, urlparse

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import access
import night_mode
import ai_filter_prefs
import accounts_db
import sessions_db
import vinted_accounts_db
import vinted_accounts_ui
import vinted_actor
import vinted_extractors
from config import Config, load_config
from db import (
    Watch,
    clone_watches,
    create_watch,
    delete_watch,
    get_tags,
    get_watches,
    set_active,
    set_require_pets_allowed,
)
from ebay_oauth import build_authorize_url, ebay_connect_problem, oauth_config_problem, oauth_origin_problem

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
    "vinted.es": "es",
    "www.vinted.es": "es",
    "vinted.it": "it",
    "www.vinted.it": "it",
    "vinted.pl": "pl",
    "www.vinted.pl": "pl",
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
    "ebay.es": "es",
    "www.ebay.es": "es",
    "ebay.it": "it",
    "www.ebay.it": "it",
    "ebay.pl": "pl",
    "www.ebay.pl": "pl",
}

MENU_NEW_SEARCH = "🔎 Новий пошук"
MENU_MY_WATCHES = "📋 Мої підписки"
MENU_ACCOUNTS = "🔐 Мої акаунти"
MENU_AI_FILTER = "🤖 AI-фільтр"
MENU_ADMIN = "👥 Користувачі"
MENU_NIGHT_MODE = "🌙 Нічний режим"

ADMIN_ROLES = ("owner", "owner_client")

VINTED_CONSENT_TEXT = (
    "⚠️ <b>Vinted — вхід через Mac оператора</b>\n\n"
    "Ви вводите email і пароль від Vinted у формі Connect. Сервер тимчасово "
    "(до успішного входу, максимум 24 год) зберігає їх зашифровано, щоб можна було "
    "повторити вхід. Сам вхід і сесія живуть у браузері Chrome на Mac оператора, "
    "у збереженому профілі. Тому оператор технічно може діяти від вашого імені "
    "на Vinted. Це суперечить ToS Vinted.\n\n"
    "Оплата виконується лише після вашого підтвердження в Telegram.\n\n"
    "Щоб вхід спрацював, Mac оператора має бути ввімкнений.\n\n"
    "Якщо раніше були невдалі спроби — спочатку "
    "<b>♻️ Почати Vinted з нуля</b> (або Відключити всі).\n\n"
    "Важливо: Connect робіть з того Telegram-акаунта, чий id стоїть у "
    "<code>OWNER_CHAT_ID</code> на сервері — інакше «Придбати» не знайде сесію."
)

ACCOUNTS_MENU_TEXT = (
    "🔐 <b>Мої акаунти</b>\n\n"
    "<b>eBay</b> — OAuth: увійти на eBay → токен у боті. "
    "Новий акаунт створюй на <code>ebay.de</code> / <code>ebay.pl</code> тощо "
    "у звичайному браузері, потім сюди лише «Підключити eBay». "
    "Снайп бере токен з <code>OWNER_CHAT_ID</code> або "
    "<code>OWNER_CLIENT_CHAT_ID</code> (ти + власниця).\n\n"
    "<b>Vinted</b> — вхід виконує Mac оператора (Connect: email і пароль). "
    "Реєстрація — на сайті Vinted у браузері, потім Connect → Увійти. "
    "«Придбати» / снайп-сесія: <code>OWNER_CHAT_ID</code> / "
    "<code>OWNER_CLIENT_CHAT_ID</code> / <code>VINTED_BUYER_CHAT_ID</code>."
)


def _vinted_proxy_status_line() -> str:
    try:
        from vinted_proxy_pool import get_pool, preferred_proxy_url

        st = get_pool().status()
        pref = preferred_proxy_url()
        role = st.get("mac_role") or "backup"
        if pref:
            mark = "🟢" if st.get("preferred_alive") else "🔴"
            return (
                f"\n\n<b>Vinted proxy</b>: Mac {mark} ({role}) · "
                f"pool {st.get('ready', 0)}/{st.get('total', 0)}"
            )
        return (
            f"\n\n<b>Vinted proxy</b>: немає VINTED_HTTP_PROXY · "
            f"pool {st.get('ready', 0)}/{st.get('total', 0)}"
        )
    except Exception as exc:
        return f"\n\n<b>Vinted proxy</b>: ? ({html.escape(str(exc)[:80])})"


def _oauth_origin_status_line(config: Config) -> str:
    """eBay callback і Vinted Connect — той самий origin/тунель."""
    problem = oauth_origin_problem(config)
    port = getattr(config, "oauth_callback_port", 8443)
    if problem:
        return f"\n\n<b>OAuth origin</b>: 🔴 :{port} (eBay/Vinted Connect впадуть)"
    return f"\n\n<b>OAuth origin</b>: 🟢 :{port} (потрібен ще Cloudflare Tunnel)"


def accounts_menu_text(config: Config | None = None) -> str:
    text = ACCOUNTS_MENU_TEXT + _vinted_proxy_status_line()
    if config is not None:
        text += _oauth_origin_status_line(config)
    return text

# context.user_data keys:
#   "pending_watch": {"platform": str, "params": dict, "url": str}
#   "awaiting": "link" | "ebay_keyword" | "new_tag" | None


def main_menu_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [
        [MENU_NEW_SEARCH, MENU_MY_WATCHES],
        [MENU_ACCOUNTS, MENU_AI_FILTER],
    ]
    if is_admin:
        rows.append([MENU_ADMIN])
        rows.append([MENU_NIGHT_MODE])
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

    keywords/price_min/price_max тут — лише для показу короткого підсумку
    користувачу (watch_summary_text). Реальний запит планувальника має йти
    по ПОВНОМУ оригінальному посиланню (з районом, кімнатами, площею тощо,
    яких цей парсер не розбирає) — тому кладемо сирий url прямо в params.

    09.09.2026: раніше url зберігався ОКРЕМИМ полем watch.url у БД, але
    scheduler.py бере запит виключно з watch.params_json і ніколи не читав
    watch.url — тому реальний HTTP-запит ішов по урізаному
    keywords+price_min+price_max (build_search_url), без категорії,
    локації й фільтрів користувача, і Kleinanzeigen повертав 0 оголошень
    (бо "keyword" сприймався буквально, а не як фільтр). Тепер params["url"]
    саме той ключ, який KleinanzeigenParser.fetch() перевіряє першим і
    використовує напряму, якщо він є.
    """
    parsed = urlparse(url)
    path = parsed.path

    params: dict = {"url": url}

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


def ai_filter_tags_keyboard(
    chat_id: int, tags: list[str], db_path: str
) -> InlineKeyboardMarkup:
    rows = []
    for tag in tags:
        enabled = ai_filter_prefs.is_tag_enabled(chat_id, tag, db_path)
        icon = "✅" if enabled else "🚫"
        safe_tag = tag.replace(":", "∶")
        rows.append(
            [InlineKeyboardButton(f"{icon} {tag}", callback_data=f"aifiltertag:toggle:{safe_tag}")]
        )
    rows.append(
        [InlineKeyboardButton("🚫 Вимкнути на все одразу", callback_data="aifiltertag:all:off")]
    )
    rows.append(
        [InlineKeyboardButton("✅ Увімкнути на все одразу", callback_data="aifiltertag:all:on")]
    )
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
    """eBay — OAuth; Vinted — Connect-портал + ops file import."""
    rows = []
    ebay_ok = accounts_db.account_usable(
        chat_id, "ebay", config.accounts_encryption_key, config.accounts_db_path
    )
    ebay_row = accounts_db.has_account(chat_id, "ebay", config.accounts_db_path)
    if ebay_ok:
        rows.append(
            [InlineKeyboardButton("✅ eBay підключено", callback_data="account:noop")]
        )
        rows.append(
            [InlineKeyboardButton("🗑 Відключити eBay", callback_data="account:unlink:ebay")]
        )
    elif ebay_row:
        rows.append(
            [
                InlineKeyboardButton(
                    "⚠️ eBay: сесія пошкоджена — підключити знову",
                    callback_data="account:ebay:reauth",
                )
            ]
        )
        rows.append(
            [InlineKeyboardButton("🗑 Відключити eBay", callback_data="account:unlink:ebay")]
        )
    else:
        problem = ebay_connect_problem(config)
        if problem:
            rows.append(
                [
                    InlineKeyboardButton(
                        "⚠️ eBay: помилка налаштування",
                        callback_data="account:ebay:setup",
                    )
                ]
            )
        else:
            auth_url = build_authorize_url(chat_id, config)
            rows.append([InlineKeyboardButton("➕ Підключити eBay", url=auth_url)])

    import snipe_connect

    bs_ok = accounts_db.account_usable(
        chat_id,
        snipe_connect.PLATFORM_BIDSLAMMER,
        config.accounts_encryption_key,
        config.accounts_db_path,
    )
    bs_problem = snipe_connect.connect_config_problem(config)
    if bs_ok:
        rows.append(
            [InlineKeyboardButton("✅ BidSlammer підключено", callback_data="account:noop")]
        )
        if not bs_problem:
            bs_url = snipe_connect.build_snipe_connect_url(chat_id, config)
            rows.append(
                [InlineKeyboardButton("🔄 Оновити BidSlammer API", url=bs_url)]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "🗑 Відключити BidSlammer", callback_data="account:unlink:bidslammer"
                )
            ]
        )
    elif not bs_problem:
        bs_url = snipe_connect.build_snipe_connect_url(chat_id, config)
        rows.append(
            [InlineKeyboardButton("🎯 Підключити BidSlammer (API)", url=bs_url)]
        )

    import os as _os
    from vinted_connect import mint_token as _mint_connect_token

    if _os.getenv("CHECKOUT_MODE", "").strip().lower() == "local_playwright" and not bs_problem:
        _base = config.oauth_callback_base_url.strip().rstrip("/")
        _tok = _mint_connect_token(chat_id, config.oauth_state_secret.strip())
        _ebay_agent_url = f"{_base}/ebay/agent/connect?token={_tok}"
        rows.append(
            [InlineKeyboardButton("🛍️ eBay-браузер (покупки)", url=_ebay_agent_url)]
        )

    if chat_id in mac_test.owner_ids():
        rows.append([mac_test.menu_button()])
    vinted = sessions_db.list_sessions(
        chat_id, sessions_db.PLATFORM_VINTED, config.accounts_db_path
    )
    active = [s for s in vinted if s.status == sessions_db.STATUS_ACTIVE]
    awaiting = [s for s in vinted if s.status == sessions_db.STATUS_AWAITING_IMPORT]
    rows.extend(vinted_accounts_ui.account_rows(chat_id, config.accounts_db_path))
    if active:
        domains = ", ".join(s.domain for s in active)
        rows.append(
            [
                InlineKeyboardButton(
                    f"✅ Vinted ({domains})", callback_data="account:noop"
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "➕ Додати ще регіон Vinted",
                    callback_data="account:vinted:consent",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "🔎 Перевірити Vinted-сесії",
                    callback_data="account:vinted:check",
                )
            ]
        )
        if len(active) == 1:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗑 Відключити Vinted ({active[0].domain})",
                        callback_data="account:unlink:vinted",
                    )
                ]
            )
        else:
            for s in active:
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"🗑 Vinted {s.domain}",
                            callback_data=f"account:unlink:vinted:{s.domain}",
                        )
                    ]
                )
            rows.append(
                [
                    InlineKeyboardButton(
                        "🗑 Відключити всі Vinted",
                        callback_data="account:unlink:vinted",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "♻️ Почати Vinted з нуля",
                    callback_data="account:vinted:reset",
                )
            ]
        )
    if awaiting and not active:
        connect_url = None
        try:
            from vinted_connect import build_connect_url, connect_config_problem

            problem = connect_config_problem(config)
            if not problem:
                connect_url = build_connect_url(chat_id, config)
        except Exception:
            connect_url = None
        if connect_url:
            rows.append(
                [
                    InlineKeyboardButton(
                        "🌐 Відкрити Vinted Connect", url=connect_url
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "📥 Імпорт файлу (оператор)",
                    callback_data="account:vinted:import",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "🗑 Скасувати Vinted", callback_data="account:unlink:vinted"
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "♻️ Почати Vinted з нуля",
                    callback_data="account:vinted:reset",
                )
            ]
        )
    elif awaiting and active:
        # Уже є регіони + чекаємо ще один Connect
        connect_url = None
        try:
            from vinted_connect import build_connect_url, connect_config_problem

            if not connect_config_problem(config):
                connect_url = build_connect_url(chat_id, config)
        except Exception:
            connect_url = None
        if connect_url:
            rows.append(
                [
                    InlineKeyboardButton(
                        "🌐 Connect наступний регіон", url=connect_url
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "📥 Імпорт файлу (ще регіон)",
                    callback_data="account:vinted:import",
                )
            ]
        )
    if not active and not awaiting:
        rows.append(
            [
                InlineKeyboardButton(
                    "➕ Підключити Vinted", callback_data="account:vinted:consent"
                )
            ]
        )
    if active:
        rows.append(
            [
                InlineKeyboardButton(
                    "📦 Оплата і доставка",
                    callback_data="account:checkout",
                )
            ]
        )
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
    if context.user_data.get("awaiting_snipe"):
        import snipe_handlers

        await snipe_handlers.snipe_amount_reply(update, context)
        return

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

    if text == MENU_AI_FILTER:
        await show_ai_filter_menu(update, context, user)
        return

    if text == MENU_ADMIN:
        if user.role not in ADMIN_ROLES:
            return
        await update.effective_message.reply_text("Керування користувачами:", reply_markup=admin_menu_keyboard())
        return

    if text == MENU_NIGHT_MODE:
        if user.role not in ADMIN_ROLES:
            return
        enabled = night_mode.toggle()
        await update.effective_message.reply_text(
            "🌙 Нічний режим: "
            + ("увімкнено ✅ — polling спить у задані години." if enabled else "вимкнено ⏩ — polling працює цілодобово.")
        )
        return

    awaiting = context.user_data.get("awaiting")
    if isinstance(awaiting, str) and awaiting.startswith("checkout:"):
        await _handle_checkout_prefs_text(update, context, awaiting)
        return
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

async def _safe_edit_message_text(query, text: str, **kwargs) -> None:
    """edit_message_text часто падає (немає тексту / photo / not modified) —
    тоді шлемо нове повідомлення, щоб UI не сипав ERROR у Better Stack."""
    try:
        await query.edit_message_text(text, **kwargs)
        return
    except BadRequest as exc:
        logger.info("edit_message_text skipped (%s); sending new message", exc)
    except TelegramError:
        logger.exception("edit_message_text failed; sending new message")
    chat = query.message.chat if query.message else None
    if chat is None:
        return
    await query.message.get_bot().send_message(
        chat_id=chat.id,
        text=text,
        message_thread_id=getattr(query.message, "message_thread_id", None),
        **kwargs,
    )


async def show_accounts_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, user: access.AccessUser) -> None:
    config: Config = context.application.bot_data["config"]
    await update.effective_message.reply_text(
        accounts_menu_text(config),
        parse_mode="HTML",
        reply_markup=accounts_menu_keyboard(user.chat_id, config),
    )


async def _edit_accounts_menu(query, chat_id: int, config: Config, text: str) -> None:
    await _safe_edit_message_text(
        query,
        text,
        parse_mode="HTML",
        reply_markup=accounts_menu_keyboard(chat_id, config),
    )


async def account_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None:
        await _safe_edit_message_text(query, "🔒 Немає доступу.")
        return

    data = query.data or ""
    if data == "account:noop":
        return

    if data == "account:ebay:setup":
        problem = ebay_connect_problem(config) or "Невідома помилка OAuth."
        await _safe_edit_message_text(
            query,
            "⚠️ <b>eBay зараз не можна підключити</b>\n\n"
            f"{html.escape(problem)}\n\n"
            "Це налаштування на сервері (оператор). Типові причини:\n"
            "• OAuth-тунель / публічний URL недоступний (Cloudflare 522)\n"
            "• RuName в .env — URL замість назви з кабінету eBay\n"
            "• порожній Client Secret або ключ шифрування\n\n"
            "Після виправлення знову відкрийте «Мої акаунти».",
            parse_mode="HTML",
            reply_markup=accounts_menu_keyboard(chat_id, config),
        )
        return

    if data == "account:ebay:reauth":
        accounts_db.delete_account(chat_id, "ebay", config.accounts_db_path)
        problem = ebay_connect_problem(config)
        if problem:
            await _edit_accounts_menu(
                query,
                chat_id,
                config,
                "Старий eBay-запис стерто, але підключити знову ще не можна:\n"
                f"{html.escape(problem)}\n\n" + accounts_menu_text(config),
            )
            return
        auth_url = build_authorize_url(chat_id, config)
        await _safe_edit_message_text(
            query,
            "Старий eBay-запис стерто (ключ/токен були нечитабельні).\n"
            "Натисніть кнопку нижче і пройдіть логін eBay знову.\n\n"
            + accounts_menu_text(config),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ Підключити eBay", url=auth_url)],
                    [
                        InlineKeyboardButton(
                            "⬅️ До акаунтів",
                            callback_data="account:vinted:consent_no",
                        )
                    ],
                ]
            ),
        )
        return

    if data == "account:unlink:ebay":
        accounts_db.delete_account(chat_id, "ebay", config.accounts_db_path)
        await _edit_accounts_menu(
            query, chat_id, config, "🗑 eBay-акаунт відключено.\n\n" + accounts_menu_text(config)
        )
        return

    if data == "account:unlink:bidslammer":
        accounts_db.delete_account(chat_id, "bidslammer", config.accounts_db_path)
        await _edit_accounts_menu(
            query,
            chat_id,
            config,
            "🗑 BidSlammer API-ключ відключено.\n\n" + accounts_menu_text(config),
        )
        return

    if data == "account:vinted:consent":
        await _safe_edit_message_text(
            query,
            VINTED_CONSENT_TEXT,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Так, погоджуюсь",
                            callback_data="account:vinted:consent_yes",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "Ні", callback_data="account:vinted:consent_no"
                        )
                    ],
                ]
            ),
        )
        return

    if data == "account:vinted:consent_no":
        await _edit_accounts_menu(query, chat_id, config, accounts_menu_text(config))
        return

    if data == "account:vinted:consent_yes":
        sessions_db.record_consent(
            chat_id, sessions_db.PLATFORM_VINTED, config.accounts_db_path
        )
        from vinted_connect import build_connect_url, connect_config_problem

        problem = connect_config_problem(config)
        if problem:
            await _edit_accounts_menu(
                query,
                chat_id,
                config,
                "Згоду записано, але Connect не налаштований: "
                f"<code>{html.escape(problem)}</code>\n"
                "Оператор: <code>OAUTH_CALLBACK_BASE_URL</code> + "
                "<code>python oauth_server.py</code>.\n"
                "Тимчасово: імпорт <code>vinted_session.json</code>.\n\n"
                + accounts_menu_text(config),
            )
            return

        url = build_connect_url(chat_id, config, mode="login")
        await _safe_edit_message_text(
            query,
            "Згоду записано.\n\n"
            "Натисніть <b>Увійти (Connect)</b>: введіть email і пароль уже готового "
            "акаунта Vinted, вхід виконає Mac оператора (він має бути ввімкнений).\n"
            "Новий акаунт створюйте самі на сайті Vinted у браузері, потім знову Connect.\n\n"
            "Посилання ~30 хв.\n\n"
            + accounts_menu_text(config),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🌐 Увійти (Connect)", url=url
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "⬅️ До акаунтів", callback_data="account:vinted:consent_no"
                        )
                    ],
                ]
            ),
        )
        return

    if data == "account:vinted:import":
        try:
            domain = sessions_db.import_storage_state_file(
                chat_id,
                config.accounts_encryption_key,
                path=sessions_db.DEFAULT_SESSION_IMPORT_PATH,
                db_path=config.accounts_db_path,
            )
        except (sessions_db.SessionImportError, ValueError) as exc:
            await _edit_accounts_menu(
                query,
                chat_id,
                config,
                f"Імпорт не вдався: {html.escape(str(exc))}\n\n" + accounts_menu_text(config),
            )
            return
        await _edit_accounts_menu(
            query,
            chat_id,
            config,
            f"✅ Vinted ({html.escape(domain)}) збережено зашифровано. "
            "Видаліть <code>vinted_session.json</code> з диска сервера. "
            "Кнопка «Придбати» готує checkout до Pay (ви клікаєте оплату на сайті).\n\n"
            + accounts_menu_text(config),
        )
        return

    if data.startswith("account:vinted:retry:"):
        short = data.rsplit(":", 1)[-1].strip().lower()
        decision = vinted_accounts_ui.decide_retry(chat_id, short, config.accounts_db_path)
        if decision.kind == "start":
            await _edit_accounts_menu(
                query,
                chat_id,
                config,
                "⏳ Повторюю вхід на Mac. Результат прийде окремим повідомленням.\n\n"
                + accounts_menu_text(config),
            )
            vinted_accounts_ui.spawn(
                context.application.bot_data,
                vinted_accounts_ui.retry_and_report(
                    context.bot,
                    chat_id,
                    decision.host,
                    config=config,
                    reply_markup_factory=lambda cid: accounts_menu_keyboard(cid, config),
                ),
            )
            return
        if decision.kind == "need_connect":
            from vinted_connect import build_connect_url, connect_config_problem

            problem = connect_config_problem(config)
            if problem:
                await _edit_accounts_menu(
                    query,
                    chat_id,
                    config,
                    f"Connect не налаштований: <code>{html.escape(problem)}</code>\n\n"
                    + accounts_menu_text(config),
                )
                return
            url = build_connect_url(chat_id, config, mode="login")
            await _safe_edit_message_text(
                query,
                "Збереженого пароля вже немає (минув термін або вхід не прийняли). "
                "Введіть email і пароль у формі Connect ще раз.\n\n"
                + accounts_menu_text(config),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🌐 Увійти (Connect)", url=url)],
                        [
                            InlineKeyboardButton(
                                "⬅️ До акаунтів", callback_data="account:vinted:consent_no"
                            )
                        ],
                    ]
                ),
            )
            return
        await _edit_accounts_menu(
            query,
            chat_id,
            config,
            html.escape(decision.text) + "\n\n" + accounts_menu_text(config),
        )
        return

    if data == "account:vinted:check":
        await _safe_edit_message_text(
            query, "🔎 Перевіряю Vinted. Результат прийде окремим повідомленням."
        )

        async def _legacy_check(cid: int, domain: str) -> tuple[bool, str]:
            result = await vinted_actor.check_session(
                cid,
                config.accounts_encryption_key,
                config.accounts_db_path,
                domain=domain,
                headless=True,
            )
            return bool(result.ok), str(result.message)

        vinted_accounts_ui.spawn(
            context.application.bot_data,
            vinted_accounts_ui.check_and_report(
                context.bot,
                chat_id,
                config=config,
                reply_markup_factory=lambda cid: accounts_menu_keyboard(cid, config),
                # У режимі Mac стару серверну перевірку не запускаємо: вона б ішла на Vinted
                # з IP сервера зі старими cookies і ловила б антибот.
                legacy_check=(
                    None if vinted_actor.local_checkout_mode_enabled() else _legacy_check
                ),
            ),
        )
        return

    if data == "account:vinted:reset":
        text, markup = vinted_accounts_ui.removal_prompt(
            chat_id, config.accounts_db_path, None, reset=True
        )
        await _safe_edit_message_text(query, text, parse_mode="HTML", reply_markup=markup)
        return

    if data == "account:vinted:reset_do":
        result = await vinted_accounts_ui.remove_accounts(context.bot, chat_id, config)
        await _safe_edit_message_text(
            query,
            "♻️ Усі попередні Vinted-спроби (сесії / очікування імпорту) стерто. "
            + html.escape(vinted_accounts_ui.removal_summary(result))
            + "\n\nДалі — нова згода і свіжий Connect. "
            "У «Мої акаунти» Mac має бути 🟢.\n\n"
            + VINTED_CONSENT_TEXT,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Так, погоджуюсь",
                            callback_data="account:vinted:consent_yes",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "Ні", callback_data="account:vinted:consent_no"
                        )
                    ],
                ]
            ),
        )
        return

    if data.startswith("account:unlink:do:"):
        scope = data.rsplit(":", 1)[-1].strip().lower()
        short = None if scope in ("", "all") else scope
        result = await vinted_accounts_ui.remove_accounts(
            context.bot, chat_id, config, short=short
        )
        what = f"Vinted ({html.escape(short)})" if short else "Усі Vinted-акаунти"
        await _edit_accounts_menu(
            query,
            chat_id,
            config,
            f"🗑 {what} стерто. {html.escape(vinted_accounts_ui.removal_summary(result))}\n\n"
            + accounts_menu_text(config),
        )
        return

    if data.startswith("account:unlink:vinted:"):
        domain = data.rsplit(":", 1)[-1].strip().lower()
        if domain and domain != "vinted":
            text, markup = vinted_accounts_ui.removal_prompt(
                chat_id, config.accounts_db_path, domain
            )
            await _safe_edit_message_text(query, text, parse_mode="HTML", reply_markup=markup)
            return

    if data == "account:unlink:vinted":
        text, markup = vinted_accounts_ui.removal_prompt(
            chat_id, config.accounts_db_path, None
        )
        await _safe_edit_message_text(query, text, parse_mode="HTML", reply_markup=markup)
        return

    if data == "account:checkout" or data.startswith("account:checkout:"):
        await _checkout_prefs_callback(update, context, user)
        return


# ---------- checkout prefs (оплата / доставка) ----------

DOMAIN_FLAGS = {
    "fr": "🇫🇷",
    "de": "🇩🇪",
    "uk": "🇬🇧",
    "us": "🇺🇸",
    "es": "🇪🇸",
    "it": "🇮🇹",
    "pl": "🇵🇱",
}

_CHECKOUT_FIELD_LABELS: dict[str, str] = {
    "recipient_name": "Отримувач",
    "address_line": "Адреса",
    "postal_code": "Індекс",
    "city": "Місто",
    "phone": "Телефон",
    "payment_last4": "Картка",
    "carrier_hint": "Перевізник",
    "pickup_point_id": "ID пункту видачі",
    "pickup_point_hint": "Пункт видачі",
}

_CHECKOUT_FIELD_PROMPTS: dict[str, str] = {
    "recipient_name": "ПІБ отримувача:",
    "address_line": "Адреса (вулиця, будинок, suite):",
    "postal_code": "Поштовий індекс:",
    "city": "Місто:",
    "phone": "Телефон (+33…):",
    "payment_last4": "Останні 4 цифри картки на Vinted:",
    "carrier_hint": "Перевізник (Chronopost, Colissimo, Mondial Relay…):",
    "pickup_point_id": "Точний ID пункту Vinted (обов'язково для Pickup):",
    "pickup_point_hint": (
        "Точний пункт видачі. Формат: ID | повна назва/адреса. "
        "Якщо ID невідомий — введіть повну точну назву/адресу:"
    ),
}


def _active_vinted_domains(chat_id: int, config: Config) -> list[str]:
    return [
        s.domain
        for s in sessions_db.list_sessions(
            chat_id, sessions_db.PLATFORM_VINTED, config.accounts_db_path
        )
        if s.status == sessions_db.STATUS_ACTIVE
        and s.domain
        and s.domain != sessions_db.DOMAIN_PENDING
    ]


def _checkout_regions_text(chat_id: int, config: Config) -> str:
    domains = _active_vinted_domains(chat_id, config)
    if not domains:
        return (
            "📦 <b>Оплата і доставка</b>\n\n"
            "Немає підключених регіонів Vinted.\n"
            "Спочатку: Мої акаунти → Підключити Vinted."
        )
    import checkout_prefs

    lines = [
        "📦 <b>Оплата і доставка</b>\n",
        "Оберіть регіон (лише підключені сесії).",
        "Після вибору бот підтягне дані з акаунта Vinted через Playwright.\n",
    ]
    for d in domains:
        flag = DOMAIN_FLAGS.get(d, "🌍")
        prefs = None
        if config.accounts_encryption_key:
            prefs = checkout_prefs.get_prefs(
                chat_id,
                d,
                config.accounts_encryption_key,
                config.checkout_prefs_db_path,
            )
        status = (
            "заповнено" if prefs and not prefs.is_empty() else "порожньо / підтягнемо"
        )
        lines.append(f"• {flag} <b>{d.upper()}</b> — {status}")
    return "\n".join(lines)


def _checkout_domain_keyboard(chat_id: int, config: Config) -> InlineKeyboardMarkup:
    """Окрема кнопка-карта на кожен підключений регіон."""
    domains = _active_vinted_domains(chat_id, config)
    import checkout_prefs

    rows: list[list[InlineKeyboardButton]] = []
    for d in domains:
        flag = DOMAIN_FLAGS.get(d, "🌍")
        mark = ""
        if config.accounts_encryption_key:
            prefs = checkout_prefs.get_prefs(
                chat_id,
                d,
                config.accounts_encryption_key,
                config.checkout_prefs_db_path,
            )
            if prefs and not prefs.is_empty():
                mark = " ✅"
        rows.append(
            [
                InlineKeyboardButton(
                    f"{flag} {d.upper()}{mark}",
                    callback_data=f"account:checkout:dom:{d}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton("« Мої акаунти", callback_data="account:checkout:back")]
    )
    return InlineKeyboardMarkup(rows)


def _btn_field_label(label: str, value: str, *, max_len: int = 22) -> str:
    v = (value or "").strip()
    if not v:
        return f"{label}: —"
    if len(v) > max_len:
        v = v[: max_len - 1] + "…"
    return f"{label}: {v}"


def _checkout_prefs_keyboard(
    chat_id: int, domain: str, config: Config
) -> InlineKeyboardMarkup:
    import checkout_prefs

    d = domain
    prefs = None
    if config.accounts_encryption_key:
        prefs = checkout_prefs.get_prefs(
            chat_id,
            d,
            config.accounts_encryption_key,
            config.checkout_prefs_db_path,
        )

    def _val(field: str) -> str:
        if prefs is None:
            return ""
        raw = str(getattr(prefs, field, "") or "").strip()
        if field == "payment_last4" and raw:
            return f"****{raw}"
        return raw

    method = (prefs.delivery_method if prefs else "") or ""
    home_mark = "✅ " if method == checkout_prefs.DELIVERY_HOME else ""
    pick_mark = "✅ " if method == checkout_prefs.DELIVERY_PICKUP else ""

    rows = [
        [
            InlineKeyboardButton(
                f"{home_mark}🏠 Home delivery",
                callback_data=f"account:checkout:delivery:{d}:home",
            ),
            InlineKeyboardButton(
                f"{pick_mark}📦 Pickup point",
                callback_data=f"account:checkout:delivery:{d}:pickup",
            ),
        ],
        [
            InlineKeyboardButton(
                _btn_field_label("👤", _val("recipient_name")),
                callback_data=f"account:checkout:edit:{d}:recipient_name",
            )
        ],
        [
            InlineKeyboardButton(
                _btn_field_label("🏠", _val("address_line"), max_len=28),
                callback_data=f"account:checkout:edit:{d}:address_line",
            )
        ],
        [
            InlineKeyboardButton(
                _btn_field_label("📮", _val("postal_code"), max_len=12),
                callback_data=f"account:checkout:edit:{d}:postal_code",
            ),
            InlineKeyboardButton(
                _btn_field_label("🏙", _val("city"), max_len=14),
                callback_data=f"account:checkout:edit:{d}:city",
            ),
        ],
        [
            InlineKeyboardButton(
                _btn_field_label("📞", _val("phone"), max_len=18),
                callback_data=f"account:checkout:edit:{d}:phone",
            ),
            InlineKeyboardButton(
                _btn_field_label("💳", _val("payment_last4"), max_len=10),
                callback_data=f"account:checkout:edit:{d}:payment_last4",
            ),
        ],
        [
            InlineKeyboardButton(
                _btn_field_label("🚚", _val("carrier_hint"), max_len=14),
                callback_data=f"account:checkout:edit:{d}:carrier_hint",
            ),
            InlineKeyboardButton(
                _btn_field_label(
                    "📍",
                    _val("pickup_point_id") or _val("pickup_point_hint"),
                    max_len=14,
                ),
                callback_data=f"account:checkout:edit:{d}:pickup_point_hint",
            ),
        ],
        [
            InlineKeyboardButton(
                "🗑 Очистити поля",
                callback_data=f"account:checkout:clear:{d}",
            )
        ],
        [
            InlineKeyboardButton("« Регіони", callback_data="account:checkout"),
            InlineKeyboardButton("« Акаунти", callback_data="account:checkout:back"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


def _checkout_prefs_text(chat_id: int, domain: str, config: Config) -> str:
    import checkout_prefs

    flag = DOMAIN_FLAGS.get(domain, "🌍")
    prefs = None
    if config.accounts_encryption_key:
        prefs = checkout_prefs.get_prefs(
            chat_id,
            domain,
            config.accounts_encryption_key,
            config.checkout_prefs_db_path,
        )
    flags = checkout_prefs.completeness_flags(prefs)
    has_addr = bool(prefs and (prefs.recipient_name or prefs.address_line))
    has_card = bool(prefs and prefs.payment_last4)
    has_point = bool(
        prefs
        and (
            prefs.delivery_method != checkout_prefs.DELIVERY_PICKUP
            or prefs.pickup_point_id
            or prefs.pickup_point_hint
        )
    )
    badges = (
        f"{'✅' if flags['delivery'] else '⬜'} спосіб · "
        f"{'✅' if has_addr else '⬜'} адреса · "
        f"{'✅' if has_card else '⬜'} картка · "
        f"{'✅' if has_point else '⬜'} пункт"
    )
    summary = checkout_prefs.format_summary(prefs)
    return (
        f"📦 <b>Оплата і доставка · {flag} {html.escape(domain.upper())}</b>\n\n"
        f"{badges}\n\n"
        f"<pre>{html.escape(summary)}</pre>\n\n"
        "Натисніть поле, щоб змінити. Порожнє «—» = треба ввести. Для Pickup "
        "потрібен точний пункт; якщо його не знайдено, Pay буде заблоковано.\n"
        "🔄 підтягує знову з акаунта через Playwright."
    )


async def _sync_checkout_from_vinted(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    domain: str,
    config: Config,
) -> None:
    import checkout_prefs
    from vinted_account_scrape import apply_scrape_to_prefs, scrape_account_prefs

    await _safe_edit_message_text(
        query,
        f"⏳ Підтягую адресу/оплату з Vinted ({domain.upper()})…\n"
        "Це Playwright + сесія; зачекайте ~15–40 с.",
    )
    if not config.accounts_encryption_key:
        await _safe_edit_message_text(
            query,
            "❌ Немає ACCOUNTS_ENCRYPTION_KEY.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("« Регіони", callback_data="account:checkout")]]
            ),
        )
        return

    result = await scrape_account_prefs(
        chat_id,
        domain,
        config.accounts_encryption_key,
        config.accounts_db_path,
        headless=True,
    )
    note = result.message
    if result.ok and result.scraped is not None:
        apply_scrape_to_prefs(
            chat_id,
            domain,
            config.accounts_encryption_key,
            result.scraped,
            db_path=config.checkout_prefs_db_path,
            overwrite=True,
        )
        prefs = checkout_prefs.get_prefs(
            chat_id,
            domain,
            config.accounts_encryption_key,
            config.checkout_prefs_db_path,
        )
        # Do not silently choose Home when Vinted did not expose a saved
        # delivery method. The operator must explicitly choose Home or an
        # exact Pickup point in the bot.

    text = _checkout_prefs_text(chat_id, domain, config)
    if note:
        text = f"{text}\n\n<i>{html.escape(note)}</i>"
    await _safe_edit_message_text(
        query,
        text,
        parse_mode="HTML",
        reply_markup=_checkout_prefs_keyboard(chat_id, domain, config),
    )


async def _checkout_prefs_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user: access.AccessUser,
) -> None:
    import checkout_prefs

    query = update.callback_query
    config: Config = context.application.bot_data["config"]
    chat_id = user.chat_id
    data = query.data or ""

    if data == "account:checkout:back":
        await _edit_accounts_menu(query, chat_id, config, accounts_menu_text(config))
        return

    if data == "account:checkout":
        domains = _active_vinted_domains(chat_id, config)
        kb = (
            _checkout_domain_keyboard(chat_id, config)
            if domains
            else InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "« Мої акаунти",
                            callback_data="account:checkout:back",
                        )
                    ]
                ]
            )
        )
        await _safe_edit_message_text(
            query,
            _checkout_regions_text(chat_id, config),
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    parts = data.split(":")
    if len(parts) >= 4 and parts[2] == "dom":
        domain = parts[3]
        if domain not in _active_vinted_domains(chat_id, config):
            await query.answer("Регіон не підключено", show_alert=True)
            return
        await _sync_checkout_from_vinted(
            query, context, chat_id=chat_id, domain=domain, config=config
        )
        return

    if len(parts) >= 4 and parts[2] == "sync":
        domain = parts[3]
        await _sync_checkout_from_vinted(
            query, context, chat_id=chat_id, domain=domain, config=config
        )
        return

    if len(parts) >= 5 and parts[2] == "delivery":
        domain, method = parts[3], parts[4]
        if not config.accounts_encryption_key:
            await query.answer("Немає ACCOUNTS_ENCRYPTION_KEY", show_alert=True)
            return
        checkout_prefs.upsert_prefs(
            chat_id,
            domain,
            config.accounts_encryption_key,
            delivery_method=method,
            db_path=config.checkout_prefs_db_path,
        )
        await _safe_edit_message_text(
            query,
            _checkout_prefs_text(chat_id, domain, config),
            parse_mode="HTML",
            reply_markup=_checkout_prefs_keyboard(chat_id, domain, config),
        )
        return

    if len(parts) >= 4 and parts[2] == "clear":
        domain = parts[3]
        checkout_prefs.clear_prefs(chat_id, domain, config.checkout_prefs_db_path)
        await _safe_edit_message_text(
            query,
            _checkout_prefs_text(chat_id, domain, config),
            parse_mode="HTML",
            reply_markup=_checkout_prefs_keyboard(chat_id, domain, config),
        )
        return

    if len(parts) >= 5 and parts[2] == "edit":
        domain, field = parts[3], parts[4]
        if field not in _CHECKOUT_FIELD_PROMPTS:
            await query.answer("Невідоме поле", show_alert=True)
            return
        prefs = None
        if config.accounts_encryption_key:
            prefs = checkout_prefs.get_prefs(
                chat_id,
                domain,
                config.accounts_encryption_key,
                config.checkout_prefs_db_path,
            )
        current = checkout_prefs.field_display_value(prefs, field)
        label = _CHECKOUT_FIELD_LABELS.get(field, field)
        context.user_data["awaiting"] = f"checkout:{domain}:{field}"
        await query.message.reply_text(
            f"<b>{html.escape(label)}</b>\n"
            f"{_CHECKOUT_FIELD_PROMPTS[field]}\n\n"
            f"Зараз: <code>{html.escape(current)}</code>\n"
            f"Надішліть нове значення або <code>-</code> щоб очистити.",
            parse_mode="HTML",
        )
        return


async def _handle_checkout_prefs_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    awaiting: str,
) -> None:
    import checkout_prefs

    config: Config = context.application.bot_data["config"]
    parts = awaiting.split(":", 2)
    if len(parts) != 3:
        context.user_data["awaiting"] = None
        return
    _, domain, field = parts
    raw = (update.effective_message.text or "").strip()
    if not config.accounts_encryption_key:
        await update.effective_message.reply_text(
            "❌ ACCOUNTS_ENCRYPTION_KEY не заданий на сервері."
        )
        context.user_data["awaiting"] = None
        return

    kwargs: dict = {}
    if raw in {"-", "—", "skip", "пропустити", "очистити"}:
        kwargs[field] = ""
        if field == "pickup_point_hint":
            kwargs["pickup_point_id"] = ""
    else:
        if field == "payment_last4":
            digits = "".join(c for c in raw if c.isdigit())
            if len(digits) < 4:
                await update.effective_message.reply_text(
                    "Потрібно щонайменше 4 цифри картки."
                )
                return
            kwargs["payment_last4"] = digits
        elif field == "pickup_point_hint":
            # Convenient format: "VINTED_POINT_ID | exact name/address".
            # A plain label is accepted only as a label; checkout still uses
            # strict identity matching and never falls back to nearest.
            if "|" in raw:
                point_id, label = (part.strip() for part in raw.split("|", 1))
                if not point_id or not label:
                    await update.effective_message.reply_text(
                        "Формат: точний ID | точна назва/адреса пункту."
                    )
                    return
                kwargs["pickup_point_id"] = point_id
                kwargs["pickup_point_hint"] = label
            else:
                kwargs["pickup_point_hint"] = raw
        else:
            kwargs[field] = raw

    checkout_prefs.upsert_prefs(
        update.effective_chat.id,
        domain,
        config.accounts_encryption_key,
        db_path=config.checkout_prefs_db_path,
        **kwargs,
    )
    context.user_data["awaiting"] = None
    await update.effective_message.reply_text(
        _checkout_prefs_text(update.effective_chat.id, domain, config),
        parse_mode="HTML",
        reply_markup=_checkout_prefs_keyboard(
            update.effective_chat.id, domain, config
        ),
    )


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

        summary = stats_module.daily_summary(
            db_path=config.stats_db_path,
            dedupe_db_path=config.dedupe_db_path,
            tz_name=config.timezone,
            hide_kleinanzeigen=True,
        )
        await query.edit_message_text(_format_stats_html(summary), parse_mode="HTML")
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


async def vinted_proxies_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Адмін: статус ручного пулу / очікування txt."""
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        await update.effective_message.reply_text("Ця команда доступна лише адмінам.")
        return

    import vinted_proxy_pool as vpp

    args = [a.lower() for a in (context.args or [])]
    if args and args[0] in {"test", "check", "probe"}:
        results = await asyncio.to_thread(vpp.get_pool().test_pool)
        if not results:
            await update.effective_message.reply_text(
                "У пулі немає проксі для перевірки. Додай їх через /vinted_proxies upload."
            )
            return
        lines = [
            f"{'🟢 HTTPS доступний' if row['https_ok'] else '🔴 HTTPS недоступний'}: "
            f"<code>{row['proxy']}</code>"
            for row in results
        ]
        await update.effective_message.reply_text(
            "🌐 <b>Перевірка проксі-пулу</b>\n"
            + "\n".join(lines)
            + "\n\nЦе перевірка HTTPS-тунелю, не гарантія, що Vinted пропустить checkout. "
            "Якщо HTTPS доступний, але checkout повертає Datadome, це окрема відмова Vinted.",
            parse_mode="HTML",
        )
        return

    if args and args[0] in {"refresh", "download", "url"}:
        await update.effective_message.reply_text(
            "Зовнішній URL-список вимкнено. Пул оновлюється лише вручну: "
            "<code>/vinted_proxies upload</code> → надішли .txt з актуальними IP.",
            parse_mode="HTML",
        )
        return

    if args and args[0] in {"clear", "wipe", "reset"}:
        await asyncio.to_thread(vpp.clear_proxy_list)
        st = vpp.get_pool().status()
        await update.effective_message.reply_text(
            "🗑 Старий пул стерто + <b>manual mode</b> "
            "(URL більше не перезапише список при рестарті).\n"
            f"Pool available (not cooling): {st['ready']}/{st['total']}\n\n"
            "Обов’язково зараз:\n"
            "1) <code>/vinted_proxies upload</code>\n"
            "2) надішли .txt з <b>2 новими</b> рядками "
            "<code>IP:PORT:USER:PASS</code>\n"
            "3) <code>/vinted_proxies test</code> → перевір HTTPS для обох IP\n"
            "4) нове Connect\n\n"
            "Старий URL-список повністю вимкнено: при рестарті він не може "
            "перезаписати завантажені IP.",
            parse_mode="HTML",
        )
        return

    if args and args[0] in {"upload", "wait", "file"}:
        context.user_data["awaiting_vinted_proxies"] = True
        await update.effective_message.reply_text(
            "Надішли .txt файл зі списком у форматі host:port:user:pass.\n"
            "Скасувати: /vinted_proxies cancel"
        )
        return

    if args and args[0] == "cancel":
        context.user_data.pop("awaiting_vinted_proxies", None)
        await update.effective_message.reply_text("Очікування файлу скасовано.")
        return

    st = vpp.get_pool().status()
    age = st.get("file_age_hours")
    age_s = f"{age:.1f}h" if isinstance(age, (int, float)) else "—"
    pref = st.get("preferred") or "—"
    pref_s = (
        f"{'🟢' if st.get('preferred_alive') else '🔴'} <code>{pref}</code>"
        if st.get("preferred")
        else "—"
    )
    manual_s = "так (лише upload)" if st.get("manual") else "ні"
    role = st.get("mac_role") or "backup"
    warn = ""
    if st["ready"] == 0:
        warn = (
            "\n\n⚠️ <b>0 проксі поза cooldown</b>\n"
            "Це ще не доводить, що IP мертві. Запусти "
            "<code>/vinted_proxies test</code>, щоб перевірити HTTPS-доступність.\n"
            "Якщо тест покаже недоступність обох — перевір статус/облікові дані у провайдера "
            "та завантаж актуальні проксі. Успішний HTTPS-тест не гарантує, що Vinted "
            "дозволить checkout."
        )
    await update.effective_message.reply_text(
        "🌐 <b>Vinted proxy pool</b>\n"
        f"Mac ({role}): {pref_s}\n"
        f"Pool available (не в cooldown): {st['ready']}/{st['total']}\n"
        f"Current: <code>{st['current'] or '—'}</code>\n"
        f"File: <code>{st['path']}</code> (age {age_s})\n"
        f"Manual list: {manual_s}\n\n"
        "Зовнішні URL-списки вимкнені: використовуються лише IP з цього файлу.\n"
        "<code>/vinted_proxies test</code> — перевірити HTTPS-доступність кожного IP\n"
        "<code>/vinted_proxies clear</code> — стерти + manual\n"
        "<code>/vinted_proxies upload</code> — 2 нові IP\n"
        "<code>/vinted_proxies cancel</code>"
        f"{warn}",
        parse_mode="HTML",
    )


async def vinted_proxies_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.user_data.get("awaiting_vinted_proxies"):
        return
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        return

    doc = update.effective_message.document if update.effective_message else None
    if doc is None:
        return

    import vinted_proxy_pool as vpp

    try:
        tg_file = await doc.get_file()
        raw = await tg_file.download_as_bytearray()
        text = bytes(raw).decode("utf-8", errors="replace")
        n = vpp.save_proxy_list_manual(text)
        context.user_data.pop("awaiting_vinted_proxies", None)
        st = vpp.get_pool().status()
        hint = ""
        if st["ready"] == 0 and st["total"] > 0:
            hint = (
                "\n⚠️ Усі пробилися як мертві (402/timeout). "
                "Перевір residential план / логін-пароль."
            )
        elif st["total"] == 0:
            hint = "\n⚠️ 0 рядків розпізнано — формат IP:PORT:USER:PASS"
        await update.effective_message.reply_text(
            f"✅ Proxy list (manual): {n} валідних.\n"
            f"Ready {st['ready']}/{st['total']} · manual={'yes' if st.get('manual') else 'no'}\n"
            f"<code>{st['path']}</code>"
            f"{hint}",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.exception("vinted proxies upload failed")
        await update.effective_message.reply_text(f"❌ Не вдалось зберегти: {exc}")


async def approve_extractor_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        await update.effective_message.reply_text(
            "Ця команда доступна лише адмінам."
        )
        return

    if len(context.args) != 1:
        await update.effective_message.reply_text("Format: /approve_extractor <id>")
        return

    pending_id = context.args[0]
    pending = vinted_extractors.approve_pending_extractor(pending_id)
    if pending is not None:
        await update.effective_message.reply_text(
            "Extractor updated\n"
            f"Field: {pending.field}\n"
            f"Old path: {pending.old_path or '-'}\n"
            f"New path: {pending.new_path}"
        )
        return

    import kleinanzeigen_extractors as ka_extractors

    ka = ka_extractors.approve_pending_ka_extractor(pending_id)
    if ka is not None:
        await update.effective_message.reply_text(
            "KA extractor updated\n"
            f"Field: {ka.field}\n"
            f"Old: {ka.old_selector or '-'}\n"
            f"New: {ka.new_selector}"
        )
        return

    import vinted_checkout_selectors as checkout_sel

    co = checkout_sel.approve_pending(pending_id)
    if co is not None:
        await update.effective_message.reply_text(
            "Vinted checkout selector updated\n"
            f"Kind: {co.kind}\n"
            f"Old: {co.old_selector or '-'}\n"
            f"New: {co.new_selector}"
        )
        return

    import vinted_dom_selectors as dom_sel

    dom = dom_sel.approve_pending_dom_selector(pending_id)
    if dom is not None:
        await update.effective_message.reply_text(
            "Vinted seller DOM selector updated\n"
            f"Field: {dom.field}\n"
            f"Old: {dom.old_selector or '-'}\n"
            f"New: {dom.new_selector}"
        )
        return

    await update.effective_message.reply_text(
        "Pending extractor/selector was not found or was already applied."
    )


async def diagnose_extractors_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Адмін: одразу прогнати нічну діагностику (transport + FIELD_STRATEGIES + KA)."""
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        await update.effective_message.reply_text("Ця команда доступна лише адмінам.")
        return

    await update.effective_message.reply_text(
        "⏳ Запускаю діагностику екстракторів (Vinted + Kleinanzeigen)…"
    )

    from nightly_extractors import (
        run_kleinanzeigen_extractor_diagnostics,
        run_vinted_extractor_diagnostics,
    )

    try:
        await run_vinted_extractor_diagnostics(config)
        await run_kleinanzeigen_extractor_diagnostics(config)
    except Exception:
        logger.exception("diagnose_extractors failed")
        await update.effective_message.reply_text(
            "❌ Діагностика впала — див. логи / Better Stack."
        )
        return

    await update.effective_message.reply_text(
        "✅ Діагностика завершена.\n"
        "Якщо знайдено злам полів — прийде proposal з /approve_extractor.\n"
        "Transport probe: алерт лише при зміні mode / needs_human."
    )


async def silence_check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Адмін: форс-перевірка тиші постів + ендпоінти (ЕКСТРЕННИЙ звіт)."""
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        await update.effective_message.reply_text("Ця команда доступна лише адмінам.")
        return

    await update.effective_message.reply_text("⏳ Перевіряю тишу + ендпоінти…")
    from silence_watchdog import check_posting_silence, silence_minutes, silence_threshold_minutes
    import stats as stats_mod

    try:
        last = stats_mod.last_item_posted_at(config.stats_db_path)
        quiet = silence_minutes(config, last_posted=last)
        text = await check_posting_silence(config, force=True)
    except Exception:
        logger.exception("silence_check failed")
        await update.effective_message.reply_text("❌ Перевірка впала — дивись логи.")
        return

    if text:
        # алерт уже пішов OWNER_* через send_alert; тут короткий ack
        kind = "ЕКСТРЕННИЙ" if "ЕКСТРЕННО" in text else "діагностичний"
        await update.effective_message.reply_text(
            f"Надіслано {kind} звіт (тиша ≈ {quiet:.0f} хв, "
            f"поріг {silence_threshold_minutes():.0f})."
        )
    else:
        await update.effective_message.reply_text(
            f"Тиша ≈ {quiet:.0f} хв (поріг {silence_threshold_minutes():.0f}) — "
            "звіт не зібрався (див. логи)."
        )


async def show_ai_filter_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user: access.AccessUser
) -> None:
    config: Config = context.application.bot_data["config"]
    text, markup = _ai_filter_menu_content(user.chat_id, config)
    await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def _ai_filter_menu_content(chat_id: int, config: Config) -> tuple[str, InlineKeyboardMarkup]:
    personal_on = ai_filter_prefs.is_enabled(chat_id, config.ai_filter_prefs_db_path)
    master_on = config.ai_filter_enabled
    personal = "увімкнений" if personal_on else "вимкнений"
    master = "увімкнений у .env" if master_on else "вимкнений у .env (AI_FILTER_ENABLED=0)"
    extra = ""
    if not master_on:
        extra = (
            "\n\nПерсональний перемикач нічого не фільтрує, поки оператор "
            "не поставить <code>AI_FILTER_ENABLED=1</code>."
        )
    text = (
        "🤖 <b>AI-фільтр релевантності</b>\n\n"
        f"Для твоїх підписок: <b>{personal}</b>\n"
        f"Глобально: {master}.{extra}\n\n"
        "Можна вимкнути/увімкнути все одразу або точково по тегах."
    )
    toggle_label = "🚫 Вимкнути для мене" if personal_on else "✅ Увімкнути для мене"
    toggle_data = "aifmenu:off" if personal_on else "aifmenu:on"
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(toggle_label, callback_data=toggle_data)],
            [InlineKeyboardButton("Теги окремо", callback_data="aifmenu:tags")],
        ]
    )
    return text, markup


async def ai_filter_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    user = await _get_active_user(chat_id, config)
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    action = (query.data or "").split(":", 1)[-1]
    if action == "on":
        ai_filter_prefs.set_enabled(chat_id, True, config.ai_filter_prefs_db_path)
    elif action == "off":
        ai_filter_prefs.set_enabled(chat_id, False, config.ai_filter_prefs_db_path)
    elif action == "tags":
        tags = get_tags(config.db_path, owner_chat_id=chat_id)
        if not tags:
            await query.edit_message_text(
                "У тебе ще немає жодного тегу — спочатку додай watch."
            )
            return
        await query.edit_message_text(
            "AI-фільтр релевантності по тегах.\n"
            "✅ — фільтр працює на цьому тегу, 🚫 — вимкнений саме для нього.\n"
            "Тисни на тег, щоб перемкнути.",
            reply_markup=ai_filter_tags_keyboard(
                chat_id, tags, config.ai_filter_prefs_db_path
            ),
        )
        return

    text, markup = _ai_filter_menu_content(chat_id, config)
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)


async def ai_filter_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Особистий перемикач AI-фільтра релевантності — на відміну від
    /require_pets, діє одразу на ВСІ watches цього owner_chat_id, а не на
    один конкретний watch. За замовчуванням увімкнений; вимикає й вмикає
    сам юзер собі, без admin-обмежень (як /require_pets)."""
    user = await _require_access(update, context)
    if user is None:
        return

    config: Config = context.application.bot_data["config"]

    if not context.args:
        await show_ai_filter_menu(update, context, user)
        return

    arg = context.args[0].strip().lower()
    if arg not in {"on", "off"}:
        await update.effective_message.reply_text("Формат: /ai_filter [on|off]")
        return

    ai_filter_prefs.set_enabled(
        user.chat_id, arg == "on", config.ai_filter_prefs_db_path
    )
    status = "увімкнено ✅" if arg == "on" else "вимкнено"
    await update.effective_message.reply_text(
        f"AI-фільтр релевантності: {status} (для всіх твоїх watches)"
    )


async def ai_filter_tags_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Меню для точкового вимкнення/увімкнення AI-фільтра по обраних тегах
    (на відміну від /ai_filter, який діє одразу на все). Показує кожен тег
    юзера окремою кнопкою-перемикачем плюс "на все одразу" знизу."""
    user = await _require_access(update, context)
    if user is None:
        return

    config: Config = context.application.bot_data["config"]
    tags = get_tags(config.db_path, owner_chat_id=user.chat_id)
    if not tags:
        await update.effective_message.reply_text(
            "У тебе ще немає жодного тегу — спочатку додай watch."
        )
        return

    await update.effective_message.reply_text(
        "AI-фільтр релевантності по тегах.\n"
        "✅ — фільтр працює на цьому тегу, 🚫 — вимкнений саме для нього.\n"
        "Тисни на тег, щоб перемкнути.",
        reply_markup=ai_filter_tags_keyboard(user.chat_id, tags, config.ai_filter_prefs_db_path),
    )


async def ai_filter_tag_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id

    user = await _get_active_user(chat_id, config)
    if user is None:
        await query.edit_message_text("🔒 Немає доступу.")
        return

    parts = (query.data or "").split(":", 2)
    action = parts[1] if len(parts) > 1 else ""

    if action == "all":
        turn_on = len(parts) > 2 and parts[2] == "on"
        # "на все одразу" скидає персональні винятки по тегах і керує лише
        # глобальним /ai_filter — щоб старі тег-виключення не заважали
        # читати новий загальний стан.
        ai_filter_prefs.clear_tag_overrides(chat_id, config.ai_filter_prefs_db_path)
        ai_filter_prefs.set_enabled(chat_id, turn_on, config.ai_filter_prefs_db_path)
    elif action == "toggle" and len(parts) > 2:
        tag = parts[2].replace("∶", ":")
        current = ai_filter_prefs.is_tag_enabled(chat_id, tag, config.ai_filter_prefs_db_path)
        ai_filter_prefs.set_tag_enabled(
            chat_id, tag, not current, config.ai_filter_prefs_db_path
        )

    tags = get_tags(config.db_path, owner_chat_id=chat_id)
    await query.edit_message_reply_markup(
        reply_markup=ai_filter_tags_keyboard(chat_id, tags, config.ai_filter_prefs_db_path)
    )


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


def _format_stats_html(summary: dict) -> str:
    avg = summary["avg_rpm_hour"]
    req_h = summary["requests_last_hour"]
    found = summary["items_found"]
    posted = summary["items_posted"]
    posted_h = summary["items_posted_hour"]
    today = summary.get("items_today") or summary.get("items_posted_today") or {}
    filtered_today = summary.get("items_filtered_today") or {}
    ai_filtered = summary["items_ai_filtered"]
    auctions = summary.get("ebay_auctions_posted", 0)
    auctions_h = summary.get("ebay_auctions_hour", 0)
    auctions_today = summary.get("ebay_auctions_today", 0)
    window = int(summary.get("rate_window_minutes", 60))
    day_tz = summary.get("stats_day_tz") or "Europe/Berlin"
    platforms = tuple(summary.get("display_platforms") or ("ebay", "vinted"))

    labels = {"ebay": "eBay", "vinted": "Vinted", "kleinanzeigen": "KA"}

    def _rpm(p: str) -> str:
        return f"{avg.get(p, 0.0):.2f}/хв ({req_h.get(p, 0)} за {window}хв)"

    def _plat(d: dict) -> str:
        parts = [f"{labels.get(p, p)} {d.get(p, 0)}" for p in platforms]
        return " · ".join(parts)

    lines = [
        f"📊 <b>Середня швидкість (останні {window} хв)</b>",
    ]
    for p in platforms:
        lines.append(f"{labels.get(p, p)}: {_rpm(p)}")
    lines.extend(
        [
            "",
            f"<b>Пости за {window} хв</b>",
            _plat(posted_h),
            f"з них eBay аукціони: {auctions_h}",
            "",
            f"<b>Сьогодні ({day_tz})</b>",
            f"Всього оголошень: {_plat(today)}",
            f"Відфільтровано: {_plat(filtered_today)}",
            f"eBay аукціони сьогодні: {auctions_today}",
            "",
            "<b>За 24 год</b>",
            f"Знайдено: {_plat(found)}",
            f"Опубліковано: {_plat(posted)}",
            f"з них eBay аукціони: {auctions}",
            f"AI відсіяло: {_plat(ai_filtered)}",
        ]
    )
    return "\n".join(lines)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    import stats as stats_module

    summary = stats_module.daily_summary(
        db_path=config.stats_db_path,
        dedupe_db_path=config.dedupe_db_path,
        tz_name=config.timezone,
        hide_kleinanzeigen=True,
    )
    text = _format_stats_html(summary)

    await update.effective_message.reply_text(text, parse_mode="HTML")


def _format_checkout_stats_html(summary, *, hours: float) -> str:
    def seconds(value: int | None) -> str:
        return "—" if value is None else f"{value / 1_000:.1f} с"

    if not summary.total:
        return (
            f"⏱ <b>Vinted checkout, останні {hours:g} год</b>\n"
            "Спроб ще немає. Метрики з’являться після першого натискання «Придбати»."
        )
    lines = [
        f"⏱ <b>Vinted checkout, останні {hours:g} год</b>",
        f"Спроб: {summary.total} · до Pay: {summary.ready} · CAPTCHA: {summary.captcha}",
        f"Медіана: {seconds(summary.median_ms)} · p95: {seconds(summary.p95_ms)}",
    ]
    if summary.stages:
        lines.extend(["", "<b>Найповільніші етапи</b>"])
        for index, stage in enumerate(summary.stages, start=1):
            lines.append(
                f"{index}. <code>{html.escape(stage.name)}</code> — "
                f"середнє {stage.average_ms / 1_000:.1f} с · "
                f"p95 {stage.p95_ms / 1_000:.1f} с · n={stage.samples}"
            )
    failures = [(code, count) for code, count in summary.codes if code != "checkout_ready"]
    if failures:
        lines.extend(["", "<b>Причини незавершених спроб</b>"])
        lines.extend(f"• <code>{html.escape(code)}</code>: {count}" for code, count in failures)
    return "\n".join(lines)


async def checkout_stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only aggregate, intentionally without browser or buyer data."""
    config: Config = context.application.bot_data["config"]
    caller = update.effective_user.id if update.effective_user else None
    caller_access = access.get_user(caller, config.access_db_path) if caller else None
    if caller_access is None or caller_access.role not in ADMIN_ROLES:
        await update.effective_message.reply_text("Ця команда доступна лише власникам.")
        return
    try:
        hours = float(context.args[0]) if context.args else 24.0
    except ValueError:
        await update.effective_message.reply_text("Формат: /checkout_stats [години від 0.25 до 720]")
        return
    if not 0.25 <= hours <= 720:
        await update.effective_message.reply_text("Вкажи період від 0.25 до 720 годин.")
        return
    import checkout_metrics

    summary = await asyncio.to_thread(
        checkout_metrics.summarize,
        hours=hours,
        db_path=config.checkout_metrics_db_path,
    )
    await update.effective_message.reply_text(
        _format_checkout_stats_html(summary, hours=hours), parse_mode="HTML"
    )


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
    sessions_db.init_db(config.accounts_db_path)
    vinted_accounts_db.init_db(config.accounts_db_path)
    vinted_accounts_db.purge_expired(db_path=config.accounts_db_path)
    ai_filter_prefs.init_db(config.ai_filter_prefs_db_path)
    import checkout_prefs
    import purchase_intents
    import purchase_handlers
    import snipe_handlers
    import checkout_metrics

    checkout_prefs.init_db(config.checkout_prefs_db_path)
    purchase_intents.init_db(config.purchase_intents_db_path)
    checkout_metrics.init_db(config.checkout_metrics_db_path)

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
    application.add_handler(CommandHandler("checkout_stats", checkout_stats_command))
    application.add_handler(CommandHandler("whoami", whoami_command))
    application.add_handler(CommandHandler("require_pets", require_pets_command))
    application.add_handler(CommandHandler("ai_filter", ai_filter_command))
    application.add_handler(CommandHandler("ai_filter_tags", ai_filter_tags_command))
    application.add_handler(CommandHandler("register_topic", register_topic_command))
    application.add_handler(CommandHandler("approve_extractor", approve_extractor_command))
    application.add_handler(CommandHandler("diagnose_extractors", diagnose_extractors_command))
    application.add_handler(CommandHandler("nightly", diagnose_extractors_command))
    application.add_handler(CommandHandler("silence_check", silence_check_command))
    application.add_handler(CommandHandler("vinted_proxies", vinted_proxies_command))

    purchase_handlers.register(application)
    snipe_handlers.register(application)
    import ebay_buy_handlers

    ebay_buy_handlers.register(application)

    application.add_handler(CallbackQueryHandler(tag_callback, pattern=r"^newwatch:"))
    application.add_handler(CallbackQueryHandler(tag_pauseall_callback, pattern=r"^tag:pauseall:"))
    application.add_handler(CallbackQueryHandler(ai_filter_menu_callback, pattern=r"^aifmenu:"))
    application.add_handler(CallbackQueryHandler(ai_filter_tag_callback, pattern=r"^aifiltertag:"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin:"))
    def _mac_connect_url(chat_id: int) -> str:
        from vinted_connect import build_connect_url

        return build_connect_url(chat_id, config).replace(
            "/vinted/connect?", "/vinted/mac-connect?"
        )

    mac_test.register(application, config.accounts_db_path, connect_url_builder=_mac_connect_url)
    application.add_handler(CallbackQueryHandler(account_callback, pattern=r"^account:"))
    application.add_handler(CallbackQueryHandler(watch_action_callback, pattern=r"^watch:"))

    application.add_handler(
        MessageHandler(filters.Document.ALL, vinted_proxies_document)
    )
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    _conflict_warned = {"done": False}

    async def _on_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        err_name = type(err).__name__ if err is not None else ""
        if err_name == "Conflict" or (err is not None and "Conflict" in str(err)):
            if not _conflict_warned["done"]:
                _conflict_warned["done"] = True
                logger.error(
                    "Telegram Conflict: ще один процес polling на цей BOT_TOKEN. "
                    "Залиш лише один run.bat. Подальші Conflict приглушено в логах."
                )
            return
        logger.exception(
            "Telegram handler error (update=%s)",
            getattr(update, "update_id", None),
            exc_info=err,
        )

    application.add_error_handler(_on_telegram_error)

    return application


class _SuppressCancelledShutdown(logging.Filter):
    """Приглушити шум: CancelledError на stop + Telegram Conflict (два polling)."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "CancelledError" in msg and record.levelno >= logging.ERROR:
            return False
        # Два run.py / webhook+polling на один токен → Conflict кожні ~30с у Better Stack
        if record.levelno >= logging.ERROR and (
            "Conflict" in msg
            or "terminated by other getUpdates" in msg
            or "getUpdates conflict" in msg.lower()
        ):
            return False
        if record.exc_info and record.exc_info[0] is not None:
            exc_type = record.exc_info[0]
            if issubclass(exc_type, asyncio.CancelledError):
                return False
            name = getattr(exc_type, "__name__", "")
            if name == "Conflict":
                return False
        return True


def _build_feed_bot_application(token: str, config: Config, platform: str) -> Application:
    """Lightweight Telegram Application for a dedicated Vinted/eBay feed bot.

    Handles /start and inline buy-button callbacks so purchases work directly
    inside the feed chat without jumping back to the main bot.
    """
    app = Application.builder().token(token).build()

    async def _feed_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_message is None:
            return
        label = "Vinted" if platform == "vinted" else "eBay"
        await update.effective_message.reply_text(
            f"👋 Це фід-бот для нових лотів {label}.\n"
            "Керування пошуками та налаштуваннями — в основному боті."
        )

    app.add_handler(CommandHandler("start", _feed_start))
    if platform == "vinted":
        register_buy_handlers(app, config)
    elif platform == "ebay":
        from ebay_buy_handlers import register_ebay_buy_handlers

        register_ebay_buy_handlers(app, config)
    return app


async def run_bot() -> None:
    """Async entrypoint — сумісний з asyncio.gather в run.py (без run_polling())."""
    config = load_config()
    application = build_application(config)

    # Better Stack / root: не піднімати CRITICAL від штатного CancelledError на stop
    # і Conflict від другого інстансу бота.
    for name in (
        "telegram.ext.Application",
        "telegram.ext.Updater",
        "telegram.ext",
        "telegram",
    ):
        logging.getLogger(name).addFilter(_SuppressCancelledShutdown())

    await application.initialize()
    await application.start()
    await application.updater.start_polling()

    feed_apps: list[Application] = []
    if getattr(config, "feed_routing_mode", "main") == "split_bots":
        for platform, token in (
            ("vinted", getattr(config, "vinted_feed_bot_token", "")),
            ("ebay", getattr(config, "ebay_feed_bot_token", "")),
        ):
            if token and token != config.telegram_bot_token:
                f_app = _build_feed_bot_application(token, config, platform)
                await f_app.initialize()
                await f_app.start()
                await f_app.updater.start_polling()
                feed_apps.append(f_app)
                logger.info("Feed bot polling started for platform=%s", platform)
    status_monitor_task = None
    from snipe.provider import is_bidslammer_configured
    if is_bidslammer_configured(config.ebay_sniper_provider):
        from snipe_status_monitor import run as run_snipe_status_monitor

        status_monitor_task = asyncio.create_task(
            run_snipe_status_monitor(application, config), name="bidslammer-status-monitor"
        )
    logger.info("Telegram bot polling started")
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        logger.info("Telegram bot task cancelled — shutting down")
    finally:
        for f_app in feed_apps:
            try:
                if f_app.updater.running:
                    await f_app.updater.stop()
            except asyncio.CancelledError:
                pass
            try:
                await f_app.stop()
            except asyncio.CancelledError:
                pass
            try:
                await f_app.shutdown()
            except asyncio.CancelledError:
                pass
        if status_monitor_task is not None:
            status_monitor_task.cancel()
            try:
                await status_monitor_task
            except asyncio.CancelledError:
                pass
        try:
            if application.updater.running:
                await application.updater.stop()
        except asyncio.CancelledError:
            pass
        try:
            await application.stop()
        except asyncio.CancelledError:
            logger.info("application.stop CancelledError (expected on shutdown)")
        try:
            await application.shutdown()
        except asyncio.CancelledError:
            pass


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
