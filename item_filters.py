"""Три незалежні фільтри лота: ЧАС -> РЕЙТИНГ -> AI.

Кожен має свій рубильник у .env і свою причину відсіву в логу/stats:

  FILTER_TIME_ENABLED=1    вік лота (ITEM_MAX_AGE_MINUTES, VINTED_MAX_AGE_REQUIRE_TS)
  FILTER_RATING_ENABLED=1  відгуки / рейтинг / вік акаунта продавця
                           (VINTED_SKIP_ZERO_FEEDBACK, VINTED_SELLER_RATING_FILTER_ENABLED,
                            VINTED_MIN_SELLER_RATING, SELLER_MIN_ACCOUNT_AGE_ENABLED)
  AI_FILTER_ENABLED=0      AI-фільтр (text -> CLIP -> vision LLM), див. scheduler._is_relevant

Порядок від найдешевшого до найдорожчого: час і рейтинг не роблять
мережевих запитів, AI-запит платний, тож до нього доходять лише лоти,
що пройшли перші два.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import seller_filters

TIME_ENV = "FILTER_TIME_ENABLED"
RATING_ENV = "FILTER_RATING_ENABLED"


def _env_on(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class FilterVerdict:
    skip: bool
    reason: str = ""  # age | feedback | rating | account_age
    detail: str = ""


PASS = FilterVerdict(False)


def time_filter_enabled() -> bool:
    return _env_on(TIME_ENV)


def rating_filter_enabled() -> bool:
    return _env_on(RATING_ENV)


def age_requires_ts(platform: str, max_age_s: float) -> bool:
    """Vinted без published_at після enrich: за замовчуванням fail-closed."""
    if platform != "vinted" or max_age_s <= 0:
        return False
    return os.getenv("VINTED_MAX_AGE_REQUIRE_TS", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def check_time(
    item: Any, *, max_age_s: float, now_ts: float, require_ts: bool
) -> FilterVerdict:
    """Фільтр часу. Не залежить від рейтингу і AI."""
    if not time_filter_enabled() or max_age_s <= 0:
        return PASS
    pub = getattr(item, "published_at_ts", None)
    if pub is not None:
        age = now_ts - float(pub)
        if age > max_age_s:
            return FilterVerdict(True, "age", f"age {age:.0f}s > max {max_age_s:.0f}s")
        return PASS
    if require_ts:
        return FilterVerdict(
            True, "age", "no published_at_ts after enrich (fail-closed)"
        )
    return PASS


def check_rating(item: Any) -> FilterVerdict:
    """Фільтр рейтингу/відгуків продавця. Невідомі дані = пропускаємо."""
    if not rating_filter_enabled():
        return PASS
    meta = getattr(item, "seller_meta", None)
    reason = seller_filters.seller_skip_reason(item.platform, meta)
    if reason is None:
        return PASS
    return FilterVerdict(True, reason, f"seller_meta={meta}")
