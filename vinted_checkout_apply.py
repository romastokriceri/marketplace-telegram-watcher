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


async def apply_checkout_prefs(page, prefs: checkout_prefs.CheckoutPrefs) -> ApplyPrefsResult:
    """На екрані checkout: delivery → address/pickup → картка last4.

    Повертає ok=False лише коли prefs задані, але критичний крок не вдався
    (напр. немає картки ****last4) — тоді Pay не тиснемо.
    """
    if prefs is None or prefs.is_empty():
        return ApplyPrefsResult(True, "prefs порожні — дефолти Vinted")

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
        notes.append("pickup" if clicked else "pickup:не знайдено UI")
    else:
        clicked = await _click_first_visible(
            page, checkout_sel.HOME_DELIVERY_SELECTORS, timeout_ms=2_000
        )
        if not clicked:
            clicked = await _click_containing_text(
                page, ["home delivery", "domicile", "home", "lieferung nach hause"]
            )
        notes.append("home" if clicked else "home:UI вже/пропущено")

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

    # 3) Pickup point
    if prefs.delivery_method == checkout_prefs.DELIVERY_PICKUP:
        hint = " ".join(
            p
            for p in (prefs.pickup_point_hint, prefs.carrier_hint, prefs.city)
            if p and p.strip()
        ).strip()
        if hint:
            await _fill_first(page, checkout_sel.PICKUP_SEARCH_SELECTORS, hint)
            # клік по рядку зі збігом
            needles = [
                n
                for n in (
                    prefs.pickup_point_hint,
                    prefs.carrier_hint,
                    prefs.postal_code,
                    prefs.city,
                )
                if n and n.strip()
            ]
            matched = await _click_containing_text(page, needles, timeout_ms=3_000)
            if not matched and prefs.pickup_point_hint.strip():
                # fallback: будь-який видимий пункт зі списку
                matched = await _click_first_visible(
                    page,
                    [
                        "[data-testid*='pickup']",
                        "[data-testid*='parcel-point']",
                        "[data-testid*='shipping-point']",
                        "li[role='option']",
                    ],
                    timeout_ms=2_000,
                )
            if not matched:
                return ApplyPrefsResult(
                    False,
                    "Не знайдено пункт видачі за підказкою "
                    f"«{prefs.pickup_point_hint or hint}». Pay не натиснуто.",
                )
            notes.append("pickup_point:ok")
        else:
            return ApplyPrefsResult(
                False,
                "Для Pickup point задайте назву/адресу пункту в «Оплата і доставка».",
            )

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
