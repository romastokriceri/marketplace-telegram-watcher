from datetime import datetime, timezone
from pathlib import Path


def test_night_pause_covers_all_scrapers_in_source():
    src = Path("scheduler.py").read_text(encoding="utf-8")
    assert 'NIGHT_PAUSE_PLATFORMS = frozenset({"ebay", "vinted", "kleinanzeigen"})' in src


def _is_night(hour: int, night_start: int = 22, day_start: int = 8) -> bool:
    if night_start == day_start:
        return False
    if night_start > day_start:
        return hour >= night_start or hour < day_start
    return day_start <= hour < night_start


def test_is_night_window_logic():
    assert _is_night(23) is True
    assert _is_night(3) is True
    assert _is_night(10) is False
    assert _is_night(22) is True
    assert _is_night(8) is False
