"""Vinted checkout-prep Telegram UX.

Vinted: buy:prep → Playwright (custodial session + residential proxy) →
Buy → persistent checkout. A second Telegram confirmation starts Pay.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import replace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import purchase_intents
import vinted_actor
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


def _pay_keyboard(
    checkout_url: str,
    item_url: str | None = None,
    *,
    intent_id: int,
    persistent_browser: bool,
    local_browser: bool = False,
) -> InlineKeyboardMarkup:
    # A Vinted checkout can stay in an item-page modal inside the persistent
    # browser. Its URL is then still the listing URL, so exposing any URL
    # button would misleadingly send the buyer back to the item rather than
    # the prepared checkout.
    open_url = None if persistent_browser else (
        checkout_url if checkout_url and checkout_url != item_url else None
    )
    rows = []
    if open_url:
        rows.append(
            [
                InlineKeyboardButton(
                    "🌐 Відкрити checkout",
                    url=open_url,
                )
            ]
        )
    if not local_browser:
        rows.append(
            [
                InlineKeyboardButton(
                    "✅ Підтвердити оплату",
                    callback_data=f"buy:pay:{intent_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "❌ Скасувати checkout",
                callback_data=f"buy:no:{intent_id}",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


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
        "Після підтвердження бот відкриє checkout <b>сесією покупця</b> "
        "(зазвичай OWNER з .env). Після перевірки суми буде окреме "
        "підтвердження оплати."
    )


def _resolve_prep_chat_id(
    config: Config, requester: int, intent: purchase_intents.PurchaseIntent
) -> tuple[int | None, str]:
    from vinted_actor import (
        _domain_from_item_url,
        local_checkout_mode_enabled,
        resolve_buyer_chat_id,
        resolve_local_buyer_chat_id,
    )

    if local_checkout_mode_enabled():
        return resolve_local_buyer_chat_id(
            requester,
            owner_chat_id=config.owner_chat_id,
            owner_client_chat_id=config.owner_client_chat_id,
        )

    domain = _domain_from_item_url(intent.url)
    return resolve_buyer_chat_id(
        requester,
        db_path=config.accounts_db_path,
        owner_chat_id=config.owner_chat_id,
        owner_client_chat_id=config.owner_client_chat_id,
        domain=domain,
    )


def _timing_summary(result: vinted_actor.PrepareCheckoutResult) -> str:
    if not result.elapsed_ms:
        return ""
    slowest = None
    for stage in result.timings:
        try:
            duration = int(stage.get("duration_ms", 0))
        except (AttributeError, TypeError, ValueError):
            continue
        if slowest is None or duration > slowest[1]:
            slowest = (str(stage.get("name") or "етап"), duration)
    total = result.elapsed_ms / 1_000
    if slowest is None:
        return f"\n\n⏱ Checkout: {total:.1f} с"
    return f"\n\n⏱ Checkout: {total:.1f} с · найдовше: {slowest[0]} ({slowest[1] / 1_000:.1f} с)"


def _prefs_status_block(
    config: Config, buyer_chat_id: int, intent: purchase_intents.PurchaseIntent
) -> str:
    try:
        import checkout_prefs
        from vinted_actor import _domain_from_item_url

        domain = _domain_from_item_url(intent.url)
        if not domain or not config.accounts_encryption_key:
            return ""
        prefs = checkout_prefs.get_prefs(
            buyer_chat_id,
            domain,
            config.accounts_encryption_key,
            config.checkout_prefs_db_path,
        )
        summary = checkout_prefs.format_summary(prefs)
        return f"\n\n📦 Оплата/доставка:\n{html.escape(summary)}"
    except Exception:
        logger.debug("prefs status for intent failed", exc_info=True)
        return ""


async def _run_vinted_prep(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    intent: purchase_intents.PurchaseIntent,
    status_chat_id: int,
    status_message_id: int | None = None,
    status_thread_id: int | None = None,
) -> None:
    config: Config = context.application.bot_data["config"]
    if not config.accounts_encryption_key and not vinted_actor.local_checkout_mode_enabled():
        text = (
            "❌ ACCOUNTS_ENCRYPTION_KEY не заданий — неможливо завантажити Vinted-сесію."
        )
        if status_message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=status_chat_id, message_id=status_message_id, text=text
                )
                return
            except Exception:
                pass
        await context.bot.send_message(
            chat_id=status_chat_id,
            text=text,
            message_thread_id=status_thread_id,
        )
        return

    prep_started = time.perf_counter()
    result = await vinted_actor.prepare_checkout(
        chat_id,
        intent.url,
        config.accounts_encryption_key or "",
        config.accounts_db_path,
        headless=True,
        click_pay=False,
        prefs_db_path=config.checkout_prefs_db_path,
        checkout_id=str(intent.id),
    )
    prep_elapsed_ms = round((time.perf_counter() - prep_started) * 1_000)
    result = replace(
        result,
        elapsed_ms=max(result.elapsed_ms, prep_elapsed_ms),
        timings=result.timings
        + (
            {
                "name": "server_checkout_request",
                "duration_ms": prep_elapsed_ms,
                "outcome": "ok",
            },
        ),
    )
    try:
        import checkout_metrics

        await asyncio.to_thread(
            checkout_metrics.record_attempt,
            trace_id=result.trace_id or str(intent.id),
            code=result.code or ("checkout_ready" if result.ok else "unknown_failure"),
            ok=result.ok,
            elapsed_ms=result.elapsed_ms,
            timings=result.timings,
            db_path=config.checkout_metrics_db_path,
        )
    except Exception:
        # Metrics must never make a real checkout slower or fail.
        logger.exception("Could not record Vinted checkout timing")

    # Never present the listing URL as a payment URL. This is a second guard
    # in the Telegram layer in case an actor/provider returns a false-positive
    # result after rendering checkout in an item-page modal.
    checkout_ready = False
    if result.ok and (result.checkout_url or result.local_browser):
        from vinted_actor import _is_checkout_url

        checkout_ready = _is_checkout_url(result.checkout_url, intent.url) or (
            result.persistent_browser and result.checkout_id == str(intent.id)
        )

    if checkout_ready:
        purchase_intents.mark_confirmed(intent.id, config.purchase_intents_db_path)
        text = (
            f"✅ Checkout готовий · {html.escape(intent.title or intent.item_id)}\n"
            f"{intent.price:g} {html.escape(intent.currency)}\n\n"
            f"{html.escape(result.message)}\n\n"
            f"{html.escape(_timing_summary(result))}"
            + (
                "Checkout відкритий у Chrome на Mac. Перевірте суму, доставку й "
                "картку там; Pay і 3DS виконує людина безпосередньо у браузері."
                if result.local_browser
                else "Checkout залишено у постійному браузері. Перевірте суму й доставку, "
                "потім підтвердьте оплату кнопкою нижче."
            )
        )
        markup = _pay_keyboard(
            result.checkout_url,
            intent.url,
            intent_id=intent.id,
            persistent_browser=result.persistent_browser,
            local_browser=result.local_browser,
        )
        if status_message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=status_chat_id,
                    message_id=status_message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                return
            except Exception:
                logger.debug("edit after prep failed", exc_info=True)
        await context.bot.send_message(
            chat_id=status_chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
            message_thread_id=status_thread_id,
        )
        return

    human_retry = (
        result.code == "datadome_challenge"
        and vinted_actor.local_checkout_mode_enabled()
        and intent.requester_chat_id is not None
    )
    if human_retry:
        purchase_intents.mark_awaiting_confirm(
            intent.id, intent.requester_chat_id, config.purchase_intents_db_path
        )
    else:
        purchase_intents.mark_failed(intent.id, config.purchase_intents_db_path)
    if result.ok and result.checkout_url and not checkout_ready:
        result_message = (
            "Playwright повідомив про checkout, але Vinted повернув URL сторінки лоту. "
            "Безпечне посилання на оплату не створено. "
        ) + result.message
    else:
        result_message = result.message
    fail = (
        f"❌ Не вдалось підготувати оплату #{intent.id}\n"
        f"Причина: {html.escape(result_message)}\n\n"
        "Checkout не відкрився, оплату не запускали."
    )
    # A failed checkout must never look like a successful Buy action that
    # simply opens the listing. Show the failure details without a listing CTA.
    fail += "\n\nПридбання не підготовлено. Перехід на сторінку оголошення не виконано."
    fail += _timing_summary(result)
    markup = (
        InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔄 Перевірити після ручної перевірки",
                        callback_data=f"buy:retry:{intent.id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "❌ Скасувати checkout", callback_data=f"buy:no:{intent.id}"
                    )
                ],
            ]
        )
        if human_retry
        else None
    )
    if status_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=status_chat_id,
                message_id=status_message_id,
                text=fail,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return
        except Exception:
            pass
    await context.bot.send_message(
        chat_id=status_chat_id,
        text=fail,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
        message_thread_id=status_thread_id,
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

    if action == "retry":
        if intent.requester_chat_id and intent.requester_chat_id != requester:
            await query.answer("Повторити може лише той, хто запустив checkout.", show_alert=True)
            return
        # This is intentionally human-triggered after the person completes the
        # challenge in visible Chrome. The bot never accepts or solves CAPTCHA.
        action = "prep"

    if action in {"prep", "ask", "yes", "pay", "retry"} and intent.platform.lower() != "vinted":
        await query.answer(
            "eBay-покупку та sniping вимкнено. Відкрийте лот на eBay вручну.",
            show_alert=True,
        )
        return

    if action == "pay":
        if intent.requester_chat_id and intent.requester_chat_id != requester:
            await query.answer(
                "Підтвердити оплату може лише той, хто запустив checkout.",
                show_alert=True,
            )
            return
        if intent.status not in {
            purchase_intents.STATUS_CONFIRMED,
            purchase_intents.STATUS_AWAITING_CONFIRM,
        }:
            await query.answer(f"Checkout має статус «{intent.status}»", show_alert=True)
            return
        buyer_chat, buyer_err = _resolve_prep_chat_id(config, requester, intent)
        if buyer_chat is None:
            await query.answer(buyer_err[:180], show_alert=True)
            return
        result = await vinted_actor.confirm_checkout_payment(
            str(intent.id),
            requester_chat_id=buyer_chat,
            item_url=intent.url,
        )
        if result.ok:
            purchase_intents.mark_payment_started(
                intent.id, config.purchase_intents_db_path
            )
            await query.answer("Pay натиснуто")
            await query.edit_message_text(
                f"✅ Pay натиснуто для #{intent.id}.\n\n"
                f"{html.escape(result.message)}",
                parse_mode="HTML",
                reply_markup=None,
            )
        else:
            await query.answer(result.message[:180], show_alert=True)
        return

    if action == "prep":
        if intent.platform.lower() != "vinted":
            await query.answer("Checkout-prep лише для Vinted", show_alert=True)
            return
        if intent.status not in {
            purchase_intents.STATUS_OFFERED,
            purchase_intents.STATUS_AWAITING_CONFIRM,
        }:
            await query.answer(f"Вже «{intent.status}»", show_alert=True)
            return
        buyer_chat, buyer_err = _resolve_prep_chat_id(config, requester, intent)
        if buyer_chat is None:
            await query.answer(buyer_err[:180], show_alert=True)
            return
        purchase_intents.mark_awaiting_confirm(
            intent_id, requester, config.purchase_intents_db_path
        )
        await query.answer("Готую checkout…")
        # Purchase status stays where the listing was posted. This avoids a
        # hidden DM-only checkout flow and preserves the source forum topic.
        status_chat = query.message.chat_id if query.message else requester
        status_thread_id = getattr(query.message, "message_thread_id", None)
        prefs_block = _prefs_status_block(config, buyer_chat, intent)
        try:
            status = await context.bot.send_message(
                chat_id=status_chat,
                text=(
                    f"⏳ Готую оплату на Vinted…\n"
                    f"{intent.title or intent.item_id}\n"
                    "Бот відкриє лот сесією покупця через residential-пул "
                    "(Mac — лише резерв), "
                    "підставить оплату/доставку з налаштувань і залишить "
                    "checkout відкритим до другого підтвердження."
                    f"{prefs_block}"
                ),
                message_thread_id=status_thread_id,
            )
        except Exception:
            logger.exception("Could not post Vinted checkout status to %s", status_chat)
            await query.answer("Не вдалося надіслати статус checkout", show_alert=True)
            return

        await _run_vinted_prep(
            context,
            chat_id=buyer_chat,
            intent=intent,
            status_chat_id=status_chat,
            status_message_id=status.message_id,
            status_thread_id=status_thread_id,
        )
        return

    if action == "ask":
        if intent.status not in {
            purchase_intents.STATUS_OFFERED,
            purchase_intents.STATUS_AWAITING_CONFIRM,
        }:
            await query.answer(f"Вже «{intent.status}»", show_alert=True)
            return
        # Vinted + prep: одразу checkout, без зайвого confirm у DM
        if intent.platform.lower() == "vinted":
            from telegram_poster import vinted_checkout_prep_enabled

            if vinted_checkout_prep_enabled():
                buyer_chat, buyer_err = _resolve_prep_chat_id(
                    config, requester, intent
                )
                if buyer_chat is None:
                    await query.answer(buyer_err[:180], show_alert=True)
                    return
                purchase_intents.mark_awaiting_confirm(
                    intent_id, requester, config.purchase_intents_db_path
                )
                await query.answer("Готую checkout…")
                prefs_block = _prefs_status_block(config, buyer_chat, intent)
                status_chat = query.message.chat_id if query.message else requester
                status_thread_id = getattr(query.message, "message_thread_id", None)
                status = await context.bot.send_message(
                    chat_id=status_chat,
                    text=f"⏳ Готую оплату на Vinted…{prefs_block}",
                    message_thread_id=status_thread_id,
                )
                await _run_vinted_prep(
                    context,
                    chat_id=buyer_chat,
                    intent=intent,
                    status_chat_id=status_chat,
                    status_message_id=status.message_id,
                    status_thread_id=status_thread_id,
                )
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
        if intent.platform.lower() == "vinted":
            from telegram_poster import vinted_checkout_prep_enabled

            if vinted_checkout_prep_enabled():
                buyer_chat, buyer_err = _resolve_prep_chat_id(
                    config, requester, intent
                )
                if buyer_chat is None:
                    await query.edit_message_text(f"❌ {buyer_err}")
                    return
                await query.edit_message_text(
                    f"⏳ Готую оплату на Vinted…{_prefs_status_block(config, buyer_chat, intent)}"
                )
                await _run_vinted_prep(
                    context,
                    chat_id=buyer_chat,
                    intent=intent,
                    status_chat_id=query.message.chat_id if query.message else requester,
                    status_message_id=query.message.message_id if query.message else None,
                    status_thread_id=getattr(query.message, "message_thread_id", None),
                )
                return
        purchase_intents.mark_confirmed(intent_id, config.purchase_intents_db_path)
        await query.edit_message_text(
            f"✅ Купівлю #{intent_id} підтверджено.\n\n"
            f"{intent.platform} · {intent.title or intent.item_id} · "
            f"{intent.price:g} {intent.currency}\n\n"
            "Виконання оплати для цієї платформи ще не підключене "
            "(eBay buy.order). Intent збережено зі статусом confirmed.",
            disable_web_page_preview=True,
        )
        return

    if action == "no":
        if intent.platform.lower() == "vinted":
            await vinted_actor.cancel_checkout(str(intent.id))
        purchase_intents.mark_cancelled(intent_id, config.purchase_intents_db_path)
        await query.edit_message_text(f"🚫 Купівлю #{intent_id} скасовано.")
        return


def register(application) -> None:
    application.add_handler(CallbackQueryHandler(purchase_callback, pattern=r"^buy:"))
