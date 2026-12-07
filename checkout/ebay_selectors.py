"""Selectors and URL helpers for eBay Buy It Now + Checkout automation."""

from __future__ import annotations

import re
from urllib.parse import urlparse

EBAY_SUPPORTED_HOSTS = {
    "ebay.de": "de",
    "ebay.co.uk": "uk",
    "ebay.com": "us",
    "ebay.fr": "fr",
    "ebay.it": "it",
    "ebay.es": "es",
    "ebay.at": "at",
    "ebay.ch": "ch",
    "ebay.pl": "pl",
}

EBAY_DOMAIN_RE = re.compile(r"ebay\.(?:de|co\.uk|com|fr|it|es|at|ch|pl)")
EBAY_ITEM_PATH_RE = re.compile(r"/itm/(?:[^/?]+/)?(\d{9,15})")

# Buy It Now / Sofort-Kaufen button on /itm/<id>
EBAY_BUY_NOW_SELECTORS: tuple[str, ...] = (
    "#binBtn_btn_1",
    "#binBtn_btn",
    "[data-testid='x-bin-action'] a",
    "[data-testid='x-bin-action'] button",
    "a[id^='binBtn']",
    "button[id^='binBtn']",
    "a:has-text('Buy It Now')",
    "button:has-text('Buy It Now')",
    "a:has-text('Sofort-Kaufen')",
    "button:has-text('Sofort-Kaufen')",
    "a:has-text('Achat immédiat')",
    "button:has-text('Achat immédiat')",
    "a:has-text('Compralo subito')",
    "button:has-text('Compralo subito')",
    "a:has-text('¡Cómpralo ya!')",
    "button:has-text('¡Cómpralo ya!')",
)

# Optional protection plan / guest-checkout modal skip buttons
EBAY_CONTINUE_SELECTORS: tuple[str, ...] = (
    "button[data-testid='vas-no-thanks']",
    "button:has-text('No thanks')",
    "button:has-text('Nein, danke')",
    "button:has-text('Non, merci')",
    "button:has-text('Go to checkout')",
    "button:has-text('Zur Kasse')",
)

# Final Pay button on pay.ebay.* /rxo
EBAY_PAY_SCREEN_SELECTORS: tuple[str, ...] = (
    "button[data-test-id='CONFIRM_AND_PAY_BUTTON']",
    "[data-test-id='CONFIRM_AND_PAY_BUTTON'] button",
    "#cta-btn",
    "button:has-text('Confirm and pay')",
    "button:has-text('Kaufen und bezahlen')",
    "button:has-text('Zahlungspflichtig bestellen')",
    "button:has-text('Confirmer et payer')",
    "button:has-text('Conferma e paga')",
    "button:has-text('Confirmar y pagar')",
)

# Summary / total / shipping / payment selectors on eBay checkout
EBAY_TOTAL_SELECTORS: tuple[str, ...] = (
    "[data-test-id='TOTAL'] [data-test-id='AMOUNT']",
    "[data-test-id='ORDER_TOTAL'] [data-test-id='AMOUNT']",
    ".order-summary-total .amount",
    "[data-test-id='TOTAL']",
)

EBAY_SHIPPING_SELECTORS: tuple[str, ...] = (
    "[data-test-id='SHIPPING'] [data-test-id='AMOUNT']",
    "[data-test-id='SHIPPING_COST']",
    ".shipping-amount",
)

EBAY_PAYMENT_SELECTORS: tuple[str, ...] = (
    "[data-test-id='PAYMENT_METHOD']",
    "[data-test-id='PAYMENT_INSTRUMENT_DETAILS']",
    ".payment-method-details",
)

EBAY_ADDRESS_SELECTORS: tuple[str, ...] = (
    "[data-test-id='SHIPPING_ADDRESS']",
    ".shipping-address-details",
)

EBAY_COOKIE_ACCEPT_SELECTORS: tuple[str, ...] = (
    "#gdpr-banner-accept",
    "button#gdpr-banner-accept",
    "button:has-text('Accept all')",
    "button:has-text('Alle akzeptieren')",
)

EBAY_LOGGED_IN_SELECTORS: tuple[str, ...] = (
    ".gh-identity-signed-in",
    "[data-testid='gh-user-menu']",
    "#gh-ug",
    "button#gh-ug",
    "#gh-eb-My",
)

EBAY_SIGNIN_SELECTORS: tuple[str, ...] = (
    ".gh-identity-signed-out-unrecognized",
    ".gh-identity a[href*='SignIn']",
    ".gh-identity a[href*='signin.ebay']",
    "#gh-ug a[href*='signin']",
    "a[href*='signin.ebay.']",
    "#signin-form",
    "input#userid",
)


EBAY_PROFILE_DOMAIN = "ebay"


def normalize_ebay_host(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    host = value.strip().lower().removeprefix("www.")
    if host == EBAY_PROFILE_DOMAIN:
        return host
    return host if host in EBAY_SUPPORTED_HOSTS else None


def host_from_ebay_item_url(item_url: str) -> str | None:
    try:
        parsed = urlparse(item_url)
    except Exception:
        return None
    if parsed.scheme != "https":
        return None
    if not EBAY_ITEM_PATH_RE.search(parsed.path or ""):
        return None
    return normalize_ebay_host(parsed.hostname or "")


def market_to_ebay_host(market: str) -> str:
    m = (market or "de").strip().lower()
    for host, code in EBAY_SUPPORTED_HOSTS.items():
        if code == m:
            return host
    return "ebay.de"
