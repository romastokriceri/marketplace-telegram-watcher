"""Фільтри продавця: відгуки/рейтинг (Vinted) і вік акаунта (Vinted/KA).

За замовчуванням для відсутніх полів діє fail-open (пост показується, але в
Telegram може позначатись як неперевірений; жорсткий режим — VINTED_SELLER_FAIL_CLOSED=1).
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone
from typing import Any

DEFAULT_MIN_ACCOUNT_AGE_DAYS = 365
DEFAULT_MIN_VINTED_RATING = 2.0
DEFAULT_MIN_VINTED_FEEDBACK = 2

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

# Локалізовані назви місяців (EN/DE/FR/ES/IT/PL, включно з родовим відмінком PL)
_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1, "januar": 1, "janvier": 1, "enero": 1, "gennaio": 1, "gen": 1, "styczen": 1, "stycznia": 1,
    "feb": 2, "february": 2, "februar": 2, "fevrier": 2, "février": 2, "febrero": 2, "febbraio": 2, "luty": 2, "lutego": 2,
    "mar": 3, "march": 3, "marz": 3, "märz": 3, "mars": 3, "marzo": 3, "marzec": 3, "marca": 3,
    "apr": 4, "april": 4, "avril": 4, "abril": 4, "aprile": 4, "kwiecien": 4, "kwiecień": 4, "kwietnia": 4,
    "may": 5, "mai": 5, "mayo": 5, "maggio": 5, "mag": 5, "maj": 5, "maja": 5,
    "jun": 6, "june": 6, "juni": 6, "juin": 6, "junio": 6, "giugno": 6, "giu": 6, "czerwiec": 6, "czerwca": 6,
    "jul": 7, "july": 7, "juli": 7, "juillet": 7, "julio": 7, "luglio": 7, "lug": 7, "lipiec": 7, "lipca": 7,
    "aug": 8, "august": 8, "aout": 8, "août": 8, "agosto": 8, "ago": 8, "sierpien": 8, "sierpień": 8, "sierpnia": 8,
    "sep": 9, "sept": 9, "september": 9, "septembre": 9, "septiembre": 9, "settembre": 9, "set": 9, "wrzesien": 9, "wrzesień": 9, "września": 9,
    "oct": 10, "october": 10, "okt": 10, "oktober": 10, "octobre": 10, "octubre": 10, "ottobre": 10, "ott": 10, "pazdziernik": 10, "październik": 10, "października": 10,
    "nov": 11, "november": 11, "novembre": 11, "noviembre": 11, "listopad": 11, "listopada": 11,
    "dec": 12, "december": 12, "dez": 12, "dezember": 12, "decembre": 12, "décembre": 12, "diciembre": 12, "dicembre": 12, "dic": 12, "grudzien": 12, "grudzień": 12, "grudnia": 12,
}

_VINTED_MEMBER_SINCE_RE = re.compile(
    r"(?:Member\s+since|Mitglied\s+seit|Membre\s+depuis(?:\s+le)?|"
    r"Miembro\s+desde|Membro\s+da|Su\s+Vinted\s+da|Członek\s+od|Na\s+Vinted\s+od)"
    r"\s*[:\-]?\s*([^\n<]{3,40})",
    re.IGNORECASE,
)

_EXPLICIT_FIVE_STAR_KEYS = (
    "rating",
    "rating_value",
    "average_rating",
    "feedback_rating",
)
_RATIO_OR_MIXED_RATING_KEYS = (
    "feedback_reputation",
    "feedback_score",
)


def _truthy_default_on(name: str) -> bool:
    """Дефолт увімкнено; вимкнути через 0/false/off."""
    return os.getenv(name, "1").strip().lower() not in {"0", "false", "no", "off"}


def _truthy_default_off(name: str) -> bool:
    """Дефолт вимкнено; увімкнути через 1/true/yes/on."""
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def min_account_age_days() -> int:
    raw = os.getenv("SELLER_MIN_ACCOUNT_AGE_DAYS", str(DEFAULT_MIN_ACCOUNT_AGE_DAYS))
    try:
        return max(int(raw), 1)
    except ValueError:
        return DEFAULT_MIN_ACCOUNT_AGE_DAYS


def min_vinted_feedback() -> int:
    """Мінімальна кількість відгуків для Vinted (дефолт 2).

    Якщо VINTED_MIN_SELLER_FEEDBACK явно не задано, поважає legacy
    VINTED_SKIP_ZERO_FEEDBACK=0 як вимикач фільтра відгуків.
    """
    raw = os.getenv("VINTED_MIN_SELLER_FEEDBACK")
    if raw is None or not raw.strip():
        if not _truthy_default_on("VINTED_SKIP_ZERO_FEEDBACK"):
            return 0
        return DEFAULT_MIN_VINTED_FEEDBACK
    try:
        return max(int(raw.strip()), 0)
    except ValueError:
        return DEFAULT_MIN_VINTED_FEEDBACK


def min_vinted_rating() -> float:
    raw = os.getenv("VINTED_MIN_SELLER_RATING", str(DEFAULT_MIN_VINTED_RATING))
    try:
        return min(max(float(raw), 0.0), 5.0)
    except (TypeError, ValueError):
        return DEFAULT_MIN_VINTED_RATING


def parse_account_created_ts(meta: dict[str, Any] | None) -> float | None:
    """Unix ts реєстрації з seller_meta, або None якщо невідомо."""
    if not meta:
        return None

    for key in ("created_at_ts", "account_created_ts", "member_since_ts"):
        if key not in meta or meta[key] in (None, ""):
            continue
        try:
            val = float(meta[key])
            if val > 1e12:
                val /= 1000.0
            if val > 0:
                return val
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


def _parse_relative_member_age(text: str, *, now: float | None = None) -> float | None:
    low = " ".join(text.lower().split())
    m = re.search(
        r"(?:vor|il\s+y\s+a|hace|temu)?\s*(\d+)\s*"
        r"(years?|jahre?n?|ans?|años?|anni|lat[a]?|rok|months?|monate?n?|mois|mes(?:es)?|mesi|miesi[eę]c[ye]?|days?|tage?n?|jours?|días?|giorni|dni)\b",
        low,
    )
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    if unit.startswith(("year", "jahr", "an", "año", "ann", "lat", "rok")):
        days = n * 365
    elif unit.startswith(("month", "monat", "mois", "mes", "mies")):
        days = n * 30
    else:
        days = n
    base = time.time() if now is None else now
    return base - days * 86400.0


def _parse_datetime_value(raw: Any, *, now: float | None = None) -> float | None:
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        return val if val > 0 else None
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.strip().split())
    if not text:
        return None
    if text.isdigit():
        return _parse_datetime_value(int(text), now=now)

    # DD.MM.YYYY or DD/MM/YYYY
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", text)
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

    # Localized "14 May 2021" / "May 2021" / "mayo de 2021" / "Mai 2021"
    m_mon = re.search(
        r"(?:(\d{1,2})\s+)?([A-Za-zÀ-ÿąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+)\.?\s+(?:de\s+|r\.?\s*)?(\d{4})",
        text,
        re.IGNORECASE,
    )
    if m_mon:
        day = int(m_mon.group(1)) if m_mon.group(1) else 1
        mon_key = m_mon.group(2).lower().rstrip(".")
        year = int(m_mon.group(3))
        month = _MONTHS.get(mon_key)
        if month is not None:
            try:
                return datetime(year, month, day, tzinfo=timezone.utc).timestamp()
            except ValueError:
                return None

    # Relative ("2 years ago", "vor 6 Monaten", etc.)
    rel = _parse_relative_member_age(text, now=now)
    if rel is not None:
        return rel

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


def extract_vinted_member_since(
    html_or_text: str, *, now: float | None = None
) -> dict[str, Any]:
    """Витягує локалізовану дату реєстрації профілю Vinted з тексту/HTML."""
    if not html_or_text:
        return {}
    for m in _VINTED_MEMBER_SINCE_RE.finditer(html_or_text):
        snippet = m.group(1).strip(" .·|,-")
        ts = _parse_datetime_value(snippet, now=now)
        if ts is not None:
            return {
                "member_since": snippet,
                "account_created_ts": ts,
            }
    return {}


def parse_feedback_count(meta: dict[str, Any] | None) -> int | None:
    """Повертає кількість відгуків продавця або None, якщо поле невідоме."""
    if not meta:
        return None
    if "feedback_count" in meta and meta["feedback_count"] not in (None, ""):
        try:
            return max(int(meta["feedback_count"]), 0)
        except (TypeError, ValueError):
            pass

    breakdown_keys = (
        "positive_feedback_count",
        "neutral_feedback_count",
        "negative_feedback_count",
    )
    if any(k in meta and meta[k] not in (None, "") for k in breakdown_keys):
        total = 0
        parsed_any = False
        for key in breakdown_keys:
            raw = meta.get(key)
            if raw in (None, ""):
                continue
            try:
                total += max(int(raw), 0)
                parsed_any = True
            except (TypeError, ValueError):
                continue
        if parsed_any:
            return total
    return None


def should_skip_low_feedback(meta: dict[str, Any] | None) -> bool:
    """True, якщо відома кількість відгуків менша за поріг (дефолт < 2)."""
    threshold = min_vinted_feedback()
    if threshold <= 0:
        return False
    count = parse_feedback_count(meta)
    if count is None:
        return False
    return count < threshold


def should_skip_zero_feedback(meta: dict[str, Any] | None) -> bool:
    """Сумісний аліас: перевіряє мінімальний поріг відгуків (< min_vinted_feedback)."""
    return should_skip_low_feedback(meta)


def _extract_numeric_rating(raw: Any, *, allow_unit_scale: bool) -> float | None:
    if isinstance(raw, dict):
        raw = raw.get("rating", raw.get("score", raw.get("value")))
    if raw in (None, ""):
        return None

    explicit_five_scale = False
    if isinstance(raw, str):
        explicit_five_scale = bool(re.search(r"/\s*5\b", raw))
        match = re.search(r"(?<!\d)(\d+(?:[.,]\d+)?)(?:\s*/\s*5)?", raw)
        if not match:
            return None
        raw = match.group(1).replace(",", ".")

    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not (0.0 <= value <= 5.0):
        return None

    # У Vinted API поле feedback_reputation завжди у шкалі 0.0..1.0
    # (наприклад, 0.98 = 4.9/5, 1.0 = 5.0/5, 0.40 = 2.0/5).
    if allow_unit_scale and not explicit_five_scale and value <= 1.0:
        return round(value * 5.0, 2)
    return value


def parse_seller_rating(meta: dict[str, Any] | None) -> float | None:
    """Return a Vinted seller rating normalized to the five-star (0..5) scale.

    Vinted's native API/SSR ``feedback_reputation`` is a 0..1 ratio (e.g. 0.98 ->
    4.9 stars, 1.0 -> 5.0 stars), whereas DOM/display strings like ``"4,7/5"``
    or explicit ``rating`` fields are already on the 0..5 scale.
    """
    if not meta:
        return None

    for key in _EXPLICIT_FIVE_STAR_KEYS:
        if key in meta:
            val = _extract_numeric_rating(meta[key], allow_unit_scale=False)
            if val is not None:
                return val

    for key in _RATIO_OR_MIXED_RATING_KEYS:
        if key in meta:
            val = _extract_numeric_rating(meta[key], allow_unit_scale=True)
            if val is not None:
                return val

    for key in ("feedback", "reputation"):
        nested = meta.get(key)
        if isinstance(nested, dict):
            for name in ("rating", "score", "value", "average"):
                if name in nested:
                    val = _extract_numeric_rating(
                        nested[name],
                        allow_unit_scale=(name in {"score", "value"}),
                    )
                    if val is not None:
                        return val
        elif nested is not None:
            val = _extract_numeric_rating(nested, allow_unit_scale=True)
            if val is not None:
                return val

    # Fallback з розбивки positive/neutral/negative, якщо feedback_reputation нема
    try:
        pos = int(meta.get("positive_feedback_count") or 0)
        neu = int(meta.get("neutral_feedback_count") or 0)
        neg = int(meta.get("negative_feedback_count") or 0)
    except (TypeError, ValueError):
        pos = neu = neg = 0
    total = pos + neu + neg
    if total > 0:
        return round((pos * 5.0 + neu * 3.0 + neg * 1.0) / total, 2)

    return None


def should_skip_low_rating(meta: dict[str, Any] | None) -> bool:
    """True when a known Vinted rating is below the configured threshold."""
    if not _truthy_default_on("VINTED_SELLER_RATING_FILTER_ENABLED"):
        return False
    rating = parse_seller_rating(meta)
    return rating is not None and rating < min_vinted_rating()


def should_skip_banned_seller(meta: dict[str, Any] | None) -> bool:
    if not meta:
        return False
    for key in ("is_account_banned", "is_deleted", "banned"):
        val = meta.get(key)
        if isinstance(val, bool) and val:
            return True
        if isinstance(val, str) and val.strip().lower() in {"1", "true", "yes"}:
            return True
    return False


def should_skip_young_account(
    platform: str,
    meta: dict[str, Any] | None,
    *,
    now: float | None = None,
) -> bool:
    """True = занадто молодий акаунт (< SELLER_MIN_ACCOUNT_AGE_DAYS)."""
    if platform not in _AGE_PLATFORMS:
        return False
    if not _truthy_default_on("SELLER_MIN_ACCOUNT_AGE_ENABLED"):
        return False
    ts = parse_account_created_ts(meta)
    if ts is None:
        return False
    age_days = ((now if now is not None else time.time()) - ts) / 86400.0
    return age_days < float(min_account_age_days())


def has_complete_vinted_seller_meta(meta: dict[str, Any] | None) -> bool:
    """True, якщо для Vinted є всі потрібні поля для перевірки продавця
    (або вже достатньо даних, щоб однозначно відхилити продавця).
    """
    if not meta:
        return False
    if should_skip_banned_seller(meta):
        return True
    if should_skip_low_feedback(meta):
        return True
    if should_skip_low_rating(meta):
        return True
    if should_skip_young_account("vinted", meta):
        return True

    if min_vinted_feedback() > 0 and parse_feedback_count(meta) is None:
        return False
    if _truthy_default_on("VINTED_SELLER_RATING_FILTER_ENABLED"):
        count = parse_feedback_count(meta)
        if (count is None or count > 0) and parse_seller_rating(meta) is None:
            return False
    if _truthy_default_off("VINTED_REQUIRE_ACCOUNT_AGE") and _truthy_default_on(
        "SELLER_MIN_ACCOUNT_AGE_ENABLED"
    ):
        if parse_account_created_ts(meta) is None:
            return False
    return True


def seller_filter_reason(
    platform: str,
    meta: dict[str, Any] | None,
    *,
    now: float | None = None,
) -> str | None:
    """Повертає причину блокування продавця або None, якщо продавець проходить."""
    if should_skip_banned_seller(meta):
        return "banned"
    if platform == "vinted":
        if should_skip_low_feedback(meta):
            count = parse_feedback_count(meta)
            return f"low_feedback:{count}<{min_vinted_feedback()}"
        if should_skip_low_rating(meta):
            rating = parse_seller_rating(meta)
            return f"low_rating:{rating}<{min_vinted_rating()}"
    if should_skip_young_account(platform, meta, now=now):
        ts = parse_account_created_ts(meta)
        age_d = int(((now if now is not None else time.time()) - ts) / 86400.0) if ts else 0
        return f"young_account:{age_d}d<{min_account_age_days()}d"
    if platform == "vinted" and _truthy_default_off("VINTED_SELLER_FAIL_CLOSED"):
        if not has_complete_vinted_seller_meta(meta):
            return "missing_seller_data"
    return None


def should_skip_seller(
    platform: str,
    meta: dict[str, Any] | None,
    *,
    now: float | None = None,
) -> bool:
    return seller_filter_reason(platform, meta, now=now) is not None
