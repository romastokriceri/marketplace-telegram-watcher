"""Збір WARNING/ERROR у папку + опційна відправка в хмару.

Підключення (один раз на старті процесу)::

    from debug_dump import install_debug_logging
    install_debug_logging()

Локально: ``debug_dumps/YYYY-MM-DD_warnings.log`` і ``…_errors.log``.

Хмара (без SSH на сервер)::

    DEBUG_CLOUD_ALERTS=1
    # Better Stack Logs (HTTP source):
    BETTERSTACK_SOURCE_TOKEN=…
    BETTERSTACK_INGEST_HOST=s….eu-nbg-2.betterstackdata.com
    # опційно Telegram / webhook:
    # DEBUG_CLOUD_TELEGRAM=1
    # DEBUG_CLOUD_WEBHOOK_URL=https://…

За замовчуванням у хмару йдуть лише ERROR+ (див. DEBUG_CLOUD_MIN_LEVEL).
Є кулдаун і дедуп, щоб не заспамити при штормі однакових помилок.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DIR = "debug_dumps"
_installed = False
_cloud_logger = logging.getLogger("debug_dump.cloud")

_SECRET_RE = re.compile(
    r"\b(?:token|secret|password|authorization|api[_-]?key)\s*[:=]\s*\S+"
    r"|\bbearer\s+\S+",
    re.IGNORECASE,
)


def dump_dir() -> Path:
    raw = os.getenv("DEBUG_DUMP_DIR", DEFAULT_DIR).strip() or DEFAULT_DIR
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _enabled() -> bool:
    return _truthy("DEBUG_DUMP_ENABLED", "1")


def _betterstack_configured() -> bool:
    return bool(
        os.getenv("BETTERSTACK_SOURCE_TOKEN", "").strip()
        and os.getenv("BETTERSTACK_INGEST_HOST", "").strip()
    )


def _cloud_enabled() -> bool:
    return _truthy("DEBUG_CLOUD_ALERTS", "1") and (
        _betterstack_configured()
        or _truthy("DEBUG_CLOUD_TELEGRAM", "0")
        or bool(os.getenv("DEBUG_CLOUD_WEBHOOK_URL", "").strip())
    )


def _cloud_min_level() -> int:
    raw = os.getenv("DEBUG_CLOUD_MIN_LEVEL", "ERROR").strip().upper()
    return {
        "DEBUG": logging.DEBUG,
        "INFO": logging.INFO,
        "WARNING": logging.WARNING,
        "ERROR": logging.ERROR,
        "CRITICAL": logging.CRITICAL,
    }.get(raw, logging.ERROR)


def _redact(text: str) -> str:
    text = re.sub(r"(?i)\bbearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(
        r"(?i)\b(token|secret|password|authorization|api[_-]?key)\s*[:=]\s*\S+",
        lambda m: re.split(r"[:=]", m.group(0), maxsplit=1)[0]
        + ("=" if "=" in m.group(0) else ":")
        + "<redacted>",
        text,
    )
    return text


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


class _CloudAlertHandler(logging.Handler):
    """Шле ERROR/WARNING у Better Stack / Telegram / HTTP webhook."""

    def __init__(self) -> None:
        super().__init__(level=_cloud_min_level())
        self._lock = threading.Lock()
        self._last_sent_at = 0.0
        self._last_fingerprint = ""
        self._suppressed = 0
        self.setFormatter(
            logging.Formatter("[%(levelname)s] %(name)s: %(message)s")
        )

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("debug_dump.cloud"):
            return
        if record.levelno < self.level:
            return
        try:
            text = self.format(record)
            if record.exc_info:
                text += "\n" + "".join(traceback.format_exception(*record.exc_info))
            text = _redact(text)
            fingerprint = f"{record.levelno}:{record.name}:{record.getMessage()[:200]}"
            if not self._should_send(fingerprint):
                return
            payload_text = text
            if self._suppressed:
                payload_text = (
                    f"(пропущено ще {self._suppressed} подібних)\n{payload_text}"
                )
                self._suppressed = 0
            self._dispatch(record.levelname, payload_text)
        except Exception:
            # Ніколи не логіруємо через root тут — ризик рекурсії.
            self.handleError(record)

    def _should_send(self, fingerprint: str) -> bool:
        cooldown = float(os.getenv("DEBUG_CLOUD_COOLDOWN_SECONDS", "60"))
        now = time.monotonic()
        with self._lock:
            if fingerprint == self._last_fingerprint and now - self._last_sent_at < cooldown:
                self._suppressed += 1
                return False
            if now - self._last_sent_at < cooldown * 0.25 and fingerprint != self._last_fingerprint:
                # короткий антифлуд між різними помилками
                self._suppressed += 1
                return False
            self._last_fingerprint = fingerprint
            self._last_sent_at = now
            return True

    def _dispatch(self, level: str, text: str) -> None:
        max_len = int(os.getenv("DEBUG_CLOUD_MAX_CHARS", "3500"))
        body = text if len(text) <= max_len else text[: max_len - 20] + "\n…[truncated]"
        host = os.getenv("COMPUTERNAME") or os.getenv("HOSTNAME") or "host"
        header = f"🛠 {host} · marketplace-watcher\n"
        message = header + body

        if _betterstack_configured():
            self._send_betterstack(level, body, host=host)
        if _truthy("DEBUG_CLOUD_TELEGRAM", "0"):
            self._send_telegram(message)
        webhook = os.getenv("DEBUG_CLOUD_WEBHOOK_URL", "").strip()
        if webhook:
            self._send_webhook(webhook, level, message)

    def _send_betterstack(self, level: str, text: str, *, host: str) -> None:
        token = os.getenv("BETTERSTACK_SOURCE_TOKEN", "").strip()
        ingest = os.getenv("BETTERSTACK_INGEST_HOST", "").strip()
        if not token or not ingest:
            return
        ingest = ingest.removeprefix("https://").removeprefix("http://").rstrip("/")
        url = f"https://{ingest}"
        now = datetime.now(timezone.utc)
        payload = {
            "dt": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "message": text,
            "level": level.lower(),
            "service": "marketplace-telegram-watcher",
            "host": host,
            "source": "debug_dump",
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            _cloud_logger.debug("betterstack alert failed: %s", exc)

    def _send_telegram(self, message: str) -> None:
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("OWNER_CHAT_ID", "").strip()
        if not token or not chat_id:
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = json.dumps(
            {
                "chat_id": int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id,
                "text": message,
                "disable_web_page_preview": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            _cloud_logger.debug("telegram alert failed: %s", exc)

    def _send_webhook(self, webhook: str, level: str, message: str) -> None:
        data = json.dumps(
            {
                "level": level,
                "text": message,
                "ts": datetime.now(timezone.utc).isoformat(),
                "source": "marketplace-telegram-watcher",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            webhook,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            _cloud_logger.debug("webhook alert failed: %s", exc)


def install_debug_logging(root: logging.Logger | None = None) -> Path | None:
    """Додає file + cloud handlers на root-логер. Ідемпотентно."""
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

    if _cloud_enabled():
        cloud_h = _CloudAlertHandler()
        target.addHandler(cloud_h)
        dest = []
        if _betterstack_configured():
            dest.append("Better Stack")
        if _truthy("DEBUG_CLOUD_TELEGRAM", "0") and os.getenv("OWNER_CHAT_ID"):
            dest.append("Telegram OWNER_CHAT_ID")
        if os.getenv("DEBUG_CLOUD_WEBHOOK_URL", "").strip():
            dest.append("webhook")
        target.info(
            "debug_dump: cloud alerts → %s (min=%s)",
            ", ".join(dest) or "configured",
            os.getenv("DEBUG_CLOUD_MIN_LEVEL", "ERROR"),
        )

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
