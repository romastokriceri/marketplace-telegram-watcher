"""Official BidSlammer API client.

The API key belongs to one BidSlammer account configured by the operator.  It
never passes through Telegram callbacks or messages.  BidSlammer documents
this API for Power Pack accounts; no browser automation or private endpoints
are used here.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from config import DEFAULT_MAX_BID_LIMIT

logger = logging.getLogger(__name__)

API_BASE = "https://api.bidslammer.com"
TIMEOUT_SECONDS = 15.0
# getUserItems returns at most 20 rows per page (documented maximum).
LIST_PAGE_SIZE = 20
LIST_MAX_PAGES = 10

# Outcomes of ``edit``; callers must map each one to DB state and user text.
EDIT_UPDATED = "updated"      # new bid is live at the provider
EDIT_UNCHANGED = "unchanged"  # old bid is still live, nothing was changed
EDIT_RESTORED = "restored"    # new bid refused, old bid was put back
EDIT_LOST = "lost"            # no snipe is live for the item any more
EDIT_UNKNOWN = "unknown"      # provider state could not be verified


@dataclass(frozen=True)
class SnipeResult:
    ok: bool
    status: str = ""
    error_code: str | None = None
    message: str = ""
    state: str = ""  # only set by ``edit``: one of the EDIT_* constants


@dataclass(frozen=True)
class SnipeStatus:
    terminal: bool
    won: bool = False
    status: str = "pending"
    message: str = ""
    error_code: str | None = None


def _api_key(api_key: str | None = None) -> str:
    key = (api_key if api_key is not None else os.getenv("BIDSLAMMER_API_KEY", "")).strip()
    if not key:
        raise PermissionError("BidSlammer API key is not configured")
    return key


def _validate_item(item_id: str) -> str:
    item_id = str(item_id).strip()
    if not re.fullmatch(r"\d{9,15}", item_id):
        raise ValueError("item_id must contain an eBay numeric item ID")
    return item_id


def _max_limit() -> Decimal:
    raw = os.getenv("EBAY_SNIPER_MAX_BID_LIMIT", "").strip()
    return Decimal(raw or DEFAULT_MAX_BID_LIMIT)


def _validate_bid(max_bid: Decimal | float | str) -> Decimal:
    bid = Decimal(max_bid).quantize(Decimal("0.01"))
    if bid < Decimal("0.01") or bid > _max_limit():
        raise ValueError("max_bid outside configured limit")
    return bid


def _validate_offset(offset_seconds: int) -> int:
    if not 1 <= int(offset_seconds) <= 15:
        raise ValueError("BidSlammer lead time must be between 1 and 15 seconds")
    return int(offset_seconds)


def _error_code(payload: Any, status_code: int | None = None) -> str:
    text = str(payload or "").lower()
    if status_code in {401, 403} or any(x in text for x in ("api key", "auth", "login")):
        return "AuthFailed"
    if status_code == 429 or "rate" in text:
        return "RateLimited"
    if any(x in text for x in ("ended", "not active", "ended auction")):
        return "ItemEnded"
    if any(x in text for x in ("minimum", "increment", "bid too low")):
        return "BidTooLow"
    if status_code and status_code >= 500:
        return "ServiceUnavailable"
    return "ProviderRejected"


def _call(
    method: str,
    *,
    api_key: str | None = None,
    **params: str | int | float,
) -> dict[str, Any]:
    """Call the documented GET API without ever logging the URL/API key."""
    payload = {"key": _api_key(api_key), **params}
    try:
        response = httpx.get(
            f"{API_BASE}/{method}", params=payload, timeout=TIMEOUT_SECONDS
        )
    except httpx.TimeoutException as exc:
        raise ConnectionError("BidSlammer timed out") from exc
    except httpx.HTTPError as exc:
        raise ConnectionError("BidSlammer network error") from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError(f"BidSlammer returned HTTP {response.status_code}, not JSON") from exc
    if isinstance(body, list):  # getUserItems answers with a bare JSON array
        body = {"items": body}
    if not isinstance(body, dict):
        raise RuntimeError("BidSlammer returned an unexpected response")
    body["_http_status"] = response.status_code
    return body


def _result(payload: dict[str, Any]) -> SnipeResult:
    status = str(payload.get("status") or payload.get("alert") or "")
    message = str(payload.get("short_message") or payload.get("message") or "")
    http_status = int(payload.get("_http_status") or 0)
    ok = http_status < 400 and status.upper() == "OK"
    if ok:
        return SnipeResult(True, status="scheduled", message=message)
    return SnipeResult(False, status=status or "error", error_code=_error_code(payload, http_status), message=message)


def add(
    item_id: str,
    max_bid: Decimal,
    offset_seconds: int,
    *,
    api_key: str | None = None,
) -> SnipeResult:
    """Schedule one snipe via the official ``addBid`` endpoint.

    BidSlammer accepts a 1..15 second lead time.  Values outside that range
    are rejected before contacting the provider, preventing a surprise bid.
    """
    item_id = _validate_item(item_id)
    bid = _validate_bid(max_bid)
    _validate_offset(offset_seconds)
    try:
        payload = _call(
            "addBid", api_key=api_key, item_no=item_id, bid=f"{bid:.2f}",
            delay=int(offset_seconds), enabled=1,
        )
    except PermissionError:
        return SnipeResult(False, "error", "AuthFailed")
    except ConnectionError:
        return SnipeResult(False, "error", "Network")
    except RuntimeError as exc:
        logger.warning("BidSlammer add unexpected response item=%s: %s", item_id, exc)
        return SnipeResult(False, "error", "ProviderRejected")
    result = _result(payload)
    logger.info("BidSlammer add item=%s result=%s", item_id, result.status)
    return result


def remove(item_id: str, *, api_key: str | None = None) -> SnipeResult:
    item_id = _validate_item(item_id)
    try:
        payload = _call("deleteBid", api_key=api_key, item_no=item_id)
    except PermissionError:
        return SnipeResult(False, "error", "AuthFailed")
    except ConnectionError:
        return SnipeResult(False, "error", "Network")
    except RuntimeError:
        return SnipeResult(False, "error", "ProviderRejected")
    result = _result(payload)
    logger.info("BidSlammer delete item=%s result=%s", item_id, result.status)
    return result


def list_current(*, api_key: str | None = None) -> dict[str, Decimal] | None:
    """Map ``item_no -> bid`` of snipes BidSlammer reports as pending/active.

    Returns ``None`` whenever the answer cannot be trusted (network error,
    auth error, unexpected shape, or more pages than we are willing to walk),
    because an incomplete list must never be read as "the snipe is gone".
    """
    found: dict[str, Decimal] = {}
    for page in range(LIST_MAX_PAGES):
        try:
            payload = _call(
                "getUserItems", api_key=api_key, filter="current",
                limit=LIST_PAGE_SIZE, offset=page * LIST_PAGE_SIZE,
            )
        except (PermissionError, ConnectionError, RuntimeError):
            return None
        if int(payload.get("_http_status") or 0) >= 400:
            return None
        items = payload.get("items")
        if not isinstance(items, list):
            return None
        for row in items:
            if not isinstance(row, dict):
                continue
            item_no = str(row.get("item_no") or "").strip()
            if not item_no:
                continue
            try:
                found[item_no] = Decimal(str(row.get("bid"))).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError, TypeError):
                found[item_no] = Decimal("0")
        if len(items) < LIST_PAGE_SIZE:
            return found
    return None


def edit(
    item_id: str,
    max_bid: Decimal,
    offset_seconds: int,
    previous_bid: Decimal | None = None,
    *,
    api_key: str | None = None,
) -> SnipeResult:
    """Change the max bid of an existing snipe without ever losing it silently.

    BidSlammer documents no atomic edit, and does not say what ``addBid``
    does for an item that already has a snipe, so we delete and re-add.
    Safeguards:
      * the new bid / lead time are validated *before* anything is deleted;
      * after a failed delete or add we ask ``getUserItems`` what is really
        live instead of guessing (a timeout may hide a successful call);
      * if the new bid is refused and ``previous_bid`` is known, it is
        re-added (rollback).
    The returned ``state`` is one of the EDIT_* constants.
    """
    item_id = _validate_item(item_id)
    new_bid = _validate_bid(max_bid)
    delay = _validate_offset(offset_seconds)
    previous = (
        Decimal(previous_bid).quantize(Decimal("0.01"))
        if previous_bid is not None else None
    )

    deleted = remove(item_id, api_key=api_key)
    if not deleted.ok:
        live = list_current(api_key=api_key)
        if live is None:
            return SnipeResult(
                False, deleted.status, deleted.error_code,
                "Could not confirm whether the previous snipe is still active.",
                state=EDIT_UNKNOWN,
            )
        if item_id in live:
            return SnipeResult(
                False, deleted.status, deleted.error_code, deleted.message,
                state=EDIT_UNCHANGED,
            )
        # The old snipe is already absent at the provider: go on and add.

    added = add(item_id, new_bid, delay, api_key=api_key)
    if added.ok:
        return SnipeResult(True, added.status, None, added.message, state=EDIT_UPDATED)

    # The add reported failure, but may still have been accepted (timeout).
    # Never re-add blindly: addBid on an item that already has a snipe is
    # undocumented, so first find out what is really live.
    live = list_current(api_key=api_key)
    if live is None:
        return SnipeResult(
            False, added.status, added.error_code,
            "Could not confirm which snipe is active at the provider.",
            state=EDIT_UNKNOWN,
        )
    if item_id in live:
        if live[item_id] == new_bid:
            return SnipeResult(True, "scheduled", None, "", state=EDIT_UPDATED)
        if previous is not None and live[item_id] == previous:
            return SnipeResult(
                False, added.status, added.error_code, added.message,
                state=EDIT_RESTORED,
            )
        return SnipeResult(
            False, added.status, added.error_code,
            "A snipe with an unexpected max bid is active at the provider.",
            state=EDIT_UNKNOWN,
        )

    # Confirmed: nothing is live for the item. Put the old bid back.
    if previous is not None:
        try:
            restored = add(item_id, previous, delay, api_key=api_key)
        except ValueError:  # e.g. the configured limit was lowered meanwhile
            restored = SnipeResult(False, "error", "ProviderRejected")
        if restored.ok:
            return SnipeResult(
                False, added.status, added.error_code, added.message,
                state=EDIT_RESTORED,
            )
        live = list_current(api_key=api_key)  # the rollback may also have succeeded unseen
        if live is not None and live.get(item_id) == previous:
            return SnipeResult(
                False, added.status, added.error_code, added.message,
                state=EDIT_RESTORED,
            )

    if live is None:
        state = EDIT_UNKNOWN
    elif item_id not in live:
        state = EDIT_LOST
    else:
        state = EDIT_UNKNOWN
    return SnipeResult(
        False, added.status, added.error_code,
        "Previous snipe was deleted, but the replacement was not accepted.",
        state=state,
    )


def check_status(item_id: str, *, api_key: str | None = None) -> SnipeStatus:
    """Return the provider's definitive result when it is known.

    BidSlammer documents ``bidResult.success == 1`` as the only definitive
    confirmation of a win.  Unknown/pending shapes are deliberately kept
    non-terminal so a temporary provider response never becomes a false loss.
    """
    item_id = _validate_item(item_id)
    try:
        payload = _call("checkSnipeStatus", api_key=api_key, item_no=item_id)
    except PermissionError:
        # A missing/rejected key says nothing about the auction: never a loss.
        return SnipeStatus(False, status="error", error_code="AuthFailed")
    except ConnectionError:
        return SnipeStatus(False, status="pending", error_code="Network")
    except RuntimeError:
        return SnipeStatus(False, status="pending", error_code="ProviderRejected")

    bid_result = payload.get("bidResult")
    if not isinstance(bid_result, dict):
        return SnipeStatus(False, status="pending")
    success = bid_result.get("success")
    status = str(bid_result.get("status") or "pending")
    message = str(bid_result.get("message") or "")
    if str(success) == "1":
        return SnipeStatus(True, won=True, status=status, message=message)
    # A non-win is terminal only when the provider explicitly reports
    # success == 0 with a concrete final status. Missing fields, pending-like
    # states and error/unknown states stay non-terminal, so a temporary
    # provider problem can never be recorded as a loss.
    status_key = status.strip().lower()
    if str(success) == "0" and status_key not in {"", "pending", "scheduled", "active", "error", "unknown"}:
        return SnipeStatus(
            True, won=False, status=status, message=message,
            error_code=_error_code(bid_result),
        )
    return SnipeStatus(False, status="pending", message=message)


def verify_api_key(api_key: str) -> tuple[bool, str]:
    """Validate a user-supplied BidSlammer API key without modifying any snipes."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return False, "API-ключ порожній."
    try:
        payload = _call("getUserItems", api_key=cleaned, filter="current", limit=1, offset=0)
    except PermissionError:
        return False, "API-ключ порожній."
    except ConnectionError:
        return False, "Не вдалося з'єднатися з BidSlammer. Спробуйте ще раз через хвилину."
    except RuntimeError as exc:
        return False, f"Неочікувана відповідь BidSlammer: {exc}"

    http_status = int(payload.get("_http_status") or 0)
    if http_status >= 400 or (
        isinstance(payload.get("status"), str)
        and payload.get("status", "").upper() not in {"", "OK"}
        and "items" not in payload
    ):
        code = _error_code(payload, http_status)
        if code == "AuthFailed":
            return False, "BidSlammer відхилив API-ключ. Перевірте ключ та наявність тарифу Power Pack."
        msg = str(payload.get("short_message") or payload.get("message") or "").strip()
        return False, msg or f"BidSlammer повернув помилку ({code})."
    return True, "Ключ перевірено і підтверджено."
