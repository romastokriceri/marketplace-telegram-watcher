"""Playwright: підставити checkout prefs перед кліком Pay."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import checkout_prefs
import vinted_checkout_selectors as checkout_sel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ApplyPrefsResult:
    ok: bool
    message: str
    """False = критичний збій (не клікати Pay). True = застосовано або нічого робити."""


async def _click_first_visible(page, selectors: list[str], *, timeout_ms: int = 2_500) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout_ms):
                await loc.click(timeout=3_000)
                return True
        except Exception:
            continue
    return False


async def _fill_first(page, selectors: list[str], value: str, *, timeout_ms: int = 2_000) -> bool:
    if not value.strip():
        return False
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout_ms):
                await loc.fill(value.strip(), timeout=3_000)
                return True
        except Exception:
            continue
    return False


async def _click_containing_text(page, needles: list[str], *, timeout_ms: int = 2_500) -> bool:
    """Клік по видимому елементу, чий текст містить один із needles (casefold)."""
    lowered = [n.casefold() for n in needles if n.strip()]
    if not lowered:
        return False
    candidates = page.locator(
        "button, a, label, [role='button'], [role='radio'], "
        "[data-testid*='shipping'], [data-testid*='delivery'], "
        "[data-testid*='payment'], [data-testid*='card']"
    )
    try:
        count = await candidates.count()
    except Exception:
        return False
    limit = min(count, 80)
    for i in range(limit):
        try:
            el = candidates.nth(i)
            if not await el.is_visible(timeout=400):
                continue
            text = (await el.inner_text(timeout=800) or "").casefold()
            if any(n in text for n in lowered):
                await el.click(timeout=3_000)
                return True
        except Exception:
            continue
    return False


def _identity_text(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


async def _click_exact_pickup_point(
    page,
    *,
    point_id: str,
    label: str,
    timeout_ms: int = 2_500,
) -> bool:
    """Click only the requested pickup point, never a nearest fallback."""
    wanted_id = _identity_text(point_id)
    wanted_label = _identity_text(label)
    if not wanted_id and not wanted_label:
        return False

    candidates = page.locator(
        "button, a, label, li, [role='option'], [role='radio'], "
        "[data-testid*='pickup'], [data-testid*='parcel-point'], "
        "[data-testid*='shipping-point']"
    )
    try:
        count = await candidates.count()
    except Exception:
        return False

    for i in range(min(count, 120)):
        try:
            el = candidates.nth(i)
            if not await el.is_visible(timeout=400):
                continue
            attrs = []
            for name in ("data-testid", "id", "value", "aria-label"):
                attrs.append(await el.get_attribute(name) or "")
            attrs.append(await el.inner_text(timeout=800) or "")
            haystack = _identity_text(" ".join(attrs))
            if wanted_id:
                # An ID is the strongest identity; do not accept a label-only
                # match when the operator supplied one.
                id_match = bool(
                    re.search(
                        rf"(?<![a-z0-9]){re.escape(wanted_id)}(?![a-z0-9])",
                        haystack,
                    )
                )
                label_match = not wanted_label or wanted_label in haystack
                if not (id_match and label_match):
                    continue
            elif wanted_label:
                # Without an ID require the complete saved label, not a
                # partial/nearest result.
                text = _identity_text(await el.inner_text(timeout=800) or "")
                aria = _identity_text(await el.get_attribute("aria-label") or "")
                if wanted_label not in {text, aria}:
                    continue
            await el.click(timeout=3_000)
            return True
        except Exception:
            continue
    return False


async def apply_checkout_prefs(page, prefs: checkout_prefs.CheckoutPrefs) -> ApplyPrefsResult:
    """На екрані checkout: delivery → address/pickup → картка last4.

    Повертає ok=False, якщо доставка не вибрана/не підтверджена або критичний
    крок не вдався (напр. немає картки ****last4) — тоді Pay не тиснемо.
    """
    if prefs is None or prefs.is_empty():
        return ApplyPrefsResult(
            False,
            "Не підтверджено спосіб доставки. У «Оплата і доставка» оберіть "
            "Home delivery або задайте точний Pickup point. Pay не натиснуто.",
        )

    if prefs.delivery_method not in checkout_prefs.DELIVERY_METHODS:
        return ApplyPrefsResult(
            False,
            "Спосіб доставки не вибраний. Оберіть Home delivery або точний "
            "Pickup point. Pay не натиснуто.",
        )

    notes: list[str] = []

    # 1) Home vs Pickup
    if prefs.delivery_method == checkout_prefs.DELIVERY_PICKUP:
        clicked = await _click_first_visible(
            page, checkout_sel.PICKUP_DELIVERY_SELECTORS, timeout_ms=2_000
        )
        if not clicked:
            clicked = await _click_containing_text(
                page, ["pickup", "point relais", "abhol", "punto de recogida", "punkt"]
            )
        if not clicked:
            return ApplyPrefsResult(
                False,
                "Не вдалося підтвердити режим Pickup у checkout. Pay не натиснуто.",
            )
        notes.append("pickup")
    else:
        clicked = await _click_first_visible(
            page, checkout_sel.HOME_DELIVERY_SELECTORS, timeout_ms=2_000
        )
        if not clicked:
            clicked = await _click_containing_text(
                page, ["home delivery", "domicile", "home", "lieferung nach hause"]
            )
        if not clicked:
            return ApplyPrefsResult(
                False,
                "Не вдалося підтвердити Home delivery у checkout. "
                "Щоб не відправити на неправильний пункт, Pay не натиснуто.",
            )
        notes.append("home")

    # 2) Address (home) — відкрити edit якщо треба
    if prefs.has_shipping() and prefs.delivery_method != checkout_prefs.DELIVERY_PICKUP:
        await _click_first_visible(
            page, checkout_sel.EDIT_ADDRESS_SELECTORS, timeout_ms=1_500
        )
        filled_any = False
        for value, sels in (
            (prefs.recipient_name, checkout_sel.ADDRESS_NAME_SELECTORS),
            (prefs.address_line, checkout_sel.ADDRESS_LINE_SELECTORS),
            (prefs.postal_code, checkout_sel.ADDRESS_POSTAL_SELECTORS),
            (prefs.city, checkout_sel.ADDRESS_CITY_SELECTORS),
            (prefs.phone, checkout_sel.ADDRESS_PHONE_SELECTORS),
        ):
            if await _fill_first(page, sels, value):
                filled_any = True
        # зберегти / continue після форми
        await _click_first_visible(
            page,
            [
                "button:has-text('Save')",
                "button:has-text('Speichern')",
                "button:has-text('Enregistrer')",
                "button:has-text('Continue')",
                "button:has-text('Continuer')",
                "button:has-text('Weiter')",
                "[data-testid*='submit']",
            ],
            timeout_ms=1_500,
        )
        notes.append("address:ok" if filled_any else "address:поля не знайдено")

    # 3) Pickup point — тільки точний збережений пункт, без nearest fallback
    if prefs.delivery_method == checkout_prefs.DELIVERY_PICKUP:
        point_id = (prefs.pickup_point_id or "").strip()
        point_label = (prefs.pickup_point_hint or "").strip()
        if not point_id and not point_label:
            return ApplyPrefsResult(
                False,
                "Для Pickup не задано точний пункт. Вкажіть ID або точну "
                "назву/адресу в «Оплата і доставка», або оберіть Home delivery. "
                "Pay не натиснуто.",
            )
        await _fill_first(
            page,
            checkout_sel.PICKUP_SEARCH_SELECTORS,
            point_label or point_id,
            timeout_ms=2_000,
        )
        matched = await _click_exact_pickup_point(
            page,
            point_id=point_id,
            label=point_label,
            timeout_ms=3_000,
        )
        if not matched:
            return ApplyPrefsResult(
                False,
                f"Точний Pickup point «{point_label or point_id}» не знайдено. "
                "Найближчий пункт не вибираю. Pay не натиснуто.",
            )
        notes.append("pickup_point:exact")

    # 4) Payment card by last4
    if prefs.has_payment():
        last4 = prefs.payment_last4
        patterns = [last4, f"****{last4}", f"*{last4}", f"••{last4}"]
        matched = await _click_containing_text(page, patterns, timeout_ms=3_000)
        if not matched:
            # radio / label біля тексту
            try:
                loc = page.get_by_text(re.compile(re.escape(last4))).first
                if await loc.is_visible(timeout=2_000):
                    await loc.click(timeout=3_000)
                    matched = True
            except Exception:
                pass
        if not matched:
            return ApplyPrefsResult(
                False,
                f"Картку ****{last4} на checkout не знайдено. "
                "Додайте її в Vinted або змініть last4 у «Оплата і доставка». "
                "Pay не натиснуто.",
            )
        notes.append(f"card:****{last4}")

    logger.info("apply_checkout_prefs domain=%s %s", prefs.domain, "; ".join(notes))
    return ApplyPrefsResult(True, "prefs: " + "; ".join(notes))
