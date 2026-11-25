"""Vinted checkout-prep Telegram UX.

Vinted: buy:prep → Playwright (custodial session + residential proxy) →
Buy → persistent checkout. A second Telegram confirmation starts Pay.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import time
from dataclasses import replace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import mac_client
import purchase_intents
import vinted_accounts_ui
import vinted_actor
import vinted_accounts_db
import vinted_checkout_codes as checkout_codes
import vinted_login_flow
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
    can_pay: bool = False,
    payment_label: str = "✅ Підтвердити оплату",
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
    if not local_browser or can_pay:
        rows.append(
            [
                InlineKeyboardButton(
                    payment_label,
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


def _pay_enabled() -> bool:
    """Оплата кнопкою «Підтвердити» вмикається лише явно: VINTED_PAY_ON_CONFIRM=1."""
    return os.getenv("VINTED_PAY_ON_CONFIRM", "0").strip().lower() in {"1", "true", "yes", "on"}


def _money(cents: int, currency: str) -> str:
    return f"{cents / 100:.2f} {currency}".strip()


def _pay_cap_cents() -> int:
    """0 means no server-side cap; Telegram owner confirmation is still required."""
    try:
        return max(0, int(os.getenv("VINTED_PAY_MAX_CENTS", "2000") or "2000"))
    except ValueError:
        return 2000


def _pay_block_reason(
    result: vinted_actor.PrepareCheckoutResult, total_cents: int | None, currency: str
) -> str:
    if total_cents is None or not currency:
        return "Mac не повернув суму: фінальну оплату не показуємо."
    if not _pay_enabled():
        return "Фінальна оплата вимкнена на сервері (VINTED_PAY_ON_CONFIRM=0)."
    if not result.pay_armed:
        return "Mac-agent у безпечному режимі: потрібні ALLOW_PAY=1 і PAY_DRY=0."
    cap = _pay_cap_cents()
    if cap and total_cents > cap:
        return (
            f"Сума {_money(total_cents, currency)} більша за серверний ліміт "
            f"{_money(cap, currency)}."
        )
    return ""


def _local_ready_text(
    intent: purchase_intents.PurchaseIntent,
    result: vinted_actor.PrepareCheckoutResult,
    *,
    can_pay: bool,
    pay_block_reason: str = "",
) -> str:
    summary = result.summary or {}
    currency = summary.get("currency") or intent.currency
    lines = [
        f"✅ Checkout готовий · {html.escape(intent.title or intent.item_id)}",
        f"{intent.price:g} {html.escape(intent.currency)}",
        f"Регіон: Vinted {html.escape((result.domain or '').upper() or '—')}",
        "",
    ]
    if "total_cents" in summary:
        total = f"Разом до оплати: <b>{html.escape(_money(summary['total_cents'], currency))}</b>"
        if "shipping_cents" in summary:
            total += f" (доставка {html.escape(_money(summary['shipping_cents'], currency))})"
        lines.append(total)
    if summary.get("card_present") is True:
        last4 = summary.get("card_last4")
        lines.append(f"Картка: …{last4}" if last4 else "Картка: є")
    if summary.get("address_present") is True:
        lines.append("Доставка: адреса підтверджена у checkout Vinted")
    if summary.get("address_present") is False:
        lines.append("⚠️ Адреси доставки в акаунті немає")
    if summary.get("delivery_label"):
        lines.append(f"Спосіб доставки: {html.escape(str(summary['delivery_label']))}")
    lines.append("")
    lines.append(html.escape(result.message))
    lines.append(html.escape(_timing_summary(result)).strip())
    if can_pay:
        lines.append(
            "\nПеревірте суму, доставку й картку. «Оплатити» один раз натисне Pay у цій самій сесії Mac."
        )
    elif pay_block_reason:
        lines.append(f"\n⚠️ {pay_block_reason}")
    else:
        lines.append(
            "\nMac не повернув суму: перевірте checkout у Chrome на Mac й оплатіть там."
        )
    return "\n".join(line for line in lines if line is not None).strip()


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


def _observed_checkout_summary(result: vinted_actor.PrepareCheckoutResult) -> str:
    """Safe partial checkout facts to show even if preparation stopped.

    A delivery/card safety guard may intentionally stop before ``checkout_ready``.
    The amount already rendered by Vinted is still useful to the buyer, but it
    must be clearly labelled as observed rather than approved for payment.
    """
    summary = result.summary or {}
    currency = str(summary.get("currency") or "")
    lines: list[str] = []
    total = summary.get("total_cents")
    if isinstance(total, int) and total >= 0 and currency:
        text = f"Побачена сума в checkout: <b>{html.escape(_money(total, currency))}</b>"
        shipping = summary.get("shipping_cents")
        if isinstance(shipping, int) and shipping >= 0:
            text += f" (доставка {html.escape(_money(shipping, currency))})"
        lines.append(text)
    if summary.get("address_present") is False:
        lines.append("⚠️ Адресу доставки не підтверджено")
    if summary.get("card_present") is False:
        lines.append("⚠️ Картку не підтверджено")
    return ("\n\n" + "\n".join(lines)) if lines else ""


def _operator_buyer_chat_label(
    config: Config,
    intent: purchase_intents.PurchaseIntent,
    resolved_buyer_chat_id: int | None = None,
) -> str:
    """Safe, useful chat identifier for operator alerts.

    Old intents created before the current callback flow can have no requester.
    The checkout itself, however, has already resolved the buyer account.  Never
    emit a confusing ``None`` in an alert when one of those identifiers exists.
    """
    for value in (
        resolved_buyer_chat_id,
        intent.requester_chat_id,
        config.owner_client_chat_id,
        config.owner_chat_id,
    ):
        if value is not None:
            return str(value)
    return "невідомий"


def _prefs_status_block(
    config: Config, buyer_chat_id: int, intent: purchase_intents.PurchaseIntent
) -> str:
    if vinted_actor.local_checkout_mode_enabled():
        return ""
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
            result.persistent_browser
            and (
                result.checkout_id == str(intent.id)
                # Mac-агент видає власний checkout_id (контракт), він не обов'язково збігається з intent.id
                or (result.local_browser and bool(result.checkout_id))
            )
        )

    if checkout_ready:
        purchase_intents.mark_confirmed(intent.id, config.purchase_intents_db_path)
        can_pay = False
        if result.local_browser:
            summary = result.summary or {}
            total = summary.get("total_cents")
            currency = summary.get("currency") or intent.currency
            purchase_intents.save_checkout(
                intent.id, result.checkout_id, total, currency or "",
                config.purchase_intents_db_path,
            )
            pay_block_reason = _pay_block_reason(result, total, currency or "")
            can_pay = total is not None and bool(currency) and not pay_block_reason
            text = _local_ready_text(
                intent, result, can_pay=can_pay, pay_block_reason=pay_block_reason
            )
        else:
            text = (
                f"✅ Checkout готовий · {html.escape(intent.title or intent.item_id)}\n"
                f"{intent.price:g} {html.escape(intent.currency)}\n\n"
                f"{html.escape(result.message)}\n\n"
                f"{html.escape(_timing_summary(result))}"
                "Checkout залишено у постійному браузері. Перевірте суму й доставку, "
                "потім підтвердьте оплату кнопкою нижче."
            )
        markup = _pay_keyboard(
            result.checkout_url,
            intent.url,
            intent_id=intent.id,
            persistent_browser=result.persistent_browser,
            local_browser=result.local_browser,
            can_pay=can_pay,
            payment_label=(
                f"💳 Оплатити {_money(int(total), str(currency))}" if can_pay else "✅ Підтвердити оплату"
            ),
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

    local_mode = vinted_actor.local_checkout_mode_enabled()
    info = (
        checkout_codes.describe_prepare(result.code, result.message, result.summary)
        if local_mode
        else None
    )
    human_retry = (
        result.code == "datadome_challenge"
        and local_mode
        and intent.requester_chat_id is not None
    )
    if human_retry:
        purchase_intents.mark_awaiting_confirm(
            intent.id, intent.requester_chat_id, config.purchase_intents_db_path
        )
    elif info is not None and info.recoverable:
        # Після повторного входу, паузи чи додавання адреси «Придбати» має спрацювати знову,
        # тому intent лишається awaiting_confirm, а не failed.
        pass
    else:
        purchase_intents.mark_failed(intent.id, config.purchase_intents_db_path)
    if result.ok and result.checkout_url and not checkout_ready:
        result_message = (
            "Playwright повідомив про checkout, але Vinted повернув URL сторінки лоту. "
            "Безпечне посилання на оплату не створено. "
        ) + result.message
    elif info is not None:
        result_message = info.message
    else:
        result_message = result.message
    fail = (
        f"❌ Не вдалось підготувати оплату #{intent.id}\n"
        f"Причина: {html.escape(result_message)}\n\n"
        "Checkout не відкрився, оплату не запускали."
    )
    if info is not None and info.next_step:
        fail += f"\n\n{html.escape(info.next_step)}"
    # A failed checkout must never look like a successful Buy action that
    # simply opens the listing. Show the failure details without a listing CTA.
    fail += "\n\nПридбання не підготовлено. Перехід на сторінку оголошення не виконано."
    fail += _observed_checkout_summary(result)
    fail += _timing_summary(result)
    await _notify_operators(
        context.bot,
        config,
        f"🚨 Збій підготовки покупки #{intent.id}\n"
        f"Код: <code>{html.escape(str(result.code or '?'))}</code>\n"
        f"Причина: {html.escape(str(result_message)[:200])}\n"
        f"Лот: {html.escape(intent.title or str(intent.item_id))}\n"
        f"Чат покупця: {_operator_buyer_chat_label(config, intent, chat_id)}\n"
        f"Mac-акаунт checkout: <code>{html.escape(vinted_accounts_db.client_account_id(chat_id))}</code> "
        "(має збігатися з акаунтом, під яким робили Connect)",
    )
    rows: list[list[InlineKeyboardButton]] = []
    short_domain = vinted_actor._domain_from_item_url(intent.url)
    # Кнопка повтору входу працює лише в особистому чаті покупця (account_callback
    # перевіряє доступ за chat_id чату, де натиснули); у групі лишається текст.
    if (
        info is not None
        and result.code in {"login_required", "account_login_required"}
        and short_domain
        and status_chat_id == chat_id
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    "🔁 Повторити вхід на Mac",
                    callback_data=f"account:vinted:retry:{short_domain}",
                )
            ]
        )
    if human_retry:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔄 Перевірити після ручної перевірки",
                    callback_data=f"buy:retry:{intent.id}",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "❌ Скасувати checkout", callback_data=f"buy:no:{intent.id}"
                )
            ]
        )
    markup = InlineKeyboardMarkup(rows) if rows else None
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
        # The retry follows a human action in visible Chrome.  A DataDome
        # result puts the server account in ``needs_human``; blindly changing
        # that to logged_in would turn a failed challenge into a checkout.
        # Instead, ask the same Mac profile whether the person actually
        # completed it, and proceed only on an affirmative session check.
        buyer_chat, buyer_err = _resolve_prep_chat_id(config, requester, intent)
        short_domain = vinted_actor._domain_from_item_url(intent.url)
        host = vinted_accounts_db.host_for_short(short_domain or "")
        if buyer_chat is None:
            await query.answer(buyer_err[:180], show_alert=True)
            return
        if host is None:
            await query.answer("Не вдалося визначити регіон Vinted для перевірки.", show_alert=True)
            return
        await query.answer("Перевіряю сесію у Chrome на Mac…")
        checked = await vinted_login_flow.run_check(
            buyer_chat, host, db_path=config.accounts_db_path
        )
        if not checked.ok:
            await query.answer(f"Сесію не підтверджено: {checked.message}"[:190], show_alert=True)
            return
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
        if vinted_actor.local_checkout_mode_enabled():
            await _handle_local_pay(query, context, config, intent)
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
                    + (
                        "Mac відкриє лот у профілі акаунта Vinted і зупиниться "
                        "перед оплатою. Адресу й картку беремо з акаунта Vinted."
                        if vinted_actor.local_checkout_mode_enabled()
                        else "Бот відкриє лот сесією покупця через residential-пул "
                        "(Mac — лише резерв), "
                        "підставить оплату/доставку з налаштувань і залишить "
                        "checkout відкритим до другого підтвердження."
                    )
                    + f"{prefs_block}"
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
        if intent.status in purchase_intents.PAYMENT_STARTED_STATUSES or intent.pay_attempted_at:
            await query.answer(
                "Оплату вже запускали: скасувати checkout тут не можна. "
                "Перевірте замовлення в акаунті Vinted.",
                show_alert=True,
            )
            return
        if intent.platform.lower() == "vinted":
            await vinted_actor.cancel_checkout(intent.checkout_id or str(intent.id))
        purchase_intents.mark_cancelled(intent_id, config.purchase_intents_db_path)
        await query.edit_message_text(f"🚫 Купівлю #{intent_id} скасовано.")
        return


async def _handle_local_pay(query, context, config: Config, intent) -> None:
    """«Підтвердити оплату» для checkout, відкритого на Mac. Рівно одна спроба на intent."""
    if not _pay_enabled():
        await query.answer(
            "Оплата вимкнена (VINTED_PAY_ON_CONFIRM=0). Оплатіть самі в Chrome на Mac.",
            show_alert=True,
        )
        return
    if intent.status in purchase_intents.PAYMENT_STARTED_STATUSES or intent.pay_attempted_at:
        await query.answer(
            "Оплату вже запускали. Повторно оплачувати не можна: перевірте акаунт Vinted.",
            show_alert=True,
        )
        return
    if intent.status not in {
        purchase_intents.STATUS_CONFIRMED,
        purchase_intents.STATUS_AWAITING_CONFIRM,
    }:
        await query.answer(f"Checkout має статус «{intent.status}»", show_alert=True)
        return
    if (
        not intent.checkout_id
        or intent.expected_total_cents is None
        or not intent.expected_currency
    ):
        await query.answer(
            "Суму checkout не підтверджено. Натисніть «Придбати» ще раз.", show_alert=True
        )
        return
    _pay_cap = _pay_cap_cents()
    if _pay_cap > 0 and int(intent.expected_total_cents) > _pay_cap:
        await query.answer(
            f"Сума {int(intent.expected_total_cents) / 100:.2f} {intent.expected_currency} "
            f"більша за ліміт {_pay_cap / 100:.2f}. Оплатіть самі в Chrome на Mac.",
            show_alert=True,
        )
        return
    if not purchase_intents.claim_pay(intent.id, config.purchase_intents_db_path):
        await query.answer("Оплату вже запускали.", show_alert=True)
        return
    await query.answer("Виконую оплату…")
    message = query.message
    chat_id = message.chat_id if message else 0
    message_id = message.message_id if message else 0
    try:
        await query.edit_message_text(
            f"⏳ Виконую оплату #{intent.id}… Не натискайте повторно.",
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:
        logger.debug("could not clear pay buttons", exc_info=True)
    vinted_accounts_ui.spawn(
        context.application.bot_data,
        _run_vinted_pay(context.bot, config, intent, chat_id=chat_id, message_id=message_id),
    )


_PAY_OK_CODES = frozenset({"order_confirmed", "already_paid", "would_click"})


async def _notify_operators(bot, config: Config, text: str) -> None:
    """Повідомлення адмінам про збій покупки. Без паролів, cookies і посилань."""
    try:
        import access

        try:
            from telegram_bot import ADMIN_ROLES
        except Exception:  # noqa: BLE001
            ADMIN_ROLES = ("owner", "owner_client")
        admins = {
            u.chat_id
            for u in access.list_users(config.access_db_path)
            if u.active and u.role in ADMIN_ROLES
        }
    except Exception:  # noqa: BLE001
        logger.exception("could not list operators for purchase alert")
        return
    for admin_chat_id in sorted(admins):
        try:
            await bot.send_message(chat_id=admin_chat_id, text=text, parse_mode="HTML")
        except Exception:  # noqa: BLE001
            logger.exception("could not notify operator %s about purchase failure", admin_chat_id)


async def _run_vinted_pay(
    bot, config: Config, intent, *, chat_id: int, message_id: int
) -> None:
    """Один виклик pay() на Mac; результат визначає статус і текст. Клік не повторюється."""
    try:
        result = await asyncio.to_thread(
            mac_client.pay,
            intent.checkout_id,
            int(intent.expected_total_cents),
            intent.expected_currency,
        )
    except Exception as exc:  # noqa: BLE001 - невідомо, чи дійшов запит: не повторюємо
        logger.error("Vinted pay call failed: %s", type(exc).__name__)
        result = {"ok": False, "code": "agent_error", "maybe_sent": True}
    code = str(result.get("code") or "")
    if result.get("ok") is True and code in ("", "ok"):
        code = "pay_clicked_unverified"  # успіх без відомого коду: підтвердження немає
    info = checkout_codes.describe_pay(code, bool(result.get("maybe_sent")))
    if info.release:
        purchase_intents.release_pay(
            intent.id, info.status, info.code, config.purchase_intents_db_path
        )
    else:
        purchase_intents.finish_pay(
            intent.id, info.status, info.code, config.purchase_intents_db_path
        )
    logger.info("Vinted pay #%s: code=%s status=%s", intent.id, info.code, info.status)
    if info.code not in _PAY_OK_CODES:
        await _notify_operators(
            bot,
            config,
            f"🚨 Збій оплати #{intent.id}\n"
            f"Код: <code>{html.escape(info.code)}</code> · статус: {html.escape(info.status)}\n"
            f"Лот: {html.escape(intent.title or str(intent.item_id))}\n"
            f"Чат покупця: {_operator_buyer_chat_label(config, intent)}",
        )
    text = f"{html.escape(info.message)}\n\n#{intent.id} · {html.escape(intent.title or intent.item_id)}"
    markup = None
    if info.show_cancel:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("❌ Скасувати checkout", callback_data=f"buy:no:{intent.id}")]]
        )
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text,
            parse_mode="HTML", reply_markup=markup,
        )
    except Exception:
        logger.debug("edit after pay failed", exc_info=True)
        try:
            await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup
            )
        except Exception:
            logger.exception("could not report pay result for intent %s", intent.id)


def register(application) -> None:
    application.add_handler(CallbackQueryHandler(purchase_callback, pattern=r"^buy:"))
