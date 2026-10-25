"""Pending human-confirm Vinted purchase intents.

Status flow:
  offered -> awaiting_confirm -> confirmed -> payment_started
             \\-> cancelled
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

DEFAULT_DB_PATH = "data/purchase_intents.db"

STATUS_OFFERED = "offered"
STATUS_AWAITING_CONFIRM = "awaiting_confirm"
STATUS_CONFIRMED = "confirmed"
STATUS_PAYMENT_STARTED = "payment_started"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"


@dataclass(frozen=True)
class PurchaseIntent:
    id: int
    platform: str
    item_id: str
    title: str
    price: float
    currency: str
    url: str
    seller_hint: str
    posted_chat_id: int
    requester_chat_id: int | None
    status: str
    created_at: float
    updated_at: float


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS purchase_intents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                price REAL NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                seller_hint TEXT NOT NULL DEFAULT '',
                posted_chat_id INTEGER NOT NULL DEFAULT 0,
                requester_chat_id INTEGER,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_purchase_status "
            "ON purchase_intents(status, created_at)"
        )
        conn.commit()


def create_offered(
    *,
    platform: str,
    item_id: str,
    title: str,
    price: float,
    currency: str,
    url: str,
    posted_chat_id: int,
    seller_hint: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> int:
    init_db(db_path)
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO purchase_intents
                (platform, item_id, title, price, currency, url, seller_hint,
                 posted_chat_id, requester_chat_id, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                platform,
                item_id,
                title or "",
                float(price or 0),
                currency or "",
                url or "",
                seller_hint or "",
                posted_chat_id,
                STATUS_OFFERED,
                now,
                now,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def get_intent(intent_id: int, db_path: str = DEFAULT_DB_PATH) -> PurchaseIntent | None:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM purchase_intents WHERE id = ?", (intent_id,)
        ).fetchone()
    return _from_row(row) if row else None


def random_recent_vinted_intent(
    *,
    max_age_hours: float = 24.0,
    db_path: str = DEFAULT_DB_PATH,
) -> PurchaseIntent | None:
    """Choose an already posted Vinted lot for a read-only browser probe.

    The selector never creates a search request and callers must use the
    agent's ``/v1/probe`` endpoint, which never clicks Buy.
    """
    init_db(db_path)
    cutoff = time.time() - max(0.0, max_age_hours) * 3_600
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM purchase_intents
            WHERE lower(platform) = 'vinted'
              AND url LIKE 'https://%/items/%'
              AND created_at >= ?
            ORDER BY RANDOM()
            LIMIT 1
            """,
            (cutoff,),
        ).fetchone()
    return _from_row(row) if row else None


def mark_awaiting_confirm(
    intent_id: int, requester_chat_id: int, db_path: str = DEFAULT_DB_PATH
) -> PurchaseIntent | None:
    return _set(
        intent_id,
        status=STATUS_AWAITING_CONFIRM,
        requester_chat_id=requester_chat_id,
        db_path=db_path,
    )


def mark_confirmed(intent_id: int, db_path: str = DEFAULT_DB_PATH) -> PurchaseIntent | None:
    return _set(intent_id, status=STATUS_CONFIRMED, db_path=db_path)


def mark_payment_started(
    intent_id: int, db_path: str = DEFAULT_DB_PATH
) -> PurchaseIntent | None:
    return _set(intent_id, status=STATUS_PAYMENT_STARTED, db_path=db_path)


def mark_cancelled(intent_id: int, db_path: str = DEFAULT_DB_PATH) -> PurchaseIntent | None:
    return _set(intent_id, status=STATUS_CANCELLED, db_path=db_path)


def mark_failed(intent_id: int, db_path: str = DEFAULT_DB_PATH) -> PurchaseIntent | None:
    return _set(intent_id, status=STATUS_FAILED, db_path=db_path)


def delete_for_chat(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> int:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            """
            DELETE FROM purchase_intents
            WHERE posted_chat_id = ? OR requester_chat_id = ?
            """,
            (chat_id, chat_id),
        )
        conn.commit()
        return cur.rowcount


def _set(
    intent_id: int,
    *,
    status: str,
    requester_chat_id: int | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> PurchaseIntent | None:
    init_db(db_path)
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        if requester_chat_id is not None:
            conn.execute(
                """
                UPDATE purchase_intents
                SET status = ?, requester_chat_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, requester_chat_id, now, intent_id),
            )
        else:
            conn.execute(
                """
                UPDATE purchase_intents
                SET status = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, now, intent_id),
            )
        conn.commit()
    return get_intent(intent_id, db_path)


def _from_row(row: sqlite3.Row) -> PurchaseIntent:
    return PurchaseIntent(
        id=row["id"],
        platform=row["platform"],
        item_id=row["item_id"],
        title=row["title"],
        price=float(row["price"]),
        currency=row["currency"],
        url=row["url"],
        seller_hint=row["seller_hint"],
        posted_chat_id=row["posted_chat_id"],
        requester_chat_id=row["requester_chat_id"],
        status=row["status"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )
