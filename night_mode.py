"""Runtime switch for the scheduler's night pause.

The Telegram bot and scheduler run in the same process, so a small process
local override is enough for an operator toggle. The environment value remains
the default after a restart.
"""

from __future__ import annotations

import os
import logging
from pathlib import Path

logger = logging.getLogger(__name__)
_state_path = Path(os.getenv("NIGHT_MODE_STATE_PATH", "data/night_mode.state"))


def _load_override() -> bool | None:
    try:
        value = _state_path.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return None


_override: bool | None = _load_override()


def _env_enabled() -> bool:
    return os.getenv("NIGHT_PAUSE_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def is_enabled() -> bool:
    return _env_enabled() if _override is None else _override


def set_enabled(enabled: bool) -> bool:
    global _override
    _override = bool(enabled)
    try:
        _state_path.parent.mkdir(parents=True, exist_ok=True)
        _state_path.write_text("1\n" if _override else "0\n", encoding="utf-8")
    except OSError:
        logger.warning("Could not persist night mode state to %s", _state_path)
    return _override


def toggle() -> bool:
    return set_enabled(not is_enabled())


def status_text() -> str:
    return "увімкнено ✅" if is_enabled() else "вимкнено ⏩"
