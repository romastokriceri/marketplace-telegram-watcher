"""Server-side, privacy-safe timing summaries for Vinted checkout attempts."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


DEFAULT_DB_PATH = "data/checkout_metrics.db"


@dataclass(frozen=True)
class StageSummary:
    name: str
    average_ms: int
    p95_ms: int
    samples: int


@dataclass(frozen=True)
class CheckoutSummary:
    total: int
    ready: int
    captcha: int
    median_ms: int | None
    p95_ms: int | None
    codes: tuple[tuple[str, int], ...]
    stages: tuple[StageSummary, ...]


def _connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS checkout_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trace_id TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                ok INTEGER NOT NULL,
                elapsed_ms INTEGER NOT NULL DEFAULT 0,
                timings_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_checkout_attempts_created "
            "ON checkout_attempts(created_at)"
        )
        conn.commit()


def _clean_timings(timings: Iterable[object]) -> list[dict[str, object]]:
    cleaned: list[dict[str, object]] = []
    for stage in timings:
        if not isinstance(stage, dict):
            continue
        name = str(stage.get("name") or "").strip()
        if not name or len(name) > 80:
            continue
        try:
            duration_ms = max(0, min(int(stage.get("duration_ms") or 0), 300_000))
        except (TypeError, ValueError):
            continue
        cleaned.append(
            {
                "name": name,
                "duration_ms": duration_ms,
                "outcome": str(stage.get("outcome") or "ok")[:20],
            }
        )
    return cleaned


def record_attempt(
    *,
    trace_id: str,
    code: str,
    ok: bool,
    elapsed_ms: int,
    timings: Iterable[object],
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    """Store no URL, identity, browser state, payment or delivery data."""
    init_db(db_path)
    safe_code = (code or "unknown_failure")[:80]
    safe_trace = (trace_id or "")[:128]
    safe_elapsed = max(0, min(int(elapsed_ms or 0), 600_000))
    payload = json.dumps(_clean_timings(timings), ensure_ascii=True, separators=(",", ":"))
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO checkout_attempts(trace_id, code, ok, elapsed_ms, timings_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (safe_trace, safe_code, int(bool(ok)), safe_elapsed, payload, time.time()),
        )
        conn.commit()


def _percentile(values: list[int], fraction: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1))
    return ordered[index]


def summarize(*, hours: float = 24.0, db_path: str = DEFAULT_DB_PATH) -> CheckoutSummary:
    init_db(db_path)
    since = time.time() - max(0.25, min(float(hours), 24 * 30)) * 3_600
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT code, ok, elapsed_ms, timings_json FROM checkout_attempts WHERE created_at >= ?",
            (since,),
        ).fetchall()

    durations: list[int] = []
    codes: Counter[str] = Counter()
    stages: dict[str, list[int]] = defaultdict(list)
    ready = captcha = 0
    for code, ok, elapsed_ms, timings_json in rows:
        code = str(code)
        codes[code] += 1
        ready += int(code == "checkout_ready" and bool(ok))
        captcha += int(code == "datadome_challenge")
        try:
            duration = int(elapsed_ms)
        except (TypeError, ValueError):
            duration = 0
        if duration > 0:
            durations.append(duration)
        try:
            raw_stages = json.loads(timings_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_stages = []
        for stage in _clean_timings(raw_stages if isinstance(raw_stages, list) else []):
            stages[str(stage["name"])].append(int(stage["duration_ms"]))

    stage_summary = tuple(
        sorted(
            (
                StageSummary(
                    name=name,
                    average_ms=round(sum(values) / len(values)),
                    p95_ms=_percentile(values, 0.95) or 0,
                    samples=len(values),
                )
                for name, values in stages.items()
                if values
            ),
            key=lambda item: (item.p95_ms, item.average_ms),
            reverse=True,
        )[:5]
    )
    return CheckoutSummary(
        total=len(rows),
        ready=ready,
        captcha=captcha,
        median_ms=_percentile(durations, 0.5),
        p95_ms=_percentile(durations, 0.95),
        codes=tuple(codes.most_common(5)),
        stages=stage_summary,
    )
