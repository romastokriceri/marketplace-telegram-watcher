"""Тест-акаунти Vinted на Mac.

Connect-форма (сервер) -> Mac /v1/login (пароль лише в запиті, ніде не зберігається).
Кнопка в Telegram «Тест покупки (до Buy)» -> вибір акаунта -> посилання -> Mac /v1/prepare.
Pay не натискається: на Mac лишається ALLOW_PAY=0 DRY=1.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time
import uuid
from urllib.parse import urlparse

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logger = logging.getLogger(__name__)

_DOMAIN_RE = re.compile(r"^vinted\.[a-z.]{2,10}$")
_TASKS: set = set()


# ---------------------------------------------------------------- access
def owner_ids() -> set[int]:
    out: set[int] = set()
    for name in ("OWNER_CHAT_ID", "OWNER_CLIENT_CHAT_ID"):
        raw = os.getenv(name, "").strip()
        for part in raw.split(","):
            part = part.strip()
            if part.lstrip("-").isdigit():
                out.add(int(part))
    return out


def menu_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("🧪 Тест покупки (до Buy)", callback_data="mactest:menu")


# ---------------------------------------------------------------- db
def init_db(db_path: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mac_test_accounts (
                chat_id INTEGER NOT NULL,
                account_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                label TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (chat_id, account_id)
            )
            """
        )
        conn.commit()


def make_account_id(chat_id: int, label: str) -> str:
    clean = re.sub(r"[^a-z0-9]", "", (label or "").lower())[:12] or "acc"
    return f"m{abs(int(chat_id))}_{clean}"


def valid_domain(domain: str) -> bool:
    return bool(_DOMAIN_RE.fullmatch(domain or ""))


