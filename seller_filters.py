"""Фільтри продавця: відгуки/рейтинг (Vinted) і вік акаунта (Vinted/KA).

Якщо потрібного поля в seller_meta немає — fail-open (пост показуємо).
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from typing import Any

DEFAULT_MIN_ACCOUNT_AGE_DAYS = 365
DEFAULT_MIN_VINTED_RATING = 4.0

_AGE_PLATFORMS = frozenset({"vinted", "kleinanzeigen"})

# Kleinanzeigen detail: "Aktiv seit 12.03.2020" / "Mitglied seit 2021"
_KA_SINCE_FULL = re.compile(
    r"(?:Aktiv|Mitglied)\s+seit\s+(\d{1,2})\.(\d{1,2})\.(\d{4})",
    re.IGNORECASE,
)
_KA_SINCE_YEAR = re.compile(
    r"(?:Aktiv|Mitglied)\s+seit\s+(\d{4})\b",
    re.IGNORECASE,
)


def _truthy_default_on(name: str) -> bool:
    """Дефолт увімкнено; вимкнути через 0/false/off."""
    return os.getenv(name, "1").strip().lower() not in {"0", "false", "no", "off"}


def min_account_age_days() -> int:
    raw = os.getenv("SELLER_MIN_ACCOUNT_AGE_DAYS", str(DEFAULT_MIN_ACCOUNT_AGE_DAYS))
    try:
        return max(int(raw), 1)
    except ValueError:
        return DEFAULT_MIN_ACCOUNT_AGE_DAYS


def parse_account_created_ts(meta: dict[str, Any] | None) -> float | None:
    """Unix ts реєстрації з seller_meta, або None якщо невідомо."""
    if not meta:
        return None

    for key in ("created_at_ts", "account_created_ts", "member_since_ts"):
        if key not in meta or meta[key] in (None, ""):
            continue
        try:
            return float(meta[key])
        except (TypeError, ValueError):
            continue

    for key in ("created_at", "account_created_at", "member_since", "aktiv_seit"):
        raw = meta.get(key)
        if raw in (None, ""):
            continue
        ts = _parse_datetime_value(raw)
        if ts is not None:
            return ts
    return None


def _parse_datetime_value(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        # seconds vs ms
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        return val
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_datetime_value(int(text))

    # DD.MM.YYYY
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if m:
        d, mo, y = map(int, m.groups())
        try:
            return datetime(y, mo, d, tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    # YYYY only → 1 Jan
    if re.fullmatch(r"\d{4}", text):
        try:
            return datetime(int(text), 1, 1, tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    # ISO-ish
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    return None


def extract_ka_member_since(html_or_text: str) -> dict[str, Any]:
    """Витягує Aktiv/Mitglied seit з HTML деталки KA → фрагмент seller_meta."""
    if not html_or_text:
        return {}
    m = _KA_SINCE_FULL.search(html_or_text)
    if m:
        d, mo, y = map(int, m.groups())
        try:
            ts = datetime(y, mo, d, tzinfo=timezone.utc).timestamp()
        except ValueError:
            return {}
        return {
            "aktiv_seit": f"{d:02d}.{mo:02d}.{y}",
            "account_created_ts": ts,
        }
    m = _KA_SINCE_YEAR.search(html_or_text)
    if m:
        y = int(m.group(1))
        try:
            ts = datetime(y, 1, 1, tzinfo=timezone.utc).timestamp()
        except ValueError:
            return {}
        return {"aktiv_seit": str(y), "account_created_ts": ts}
    return {}


def should_skip_zero_feedback(meta: dict[str, Any] | None) -> bool:
    if not _truthy_default_on("VINTED_SKIP_ZERO_FEEDBACK"):
        return False
    if not meta or "feedback_count" not in meta:
        return False
    try:
        return int(meta["feedback_count"]) <= 0
    except (TypeError, ValueError):
        return False


def parse_seller_rating(meta: dict[str, Any] | None) -> float | None:
    """Return a Vinted seller rating on the five-star scale when available.

    Vinted has used several names for this field in catalog/detail payloads.
    Missing or malformed values deliberately return ``None`` so a transport
    fallback without seller metadata does not hide an otherwise valid listing.
    """
    if not meta:
        return None

    candidates: list[Any] = []
    for key in (
        "rating",
        "rating_value",
        "average_rating",
        "feedback_rating",
        "feedback_reputation",
        "feedback_score",
    ):
        if key in meta:
            candidates.append(meta[key])

    # Some responses nest the score under feedback/reputation.
    for key in ("feedback", "reputation"):
        nested = meta.get(key)
        if isinstance(nested, dict):
            candidates.extend(
                nested.get(name)
                for name in ("rating", "score", "value", "average")
                if name in nested
            )

    for raw in candidates:
        if isinstance(raw, dict):
            raw = raw.get("rating", raw.get("score", raw.get("value")))
        if raw in (None, ""):
            continue
        if isinstance(raw, str):
            # Accept both "4.8" and localized/display forms such as "4,8/5".
            match = re.search(r"(?<!\d)(\d+(?:[.,]\d+)?)(?:\s*/\s*5)?", raw)
            if not match:
                continue
            raw = match.group(1).replace(",", ".")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if 0.0 < value <= 1.0:
            # Vinted часто віддає частку 0..1 (наприклад 0.98) -> переводимо в зірки 0..5.
            value *= 5.0
        if 0.0 <= value <= 5.0:
            return value
    return None


def min_vinted_rating() -> float:
    raw = os.getenv("VINTED_MIN_SELLER_RATING", str(DEFAULT_MIN_VINTED_RATING))
    try:
        return min(max(float(raw), 0.0), 5.0)
    except (TypeError, ValueError):
        return DEFAULT_MIN_VINTED_RATING


def should_skip_low_rating(meta: dict[str, Any] | None) -> bool:
    """True when a known Vinted rating is below the configured threshold."""
    if not _truthy_default_on("VINTED_SELLER_RATING_FILTER_ENABLED"):
        return False
    rating = parse_seller_rating(meta)
    return rating is not None and rating < min_vinted_rating()


def should_skip_young_account(
    platform: str,
    meta: dict[str, Any] | None,
    *,
    now: float | None = None,
) -> bool:
    """True = занадто молодий акаунт. Немає дати → False (показуємо пост)."""
    if platform not in _AGE_PLATFORMS:
        return False
    if not _truthy_default_on("SELLER_MIN_ACCOUNT_AGE_ENABLED"):
        return False
    ts = parse_account_created_ts(meta)
    if ts is None:
        return False
    age_days = ((now if now is not None else time.time()) - ts) / 86400.0
    return age_days < float(min_account_age_days())


def describe_seller(meta: dict[str, Any] | None) -> str:
    """Короткий опис для логу: зірки, відгуки, вік акаунта (або «?»)."""
    rating = parse_seller_rating(meta)
    fb = meta.get("feedback_count") if meta else None
    ts = parse_account_created_ts(meta)
    days = f"{(time.time() - ts) / 86400.0:.0f}" if ts is not None else "?"
    return (
        f"rating={'?' if rating is None else f'{rating:.2f}'} "
        f"feedback={'?' if fb in (None, '') else fb} account_days={days}"
    )


def seller_skip_reason(platform: str, meta: dict[str, Any] | None) -> str | None:
    """Причина відсіву продавця або None, якщо лот проходить.

    feedback = 0 відгуків, rating = рейтинг нижче порогу,
    account_age = занадто молодий акаунт.
    """
    if platform == "vinted" and should_skip_zero_feedback(meta):
        return "feedback"
    if platform == "vinted" and should_skip_low_rating(meta):
        return "rating"
    if should_skip_young_account(platform, meta):
        return "account_age"
    return None


def should_skip_seller(platform: str, meta: dict[str, Any] | None) -> bool:
    return seller_skip_reason(platform, meta) is not None
