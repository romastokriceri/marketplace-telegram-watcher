"""Екстрений алерт: >N хвилин без постів у денному вікні + перевірка ендпоінтів."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

import stats
from config import Config
from health_probe import failed_hints, format_probe_block, run_endpoint_probes
from telegram_poster import send_alert

logger = logging.getLogger(__name__)

_PROCESS_STARTED_AT = datetime.now(timezone.utc)
_last_alert_mono: float = 0.0


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)).strip() or default)
    except ValueError:
        return default


def silence_alert_enabled() -> bool:
    return _env_bool("SILENCE_ALERT_ENABLED", True)


def silence_threshold_minutes() -> float:
    return max(15.0, _env_float("SILENCE_ALERT_MINUTES", 60.0))


def silence_cooldown_minutes() -> float:
    return max(15.0, _env_float("SILENCE_ALERT_COOLDOWN_MINUTES", 120.0))


def silence_check_minutes() -> float:
    return max(5.0, _env_float("SILENCE_ALERT_CHECK_MINUTES", 10.0))


def _tz(config: Config):
    if ZoneInfo is None:
        return timezone.utc
    try:
        return ZoneInfo(config.timezone)
    except Exception:
        return timezone.utc


def _is_night(config: Config, now_local: datetime) -> bool:
    hour = now_local.hour
    night_start = config.night_start_hour
    day_start = config.day_start_hour
    if night_start == day_start:
        return False
    if night_start > day_start:
        return hour >= night_start or hour < day_start
    return day_start <= hour < night_start


def _day_start_local(config: Config, now_local: datetime) -> datetime:
    return now_local.replace(
        hour=config.day_start_hour, minute=0, second=0, microsecond=0
    )


def _admin_chat_ids(config: Config) -> list[str]:
    ids = {
        str(chat_id)
        for chat_id in (config.owner_chat_id, config.owner_client_chat_id)
        if chat_id
    }
    return sorted(ids)


def silence_baseline(
    config: Config,
    *,
    now_utc: datetime | None = None,
    last_posted: datetime | None = None,
    process_started: datetime | None = None,
) -> datetime:
    """З якої миті рахуємо тишу.

    Нічні пости не очікуються → після night pause baseline = сьогоднішній day_start.
    Також не алертимо за час до старту процесу.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    tz = _tz(config)
    now_local = now_utc.astimezone(tz)
    day_start = _day_start_local(config, now_local).astimezone(timezone.utc)
    started = process_started or _PROCESS_STARTED_AT
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)

    candidates = [day_start, started]
    if last_posted is not None:
        lp = last_posted if last_posted.tzinfo else last_posted.replace(tzinfo=timezone.utc)
        candidates.append(lp)
    return max(candidates)


def silence_minutes(
    config: Config,
    *,
    now_utc: datetime | None = None,
    last_posted: datetime | None = None,
    process_started: datetime | None = None,
) -> float:
    now_utc = now_utc or datetime.now(timezone.utc)
    baseline = silence_baseline(
        config,
        now_utc=now_utc,
        last_posted=last_posted,
        process_started=process_started,
    )
    return max(0.0, (now_utc - baseline).total_seconds() / 60.0)


async def check_posting_silence(
    config: Config,
    *,
    force: bool = False,
) -> str | None:
    """Якщо тиша > порогу — проби + алерт адмінам. Повертає текст (або None)."""
    global _last_alert_mono

    if not force and not silence_alert_enabled():
        return None

    now_utc = datetime.now(timezone.utc)
    tz = _tz(config)
    now_local = now_utc.astimezone(tz)

    if not force and _is_night(config, now_local):
        logger.debug("Silence check skipped (night pause)")
        return None

    last_posted = stats.last_item_posted_at(config.stats_db_path)
    quiet_min = silence_minutes(
        config, now_utc=now_utc, last_posted=last_posted
    )
    threshold = silence_threshold_minutes()
    if not force and quiet_min < threshold:
        logger.debug(
            "Silence OK: %.0f min < threshold %.0f", quiet_min, threshold
        )
        return None

    cooldown_s = silence_cooldown_minutes() * 60.0
    if not force and _last_alert_mono and (time.monotonic() - _last_alert_mono) < cooldown_s:
        logger.info(
            "Silence still active (%.0f min) but alert cooldown — skip",
            quiet_min,
        )
        return None

    probes = await run_endpoint_probes(
        db_path=config.db_path,
        oauth_port=config.oauth_callback_port,
        oauth_base_url=config.oauth_callback_base_url,
    )

    if last_posted:
        lp_local = last_posted.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
        last_line = f"Останній пост: {lp_local}"
    else:
        last_line = "Останній пост: ще не було (або порожній stats.db)"

    fail_n = sum(1 for p in probes if not p.ok)
    hints = failed_hints(probes)
    hint_block = ("\n\nЩо фіксити:\n" + "\n".join(hints)) if hints else ""

    emergency = quiet_min >= threshold
    if emergency:
        header = (
            f"🚨 ЕКСТРЕННО: немає повідомлень уже {quiet_min:.0f} хв "
            f"(поріг {threshold:.0f} хв)"
        )
    else:
        header = (
            f"🩺 Діагностика ендпоінтів (тиша {quiet_min:.0f} хв, "
            f"поріг {threshold:.0f} хв — ще ОК)"
        )

    text = (
        f"{header}\n\n"
        f"{last_line}\n"
        f"Денне вікно: {config.day_start_hour:02d}:00–"
        f"{config.night_start_hour:02d}:00 ({config.timezone})\n"
        f"Проб з помилками: {fail_n}/{len(probes)}\n\n"
        f"Перевірка ендпоінтів:\n{format_probe_block(probes)}"
        f"{hint_block}"
    )
    if len(text) > 3900:
        text = text[:3900] + "\n…"

    admin_ids = _admin_chat_ids(config)
    if not admin_ids:
        logger.warning("Silence alert (no OWNER_CHAT_ID): %s", text.replace("\n", " | "))
        if emergency:
            _last_alert_mono = time.monotonic()
        return text

    for chat_id in admin_ids:
        await send_alert(config.telegram_bot_token, chat_id, text)
    if emergency:
        _last_alert_mono = time.monotonic()
        logger.warning(
            "Silence emergency alert sent (quiet=%.0f min, fails=%d)",
            quiet_min,
            fail_n,
        )
    else:
        logger.info("Manual endpoint report sent (quiet=%.0f min, fails=%d)", quiet_min, fail_n)
    return text


def reset_alert_cooldown_for_tests() -> None:
    global _last_alert_mono
    _last_alert_mono = 0.0
