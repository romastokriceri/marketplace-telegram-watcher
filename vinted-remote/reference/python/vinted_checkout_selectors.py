"""Селектори Vinted checkout (Buy → екран оплати). Self-heal через nightly.

Останній клік Pay робить людина на сайті; бот лише доводить до цього екрану.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Кандидати по черзі (data-testid крихкі — nightly може запропонувати новий).
BUY_BUTTON_SELECTORS: list[str] = [
    "[data-testid='item-buy-button']",
    "[data-testid='buy-now-button']",
    "[data-testid='item-sidebar-buy-button']",
    "button[data-testid*='buy']",
    "a[data-testid*='buy']",
    "button:has-text('Buy now')",
    "button:has-text('Buy')",
    "button:has-text('Kaufen')",
    "button:has-text('Jetzt kaufen')",
    "button:has-text('Acheter')",
    "button:has-text('Acheter maintenant')",
    "button:has-text('Comprar')",
    "button:has-text('Comprar ahora')",
    "button:has-text('Acquista')",
    "button:has-text('Acquista ora')",
    "button:has-text('Kup teraz')",
    "button:has-text('Купить')",
]

# Ознака, що ми вже на екрані з кнопкою оплати (Pay ще НЕ тиснемо).
PAY_SCREEN_SELECTORS: list[str] = [
    "[data-testid='checkout-submit']",
    "[data-testid='pay-button']",
    "[data-testid='checkout-pay-button']",
    "button[data-testid*='pay']",
    "button:has-text('Pay')",
    "button:has-text('Pay now')",
    "button:has-text('Zahlen')",
    "button:has-text('Payer')",
    "button:has-text('Zapłać')",
    "button:has-text('Оплатить')",
]

HOME_DELIVERY_SELECTORS: list[str] = [
    "[data-testid*='home-delivery']",
    "[data-testid*='shipping-home']",
    "button:has-text('Home delivery')",
    "label:has-text('Home delivery')",
    "button:has-text('Livraison à domicile')",
    "label:has-text('Livraison à domicile')",
    "button:has-text('Lieferung nach Hause')",
    "label:has-text('Lieferung nach Hause')",
]

PICKUP_DELIVERY_SELECTORS: list[str] = [
    "[data-testid*='pickup']",
    "[data-testid*='parcel-point']",
    "[data-testid*='point-relais']",
    "button:has-text('Pickup point')",
    "label:has-text('Pickup point')",
    "button:has-text('Point Relais')",
    "label:has-text('Point Relais')",
    "button:has-text('Abholpunkt')",
    "label:has-text('Abholpunkt')",
]

EDIT_ADDRESS_SELECTORS: list[str] = [
    "[data-testid*='edit-address']",
    "[data-testid*='change-address']",
    "button:has-text('Change')",
    "button:has-text('Edit')",
    "button:has-text('Modifier')",
    "button:has-text('Ändern')",
    "a:has-text('Change address')",
    "a:has-text('Edit address')",
]

ADDRESS_NAME_SELECTORS: list[str] = [
    "input[name*='name' i]",
    "input[autocomplete='name']",
    "input[data-testid*='name']",
    "input[placeholder*='Name' i]",
]

ADDRESS_LINE_SELECTORS: list[str] = [
    "input[name*='address' i]",
    "input[autocomplete='street-address']",
    "input[data-testid*='address']",
    "input[placeholder*='Address' i]",
    "input[placeholder*='Street' i]",
]

ADDRESS_POSTAL_SELECTORS: list[str] = [
    "input[name*='postal' i]",
    "input[name*='zip' i]",
    "input[autocomplete='postal-code']",
    "input[data-testid*='postal']",
    "input[placeholder*='Postal' i]",
    "input[placeholder*='PLZ' i]",
]

ADDRESS_CITY_SELECTORS: list[str] = [
    "input[name*='city' i]",
    "input[autocomplete='address-level2']",
    "input[data-testid*='city']",
    "input[placeholder*='City' i]",
    "input[placeholder*='Ville' i]",
]

ADDRESS_PHONE_SELECTORS: list[str] = [
    "input[name*='phone' i]",
    "input[type='tel']",
    "input[autocomplete='tel']",
    "input[data-testid*='phone']",
]

PICKUP_SEARCH_SELECTORS: list[str] = [
    "input[placeholder*='Search' i]",
    "input[data-testid*='search']",
    "input[data-testid*='pickup']",
    "input[type='search']",
]

PENDING_CHECKOUT_SELECTORS: dict[str, "PendingCheckoutSelector"] = {}
PENDING_TTL_SECONDS = 7 * 24 * 3600


@dataclass
class PendingCheckoutSelector:
    id: str
    kind: str  # buy | pay_screen
    old_selector: str
    new_selector: str
    sample: str
    created_at: float


def has_recent_pending(kind: str) -> PendingCheckoutSelector | None:
    now = time.time()
    for pending in list(PENDING_CHECKOUT_SELECTORS.values()):
        if now - pending.created_at > PENDING_TTL_SECONDS:
            PENDING_CHECKOUT_SELECTORS.pop(pending.id, None)
            continue
        if pending.kind == kind:
            return pending
    return None


def create_pending(
    kind: str, old_selector: str, new_selector: str, sample: str = ""
) -> PendingCheckoutSelector:
    pending = PendingCheckoutSelector(
        id=uuid.uuid4().hex[:10],
        kind=kind,
        old_selector=old_selector,
        new_selector=new_selector,
        sample=sample[:200],
        created_at=time.time(),
    )
    PENDING_CHECKOUT_SELECTORS[pending.id] = pending
    return pending


def approve_pending(pending_id: str) -> PendingCheckoutSelector | None:
    pending = PENDING_CHECKOUT_SELECTORS.pop(pending_id, None)
    if pending is None:
        return None
    target = BUY_BUTTON_SELECTORS if pending.kind == "buy" else PAY_SCREEN_SELECTORS
    if pending.new_selector in target:
        target.remove(pending.new_selector)
    target.insert(0, pending.new_selector)
    logger.info(
        "Checkout selector approved kind=%s new=%s",
        pending.kind,
        pending.new_selector,
    )
    return pending


def propose_from_failure(
    kind: str, page_url: str, html_snippet: str, failed_selectors: list[str]
) -> PendingCheckoutSelector | None:
    """Груба евристика: шукає button/a з buy/pay у HTML, якщо всі кандидати впали."""
    if has_recent_pending(kind):
        return None
    import re

    if kind == "buy":
        patterns = [
            r'data-testid="([^"]*buy[^"]*)"',
            r'data-testid="([^"]*purchase[^"]*)"',
        ]
    else:
        patterns = [
            r'data-testid="([^"]*pay[^"]*)"',
            r'data-testid="([^"]*checkout[^"]*submit[^"]*)"',
        ]
    for pat in patterns:
        for match in re.finditer(pat, html_snippet, re.I):
            testid = match.group(1)
            new_sel = f"[data-testid='{testid}']"
            if new_sel in (BUY_BUTTON_SELECTORS if kind == "buy" else PAY_SCREEN_SELECTORS):
                continue
            old = failed_selectors[0] if failed_selectors else "-"
            return create_pending(kind, old, new_sel, sample=page_url)
    return None
