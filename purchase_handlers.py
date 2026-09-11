"""Confirm-to-pay Telegram UX (scaffold — no real payment).

Кнопка на пості лота → підтвердження суми в Telegram → статус confirmed.
Виконання оплати (eBay buy.order / Vinted actor) підключається пізніше.
"""

from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import purchase_intents
from config import Config

logger = logging.getLogger(__name__)


def _confirm_keyboard(intent_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Підтвердити купівлю",
                    callback_data=f"buy:yes:{intent_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ Скасувати",
                    callback_data=f"buy:no:{intent_id}",
                )
            ],
        ]
    )


def _intent_summary(intent: purchase_intents.PurchaseIntent) -> str:
    price = f"{intent.price:g} {intent.currency}".strip()
    seller = html.escape(intent.seller_hint) if intent.seller_hint else "—"
    return (
        f"🛒 <b>Підтвердження купівлі</b> #{intent.id}\n\n"
        f"Платформа: {html.escape(intent.platform)}\n"
        f"Лот: {html.escape(intent.title or intent.item_id)}\n"
        f"Ціна: {html.escape(price)}\n"
        f"Продавець: {seller}\n"
        f"URL: {html.escape(intent.url)}\n\n"
        "Бот <b>ще не виконує оплату</b> — лише фіксує ваше підтвердження "
        "(custodial confirm-to-pay). Мовчазної автооплати немає."
    )


async def purchase_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    config: Config = context.application.bot_data["config"]
    data = query.data or ""
    parts = data.split(":")
    if len(parts) < 3:
        await query.answer()
        return

    action = parts[1]
    try:
        intent_id = int(parts[2])
    except ValueError:
        await query.answer()
        return

    intent = purchase_intents.get_intent(intent_id, config.purchase_intents_db_path)
    if intent is None:
        await query.answer("Заявку не знайдено", show_alert=True)
        return

    requester = update.effective_user.id if update.effective_user else 0

    if action == "ask":
        if intent.status not in {
            purchase_intents.STATUS_OFFERED,
            purchase_intents.STATUS_AWAITING_CONFIRM,
        }:
            await query.answer(f"Вже «{intent.status}»", show_alert=True)
            return
        purchase_intents.mark_awaiting_confirm(
            intent_id, requester, config.purchase_intents_db_path
        )
        intent = purchase_intents.get_intent(intent_id, config.purchase_intents_db_path)
        assert intent is not None
        try:
            await context.bot.send_message(
                chat_id=requester,
                text=_intent_summary(intent),
                parse_mode="HTML",
                reply_markup=_confirm_keyboard(intent_id),
                disable_web_page_preview=True,
            )
            await query.answer("Підтвердження — в особисті повідомлення")
        except Exception:
            logger.exception("Could not DM purchase confirm to %s", requester)
            await query.answer()
            await query.edit_message_reply_markup(reply_markup=None)
            await context.bot.send_message(
                chat_id=query.message.chat_id if query.message else requester,
                text=_intent_summary(intent),
                parse_mode="HTML",
                reply_markup=_confirm_keyboard(intent_id),
                disable_web_page_preview=True,
                message_thread_id=getattr(query.message, "message_thread_id", None),
            )
        return

    await query.answer()

    if action == "yes":
        if intent.requester_chat_id and intent.requester_chat_id != requester:
            await query.edit_message_text("Підтвердити може лише той, хто ініціював купівлю.")
            return
        purchase_intents.mark_confirmed(intent_id, config.purchase_intents_db_path)
        await query.edit_message_text(
            f"✅ Купівлю #{intent_id} підтверджено.\n\n"
            f"{intent.platform} · {intent.title or intent.item_id} · "
            f"{intent.price:g} {intent.currency}\n\n"
            "Виконання оплати ще не підключене "
            "(потрібні eBay buy.order / Vinted actor). "
            "Intent збережено зі статусом confirmed.",
            disable_web_page_preview=True,
        )
        return

    if action == "no":
        purchase_intents.mark_cancelled(intent_id, config.purchase_intents_db_path)
        await query.edit_message_text(f"🚫 Купівлю #{intent_id} скасовано.")
        return


def register(application) -> None:
    application.add_handler(CallbackQueryHandler(purchase_callback, pattern=r"^buy:"))
