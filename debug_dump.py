"""Збір WARNING/ERROR (і опційних діагностичних JSONL) у папку для дебагу.

Підключення (один раз на старті процесу)::

    from debug_dump import install_debug_logging
    install_debug_logging()

Після цього всі logging.warning / logging.error / exception ідуть у
``debug_dumps/YYYY-MM-DD_warnings.log`` і ``…_errors.log`` (UTF-8),
плюс консоль/run.log як раніше.

Для разових структурованих зліпків (стектрейс, payload)::

    from debug_dump import dump_event
    dump_event("oauth_fail", {"chat_id": 1, "body": "…"})

Файли лежать локально, не в git — зручно заархівувати папку
``debug_dumps/`` і скинути під час дебагу.
"""

from __future__ import annotations

import json
import logging
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DIR = "debug_dumps"
_installed = False


def dump_dir() -> Path:
    raw = os.getenv("DEBUG_DUMP_DIR", DEFAULT_DIR).strip() or DEFAULT_DIR
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _enabled() -> bool:
    return os.getenv("DEBUG_DUMP_ENABLED", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class _LevelFileHandler(logging.Handler):
    """Пише лише записи з рівнем >= min_level у окремий денний файл."""

    def __init__(self, level: int, filename_prefix: str) -> None:
        super().__init__(level=level)
        self._prefix = filename_prefix
        self._current_day: str | None = None
        self._stream = None
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
            )
        )

    def _ensure_stream(self) -> None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if day == self._current_day and self._stream is not None:
            return
        if self._stream is not None:
            self._stream.close()
        path = dump_dir() / f"{day}_{self._prefix}.log"
        self._stream = path.open("a", encoding="utf-8")
        self._current_day = day

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < self.level:
            return
        # WARNING handler не повинен дублювати ERROR у warnings-файл —
        # ERROR йде лише в errors.
        if self.level == logging.WARNING and record.levelno >= logging.ERROR:
            return
        try:
            self._ensure_stream()
            assert self._stream is not None
            self._stream.write(self.format(record) + "\n")
            if record.exc_info:
                self._stream.write(
                    "".join(traceback.format_exception(*record.exc_info))
                )
            self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        try:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
        finally:
            super().close()


def install_debug_logging(root: logging.Logger | None = None) -> Path | None:
    """Додає handlers на root-логер. Ідемпотентно. Повертає шлях до папки."""
    global _installed
    if not _enabled():
        return None
    if _installed:
        return dump_dir()

    target = root or logging.getLogger()
    warn_h = _LevelFileHandler(logging.WARNING, "warnings")
    err_h = _LevelFileHandler(logging.ERROR, "errors")
    target.addHandler(warn_h)
    target.addHandler(err_h)
    _installed = True
    path = dump_dir()
    target.info("debug_dump: WARNING/ERROR → %s", path.resolve())
    return path


def dump_event(kind: str, payload: dict[str, Any], *, subdir: str = "events") -> Path:
    """Записує один JSON-рядок у debug_dumps/<subdir>/YYYY-MM-DD.jsonl."""
    folder = dump_dir() / subdir
    folder.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = folder / f"{day}.jsonl"
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        **payload,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return path


def append_jsonl(name: str, row: dict[str, Any]) -> Path:
    """Довільний JSONL у корені debug_dumps (напр. vinted_latency.jsonl)."""
    path = dump_dir() / name
    payload = {"ts": datetime.now(timezone.utc).isoformat(), **row}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    return path


def write_text_snapshot(name: str, text: str) -> Path:
    """Разовий текстовий зліпок з timestamp у імені файлу."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:80]
    path = dump_dir() / f"{stamp}_{safe}"
    path.write_text(text, encoding="utf-8")
    return path
