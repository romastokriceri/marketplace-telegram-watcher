"""Thread-safe in-memory + SQLite cache for Vinted seller profiles.

Reduces Vinted HTTP requests and keeps posting fast:
- Once a seller profile is fetched, we reuse their registration timestamp,
  feedback count, and rating across all listings/watches/polls.
- Failed lookups (403/404/timeout) are negative-cached briefly so a broken
  endpoint does not trigger repeated retries per item.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from seller_filters import parse_account_created_ts, parse_feedback_count, parse_seller_rating

DEFAULT_SELLER_CACHE_DB_PATH = "data/vinted_seller_cache.db"
DEFAULT_SELLER_CACHE_TTL_SECONDS = 24 * 3600  # 24h for complete profiles
DEFAULT_PARTIAL_CACHE_TTL_SECONDS = 3600    # 1h when some fields are missing
DEFAULT_MISS_CACHE_TTL_SECONDS = 900        # 15m negative cache on network/403 miss


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(int(raw), 0)
    except ValueError:
        return default


def _default_db_path() -> str:
    return os.getenv("VINTED_SELLER_CACHE_DB_PATH", DEFAULT_SELLER_CACHE_DB_PATH).strip()


class VintedSellerCache:
    """In-memory + SQLite TTL cache keyed by ``(domain, user_id)``."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path if db_path is not None else _default_db_path()
        self._lock = threading.Lock()
        self._mem: dict[tuple[str, str], tuple[dict[str, Any], float, bool]] = {}
        self._initialized = False

    def _ensure_db(self) -> bool:
        if not self.db_path:
            return False
        if self._initialized:
            return True
        try:
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(self.db_path, timeout=5.0) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS vinted_sellers (
                        domain TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        meta_json TEXT NOT NULL,
                        fetched_at REAL NOT NULL,
                        is_miss INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (domain, user_id)
                    )
                    """
                )
                conn.commit()
            self._initialized = True
            return True
        except Exception:
            return False

    @staticmethod
    def _ttl_for(meta: dict[str, Any], is_miss: bool) -> float:
        if is_miss:
            return float(_env_int("VINTED_SELLER_MISS_CACHE_SECONDS", DEFAULT_MISS_CACHE_TTL_SECONDS))
        has_age = parse_account_created_ts(meta) is not None
        has_fb = parse_feedback_count(meta) is not None
        has_rating = parse_seller_rating(meta) is not None or (parse_feedback_count(meta) == 0)
        if has_age and has_fb and has_rating:
            return float(_env_int("VINTED_SELLER_CACHE_TTL_SECONDS", DEFAULT_SELLER_CACHE_TTL_SECONDS))
        return float(_env_int("VINTED_SELLER_PARTIAL_CACHE_SECONDS", DEFAULT_PARTIAL_CACHE_TTL_SECONDS))

    def get(
        self, domain: str, user_id: str | int, *, now: float | None = None
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(cached_meta, is_miss)``.

        When expired or absent, returns ``(None, False)`` (though note: if an
        older cached entry had ``created_at_ts``, callers can still merge new
        stats without losing the immutable registration date via ``get_stale_created_at``).
        """
        uid = str(user_id or "").strip()
        if not uid:
            return None, False
        dom = (domain or "de").strip().lower()
        cur_now = time.time() if now is None else now
        key = (dom, uid)

        with self._lock:
            entry = self._mem.get(key)
            if entry is not None:
                meta, fetched_at, is_miss = entry
                if cur_now - fetched_at <= self._ttl_for(meta, is_miss):
                    return dict(meta), is_miss
                self._mem.pop(key, None)

            if self._ensure_db() and self.db_path != ":memory:":
                try:
                    with sqlite3.connect(self.db_path, timeout=5.0) as conn:
                        row = conn.execute(
                            "SELECT meta_json, fetched_at, is_miss FROM vinted_sellers "
                            "WHERE domain = ? AND user_id = ?",
                            (dom, uid),
                        ).fetchone()
                    if row:
                        meta = json.loads(row[0] or "{}")
                        fetched_at = float(row[1])
                        is_miss = bool(row[2])
                        if cur_now - fetched_at <= self._ttl_for(meta, is_miss):
                            self._mem[key] = (meta, fetched_at, is_miss)
                            return dict(meta), is_miss
                except Exception:
                    pass
        return None, False

    def put(
        self,
        domain: str,
        user_id: str | int,
        meta: dict[str, Any],
        *,
        is_miss: bool = False,
        now: float | None = None,
    ) -> None:
        uid = str(user_id or "").strip()
        if not uid:
            return
        dom = (domain or "de").strip().lower()
        cur_now = time.time() if now is None else now
        clean = {
            k: v
            for k, v in (meta or {}).items()
            if k != "_user_keys" and v is not None
        }
        key = (dom, uid)

        with self._lock:
            existing = self._mem.get(key)
            if existing and not is_miss:
                merged = dict(existing[0])
                merged.update(clean)
                clean = merged
            self._mem[key] = (clean, cur_now, is_miss)

            if self._ensure_db() and self.db_path != ":memory:":
                try:
                    encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
                    with sqlite3.connect(self.db_path, timeout=5.0) as conn:
                        conn.execute(
                            """
                            INSERT INTO vinted_sellers (domain, user_id, meta_json, fetched_at, is_miss)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(domain, user_id) DO UPDATE SET
                                meta_json = excluded.meta_json,
                                fetched_at = excluded.fetched_at,
                                is_miss = excluded.is_miss
                            """,
                            (dom, uid, encoded, cur_now, 1 if is_miss else 0),
                        )
                        conn.commit()
                except Exception:
                    pass
