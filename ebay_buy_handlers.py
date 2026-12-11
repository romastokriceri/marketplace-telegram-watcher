"""Telegram callbacks for eBay Buy It Now via the local browser agent."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import mac_client
from checkout.ebay_selectors import host_from_ebay_item_url, market_to_ebay_host
from config import Config
from ebay_parser import normalize_ebay_item_id
from telegram_bot import _require_access

logger = logging.getLogger(__name__)

EBAY_BUY_RE = re.compile(r"^ebay:buy:(\d{9,15}):([a-z]{2})$")
EBAY_PAY_RE = re.compile(r"^ebay:pay:([A-Za-z0-9-]{8,64})$")
EBAY_CANCEL_RE = re.compile(r"^ebay:cancel:([A-Za-z0-9-]{8,64})$")

PENDING_KEY = "ebay_pending_pay"


def _local_checkout_enabled() -> bool:
    return os.getenv("CHECKOUT_MODE", "").strip().lower() == "local_playwright"


def _resolve_ebay_buyer_account_id(requester_id: int, config: Config) -> str:
    env_buyer = (os.getenv("EBAY_BUYER_CHAT_ID") or "").strip()
    if env_buyer.isdigit():
        return f"c{env_buyer}"
    if requester_id:
        return f"c{int(requester_id)}"
    owner = getattr(config, "owner_client_chat_id", None) or getattr(config, "owner_chat_id", None)
    return f"c{int(owner)}"


def _pay_max_cents() -> int:
    try:
        return max(0, int((os.getenv("EBAY_PAY_MAX_CENTS") or "0").strip() or "0"))
    except ValueError:
        return 0


async def _run_ebay_prepare(
    message,
    context: ContextTypes.DEFAULT_TYPE,
    config: Config,
    requester_id: int,
    item_id: str,
    market: str,
    item_url: str,
) -> None:
    host = market_to_ebay_host(market)
    account_id = _resolve_ebay_buyer_account_id(requester_id, config)
    req_id = f"ebay-{uuid.uuid4().hex[:12]}"

    status_msg = await message.reply_text("⏳ Готую eBay checkout у браузері...")
    res = await asyncio.to_thread(
        mac_client.ebay_prepare, req_id, item_url, account_id, host
    )
    if not res.get("ok"):
        code = escape(str(res.get("code") or "error"))
        msg = escape(str(res.get("message") or "Помилка підготовки eBay checkout."))
        await status_msg.edit_text(f"❌ <b>{code}</b>\n{msg}", parse_mode="HTML")
        return

    checkout_id = res.get("checkout_id")
    summary = res.get("summary") or {}
    total_cents = summary.get("total_cents")
    currency = summary.get("currency") or ("GBP" if market == "uk" else ("USD" if market == "us" else "EUR"))
    ship_cents = summary.get("shipping_cents")

    if not checkout_id or not total_cents:
        await status_msg.edit_text(
            "⚠️ Checkout відкрито у браузері, але не вдалося зчитати підсумкову суму. "
            "Завершіть оплату вручну у вікні Chrome."
        )
        return

    max_cents = _pay_max_cents()
    if max_cents and int(total_cents) > max_cents:
        await asyncio.to_thread(mac_client.cancel, checkout_id)
        await status_msg.edit_text(
            f"🛑 Сума {total_cents / 100:.2f} {escape(str(currency))} перевищує "
            f"ліміт EBAY_PAY_MAX_CENTS ({max_cents / 100:.2f}). Покупку скасовано."
        )
        return

    store = context.application.bot_data.setdefault(PENDING_KEY, {})
    store[checkout_id] = {
        "owner_chat_id": requester_id,
        "expected_total_cents": int(total_cents),
        "currency": str(currency),
        "item_id": item_id,
    }

    ship_line = f"\nДоставка: {ship_cents / 100:.2f} {currency}" if ship_cents is not None else ""
    addr_flag = summary.get("address_present")
    card_flag = summary.get("card_present")
    meta_parts = []
    if addr_flag is not None:
        meta_parts.append("Адреса: ✅" if addr_flag else "Адреса: ⚠️ не знайдено")
    if card_flag is not None:
        meta_parts.append("Оплата: ✅" if card_flag else "Оплата: ⚠️ не знайдено")
    meta_line = ("\n" + " · ".join(meta_parts)) if meta_parts else ""
    dry_note = "" if res.get("pay_armed") else "\n<i>(Увага: агент у dry-run / ALLOW_PAY=0)</i>"

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Оплатити", callback_data=f"ebay:pay:{checkout_id}"),
                InlineKeyboardButton("❌ Скасувати", callback_data=f"ebay:cancel:{checkout_id}"),
            ]
        ]
    )
    await status_msg.edit_text(
        f"🛒 <b>eBay Checkout готовий</b>\n"
        f"Лот: <code>{item_id}</code>{ship_line}{meta_line}\n"
        f"Разом до сплати: <b>{total_cents / 100:.2f} {escape(str(currency))}</b>{dry_note}\n\n"
        "Підтвердити оплату?",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def ebay_buy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return

    config: Config = context.application.bot_data["config"]
    if not _local_checkout_enabled() or not config.enable_buy_button:
        return

    match = EBAY_BUY_RE.match(query.data or "")
    if not match:
        await query.message.reply_text("Не вдалося розпізнати лот eBay.")
        return

    item_id, market = match.group(1), match.group(2)
    host = market_to_ebay_host(market)
    item_url = f"https://www.{host}/itm/{item_id}"
    await _run_ebay_prepare(query.message, context, config, user.chat_id, item_id, market, item_url)


async def ebay_buy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await _require_access(update, context)
    if user is None:
        return
    config: Config = context.application.bot_data["config"]
    if not _local_checkout_enabled() or not config.enable_buy_button:
        await update.effective_message.reply_text("Локальний checkout вимкнений (CHECKOUT_MODE != local_playwright).")
        return

    raw = " ".join(context.args or []).strip()
    if not raw:
        await update.effective_message.reply_text("Використання: /ebay_buy <посилання_ebay_або_item_id>")
        return
    item_id = normalize_ebay_item_id(raw)
    if not item_id:
        await update.effective_message.reply_text("Не вдалося знайти номер лоту eBay (/itm/... або 9-15 цифр).")
        return
    host = host_from_ebay_item_url(raw) or "ebay.com"
    from checkout.ebay_selectors import EBAY_SUPPORTED_HOSTS

    market = EBAY_SUPPORTED_HOSTS.get(host, "us")
    item_url = f"https://www.{host}/itm/{item_id}"
    await _run_ebay_prepare(update.effective_message, context, config, user.chat_id, item_id, market, item_url)


async def ebay_pay_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user = await _require_access(update, context)
    if user is None:
        return

    match = EBAY_PAY_RE.match(query.data or "")
    if not match:
        return
    checkout_id = match.group(1)
    store = context.application.bot_data.get(PENDING_KEY, {})
    entry = store.get(checkout_id)
    if not entry:
        await query.message.edit_text("Сесія оплати застаріла або вже завершена.")
        return
    if entry["owner_chat_id"] != user.chat_id:
        await query.message.reply_text("Тільки ініціатор покупки може підтвердити оплату.")
        return

    await query.message.edit_text("💳 Надсилаю команду оплати в агент...")
    res = await asyncio.to_thread(
        mac_client.ebay_pay,
        checkout_id,
        entry["expected_total_cents"],
        entry["currency"],
    )
    store.pop(checkout_id, None)
    code = escape(str(res.get("code") or ""))
    msg = escape(str(res.get("message") or ""))
    prefix = "✅" if res.get("ok") else ("⚠️" if code in {"would_click", "three_ds_required"} else "❌")
    await query.message.edit_text(f"{prefix} <b>{code}</b>\n{msg}", parse_mode="HTML")


async def ebay_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    match = EBAY_CANCEL_RE.match(query.data or "")
    if not match:
        return
    checkout_id = match.group(1)
    store = context.application.bot_data.get(PENDING_KEY, {})
    store.pop(checkout_id, None)
    await asyncio.to_thread(mac_client.cancel, checkout_id)
    await query.message.edit_text("❌ eBay checkout скасовано.")


def register(application: Application) -> None:
    config: Config = application.bot_data["config"]
    if not _local_checkout_enabled() or not config.enable_buy_button:
        return
    application.add_handler(CommandHandler("ebay_buy", ebay_buy_command))
    application.add_handler(CallbackQueryHandler(ebay_buy_callback, pattern=r"^ebay:buy:"))
    application.add_handler(CallbackQueryHandler(ebay_pay_callback, pattern=r"^ebay:pay:"))
    application.add_handler(CallbackQueryHandler(ebay_cancel_callback, pattern=r"^ebay:cancel:"))
