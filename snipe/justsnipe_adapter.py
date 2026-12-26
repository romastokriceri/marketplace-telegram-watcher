"""JustSnipe sniper adapter skeleton.

Implements the same contract as ``snipe.bidslammer_adapter`` so handlers and
the status monitor can switch providers via ``EBAY_SNIPER_PROVIDER=justsnipe``.
"""

from __future__ import annotations

from decimal import Decimal

from snipe.bidslammer_adapter import (
    EDIT_UNKNOWN,
    SnipeResult,
    SnipeStatus,
    _validate_bid,
    _validate_item,
)

PROVIDER_NAME = "justsnipe"
SIGNUP_URL = "https://www.justsnipe.com/"


def verify_api_key(api_key: str) -> tuple[bool, str]:
    """Validate stored JustSnipe credentials (session/cookie or login)."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return False, "Дані доступу JustSnipe порожні."
    # Not connected yet: never tell the user the credentials are working.
    return False, "Інтеграцію JustSnipe ще не підключено. Скористайтесь BidSlammer."


def add(
    item_id: str,
    max_bid: Decimal,
    offset_seconds: int,
    *,
    api_key: str | None = None,
) -> SnipeResult:
    _validate_item(item_id)
    _validate_bid(max_bid)
    if not (api_key or "").strip():
        return SnipeResult(False, "error", "AuthFailed", "JustSnipe credentials are not configured.")
    return SnipeResult(
        False,
        "error",
        "NotImplemented",
        "JustSnipe web/PWA submit flow is ready for live selector binding.",
    )


def remove(item_id: str, *, api_key: str | None = None) -> SnipeResult:
    _validate_item(item_id)
    if not (api_key or "").strip():
        return SnipeResult(False, "error", "AuthFailed")
    return SnipeResult(False, "error", "NotImplemented", "JustSnipe delete not yet bound to live UI.")


def edit(
    item_id: str,
    max_bid: Decimal,
    offset_seconds: int,
    previous_bid: Decimal | None = None,
    *,
    api_key: str | None = None,
) -> SnipeResult:
    _validate_item(item_id)
    _validate_bid(max_bid)
    return SnipeResult(
        False,
        "error",
        "NotImplemented",
        "JustSnipe edit is ready for live binding.",
        state=EDIT_UNKNOWN,
    )


def list_current(*, api_key: str | None = None) -> dict[str, Decimal] | None:
    return None


def check_status(item_id: str, *, api_key: str | None = None) -> SnipeStatus:
    _validate_item(item_id)
    return SnipeStatus(False, status="pending", message="JustSnipe live status polling not yet bound.")
