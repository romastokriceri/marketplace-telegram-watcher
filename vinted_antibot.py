"""Детекція hard Datadome/CF challenge vs нормальний SSR з Datadome JS."""

from __future__ import annotations

# Маркери живої auth/UI — сторінка з Datadome JS, але не challenge.
_AUTH_OK_MARKERS = (
    'data-testid="auth-select-type',
    "auth-select-type--login-email",
    "auth-select-type--register-email",
    'data-testid="auth--email"',
    'data-testid="header--login-button"',
    'name="username"',
    'name="email"',
    'type="email"',
    'autocomplete="username"',
    'autocomplete="email"',
    "product-item-id-",
    'data-testid="item-buy-button"',
)

# Лише hard challenge / interstitial (НЕ голий «datadome» у SSR).
_HARD_CHALLENGE_NEEDLES = (
    "geo.captcha",
    "cf-challenge",
    "challenge-platform",
    "cf-browser-verification",
    "please verify you are a human",
    "unusual traffic",
    "verify you are human",
    "attention required",
    "captcha-delivery.com",
    "dd.prod.captcha-delivery",
    "just a moment",
    "checking your browser",
    "access denied",
)


def html_looks_like_hard_challenge(html: str) -> bool:
    """True лише для challenge-сторінки, не для нормального SSR з Datadome JS."""
    low = (html or "").lower()
    if not low:
        return False
    if any(m in low for m in _AUTH_OK_MARKERS):
        return False
    if any(n in low for n in _HARD_CHALLENGE_NEEDLES):
        return True
    # Коротка порожня interstitial з datadome+captcha (без auth UI)
    if len(low) < 8000 and "datadome" in low and "captcha" in low:
        return True
    return False
