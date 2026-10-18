"""Small synchronous boundary around the unofficial gixenpy web client."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from config import DEFAULT_MAX_BID_LIMIT

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SnipeResult:
    ok: bool
    gixen_status: str = ""
    error_code: str | None = None


@dataclass(frozen=True)
class SnipeInfo:
    item_id: str
    max_bid: Decimal
    status: str


_client: Any | None = None


def _client_for_process():
    global _client
    if _client is None:
        username = os.getenv("GIXEN_USERNAME", "")
        password = os.getenv("GIXEN_PASSWORD", "")
        if not username or not password:
            raise PermissionError("Gixen credentials are not configured")
        try:
            from gixenpy import GixenClient
        except ImportError as exc:
            raise RuntimeError("gixenpy is not installed") from exc
        _client = GixenClient(username=username, password=password, dry_run=False)
    return _client


def _validate_item(item_id: str) -> None:
    if not re.fullmatch(r"\d+", str(item_id)):
        raise ValueError("item_id must contain digits only")


def _call(method: str, item_id: str, *args, **kwargs) -> SnipeResult:
    _validate_item(item_id)
    try:
        result = getattr(_client_for_process(), method)(item_id=item_id, *args, **kwargs)
        message = str(getattr(result, "message", "") or "")
        success = getattr(result, "success", getattr(result, "ok", None))
        ok = bool(success) if success is not None else not message.lower().startswith("error:")
        status = str(
            getattr(result, "status", "")
            or getattr(result, "action", "")
            or ("scheduled" if ok else "error")
        )
        logger.info("Gixen %s item=%s status=%s", method, item_id, status)
        return SnipeResult(ok, status, None if ok else _error_code(message))
    except PermissionError:
        logger.warning("Gixen authentication unavailable for item=%s", item_id)
        return SnipeResult(False, "auth failed", "AuthFailed")
    except (TimeoutError, ConnectionError, OSError) as exc:
        logger.warning("Gixen network failure item=%s (%s)", item_id, type(exc).__name__)
        return SnipeResult(False, "network error", "Network")
    except RuntimeError as exc:
        if type(exc).__name__ == "GixenError":
            code = _error_code(str(exc))
            logger.warning("Gixen operation failed item=%s type=%s", item_id, type(exc).__name__)
            return SnipeResult(False, "operation failed", code)
        if str(exc) == "gixenpy is not installed":
            logger.warning("Gixen adapter dependency unavailable for item=%s", item_id)
            return SnipeResult(False, "adapter unavailable", "Parse")
        else:
            raise


def _error_code(message: str) -> str:
    lower = message.lower()
    if any(term in lower for term in ("login", "credentials", "password", "authentication")):
        return "AuthFailed"
    if any(term in lower for term in ("network", "timeout", "http 5")):
        return "Network"
    if "already" in lower:
        return "AlreadyExists"
    if "ended" in lower:
        return "ItemEnded"
    return "Parse"


def add(item_id: str, max_bid: Decimal, offset: int | None = None) -> SnipeResult:
    limit = Decimal(os.getenv("GIXEN_MAX_BID_LIMIT", "").strip() or DEFAULT_MAX_BID_LIMIT)
    bid = Decimal(max_bid)
    if bid < Decimal("0.01") or bid > limit:
        raise ValueError("max_bid outside configured limit")
    options = {"offset": offset} if offset is not None else {}
    return _call("add_snipe", item_id, max_bid=float(bid), **options)


def edit(item_id: str, max_bid: Decimal) -> SnipeResult:
    limit = Decimal(os.getenv("GIXEN_MAX_BID_LIMIT", "").strip() or DEFAULT_MAX_BID_LIMIT)
    bid = Decimal(max_bid)
    if bid < Decimal("0.01") or bid > limit:
        raise ValueError("max_bid outside configured limit")
    return _call("update_snipe", item_id, new_max=float(bid))


def remove(item_id: str) -> SnipeResult:
    return _call("delete_snipe", item_id)


def list_active() -> list[SnipeInfo]:
    try:
        rows = _client_for_process().list_snipes()
        return [
            SnipeInfo(str(row.item_id), Decimal(str(row.max_bid)), str(row.status))
            for row in rows
            if str(row.status).lower() == "active"
        ]
    except PermissionError:
        return []