def save_account(db_path: str, chat_id: int, account_id: str, domain: str, label: str) -> None:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO mac_test_accounts (chat_id, account_id, domain, label, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, account_id) DO UPDATE SET
                domain = excluded.domain, label = excluded.label
            """,
            (chat_id, account_id, domain, label[:40], time.time()),
        )
        conn.commit()


def list_accounts(db_path: str, chat_id: int) -> list[tuple[str, str, str]]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT account_id, domain, label FROM mac_test_accounts "
            "WHERE chat_id = ? ORDER BY created_at",
            (chat_id,),
        ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


def get_account(db_path: str, chat_id: int, account_id: str) -> tuple[str, str, str] | None:
    for row in list_accounts(db_path, chat_id):
        if row[0] == account_id:
            return row
    return None


# ---------------------------------------------------------------- Mac agent
def _agent() -> tuple[str | None, str | None]:
    url = os.getenv("MAC_CHECKOUT_URL", "").strip().rstrip("/")
    secret = os.getenv("MAC_AGENT_SECRET", "").strip()
    if not url.startswith("http://127.0.0.1:") or not secret:
        return None, None
    return url, secret


async def _post(path: str, body: dict, timeout_s: float) -> dict:
    url, secret = _agent()
    if not url:
        return {"ok": False, "code": "no_agent",
                "message": "Mac-agent не налаштований (MAC_CHECKOUT_URL / MAC_AGENT_SECRET)."}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=5.0)) as client:
            resp = await client.post(
                f"{url}{path}", headers={"X-Mac-Agent-Secret": secret}, json=body
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "code": "agent_unreachable",
                "message": f"Mac-agent недоступний: {type(exc).__name__}"}
    if resp.status_code == 401:
        return {"ok": False, "code": "unauthorized", "message": "Mac-agent відхилив секрет."}
    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "code": "bad_response", "message": f"HTTP {resp.status_code}"}
    if resp.status_code != 200:
        return {"ok": False, "code": f"http_{resp.status_code}",
                "message": "Агент відхилив запит (формат або валідація)."}
    return data if isinstance(data, dict) else {"ok": False, "code": "bad_response", "message": ""}


async def mac_login(account_id: str, domain: str, email: str, password: str) -> dict:
    body = {"account_id": account_id, "domain": domain, "email": email, "password": password}
    return await _post("/v1/login", body, 240.0)


async def mac_prepare(account_id: str, domain: str, item_url: str) -> dict:
    body = {
        "request_id": uuid.uuid4().hex,
        "item_url": item_url,
        "account_id": account_id,
        "domain": domain,
    }
    return await _post("/v1/prepare", body, 150.0)


def format_prepare(d: dict) -> str:
    code = d.get("code", "?")
    lines = [f"{'✅' if d.get('ok') else '❌'} {code}", str(d.get("message", ""))[:300]]
    s = d.get("summary")
    if isinstance(s, dict):
        cur = s.get("currency", "")
        if s.get("total_cents") is not None:
            lines.append(f"Сума: {s['total_cents'] / 100:.2f} {cur}")
        if s.get("shipping_cents") is not None:
            lines.append(f"Доставка: {s['shipping_cents'] / 100:.2f} {cur}")
        lines.append(f"Адреса: {'є' if s.get('address_present') else 'немає'}")
        lines.append(
            f"Картка: {'…' + str(s.get('card_last4')) if s.get('card_present') else 'немає'}"
        )
    if d.get("ok"):
        lines.append("Pay не натискався. Вікно Chrome на Mac закриється само по TTL.")
        lines.append("Скриншот лежить на Mac: ~/Library/Logs/marketplace-vinted/shots")
    return "\n".join(l for l in lines if l)


# ---------------------------------------------------------------- Telegram
def _db(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.application.bot_data["mactest_db"]


async def _menu_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = query.message.chat_id if query.message else update.effective_chat.id
    if chat_id not in owner_ids():
        await query.answer("Лише для власника", show_alert=True)
        return
    await query.answer()
    data = query.data or ""
    if data == "mactest:menu":
        accounts = list_accounts(_db(context), chat_id)
        rows = [
            [InlineKeyboardButton(f"👤 {label} ({domain})", callback_data=f"mactest:acc:{acc}")]
            for acc, domain, label in accounts
        ]
        connect_url = context.application.bot_data.get("mactest_connect_url")
        if callable(connect_url):
            rows.append([InlineKeyboardButton("➕ Додати тест-акаунт", url=connect_url(chat_id))])
        rows.append([InlineKeyboardButton("« Назад", callback_data="mactest:cancel")])
        text = "🧪 Тест покупки до Buy. Оберіть акаунт." if accounts else (
            "🧪 Тест-акаунтів немає. Додайте через кнопку нижче."
        )
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
        return
    if data.startswith("mactest:acc:"):
        acc = get_account(_db(context), chat_id, data.split(":", 2)[2])
        if acc is None:
            await query.edit_message_text("Акаунт не знайдено.")
            return
        context.user_data["mactest_acc"] = (acc[0], acc[1])
        await query.edit_message_text(
            f"Акаунт {acc[2]} ({acc[1]}). Надішліть посилання на лот Vinted одним повідомленням. "
            "Далі Mac дійде до екрана оплати. Pay не натискається."
        )
        return
    if data == "mactest:cancel":
        context.user_data.pop("mactest_acc", None)
        await query.edit_message_text("Скасовано.")


async def _run_prepare(update: Update, account_id: str, domain: str, url: str) -> None:
    msg = await update.message.reply_text("⏳ Mac виконує prepare, до 2 хв…")
    result = await mac_prepare(account_id, domain, url)
    await msg.edit_text(format_prepare(result))


async def _text_cb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    pending = context.user_data.get("mactest_acc")
    if not pending or not update.message or not update.message.text:
        return
    chat_id = update.effective_chat.id
    if chat_id not in owner_ids():
        return
    account_id, domain = pending
    url = update.message.text.strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == domain or host.endswith("." + domain)):
        await update.message.reply_text(
            f"Потрібне https-посилання на лот {domain}. Спробуйте ще раз або /start."
        )
        raise ApplicationHandlerStop
    context.user_data.pop("mactest_acc", None)
    task = asyncio.create_task(_run_prepare(update, account_id, domain, url))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    raise ApplicationHandlerStop


def register(application, db_path: str, connect_url_builder=None) -> None:
    """connect_url_builder(chat_id) -> URL на /vinted/mac-connect?token=... (опційно)."""
    init_db(db_path)
    application.bot_data["mactest_db"] = db_path
    application.bot_data["mactest_connect_url"] = connect_url_builder
    application.add_handler(CallbackQueryHandler(_menu_cb, pattern=r"^mactest:"))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, _text_cb), group=-1000
    )
