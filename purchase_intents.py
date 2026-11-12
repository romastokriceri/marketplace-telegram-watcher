"""Pending human-confirm Vinted purchase intents.

Status flow:
  offered -> awaiting_confirm -> confirmed -> payment_started
             \\-> cancelled
  payment_started -> paid | pay_unverified | three_ds_required

Оплата через Mac виконується не більше одного разу на intent: claim_pay() атомарно
ставить pay_attempted_at, і лише відповіді «кліку точно не було» повертають її назад
(release_pay).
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
STATUS_PAID = "paid"
STATUS_PAY_UNVERIFIED = "pay_unverified"
STATUS_THREE_DS = "three_ds_required"

# Статуси, після яких оплату вже запускали (скасувати чи оплатити повторно не можна).
PAYMENT_STARTED_STATUSES = frozenset(
    {STATUS_PAYMENT_STARTED, STATUS_PAID, STATUS_PAY_UNVERIFIED, STATUS_THREE_DS}
)

_NEW_COLUMNS = (
    ("checkout_id", "TEXT NOT NULL DEFAULT ''"),
    ("expected_total_cents", "INTEGER"),
    ("expected_currency", "TEXT NOT NULL DEFAULT ''"),
    ("pay_attempted_at", "REAL"),
    ("pay_code", "TEXT NOT NULL DEFAULT ''"),
)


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
    checkout_id: str = ""
    expected_total_cents: int | None = None
    expected_currency: str = ""
    pay_attempted_at: float | None = None
    pay_code: str = ""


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
        existing = {row[1] for row in conn.execute("PRAGMA table_info(purchase_intents)")}
        for name, ddl in _NEW_COLUMNS:
            if name not in existing:
                conn.execute(f"ALTER TABLE purchase_intents ADD COLUMN {name} {ddl}")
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


def save_checkout(
    intent_id: int,
    checkout_id: str,
    total_cents: int | None,
    currency: str,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    """Запам'ятовує checkout, підготований на Mac, і суму, яку побачив клієнт."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE purchase_intents
            SET checkout_id = ?, expected_total_cents = ?, expected_currency = ?,
                pay_attempted_at = NULL, pay_code = '', updated_at = ?
            WHERE id = ?
            """,
            (checkout_id or "", total_cents, (currency or "").upper(), time.time(), intent_id),
        )
        conn.commit()


def claim_pay(intent_id: int, db_path: str = DEFAULT_DB_PATH) -> bool:
    """Атомарно резервує єдину спробу оплати. True лише для першого виклику."""
    init_db(db_path)
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE purchase_intents
            SET status = ?, pay_attempted_at = ?, updated_at = ?
            WHERE id = ?
              AND pay_attempted_at IS NULL
              AND checkout_id != ''
              AND expected_total_cents IS NOT NULL
              AND expected_currency != ''
              AND status IN (?, ?)
            """,
            (STATUS_PAYMENT_STARTED, now, now, intent_id,
             STATUS_CONFIRMED, STATUS_AWAITING_CONFIRM),
        )
        conn.commit()
        return cur.rowcount == 1


def finish_pay(
    intent_id: int, status: str, pay_code: str, db_path: str = DEFAULT_DB_PATH
) -> PurchaseIntent | None:
    """Фіксує результат оплати; pay_attempted_at лишається, повторна оплата неможлива."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE purchase_intents SET status = ?, pay_code = ?, updated_at = ? WHERE id = ?",
            (status, pay_code, time.time(), intent_id),
        )
        conn.commit()
    return get_intent(intent_id, db_path)


def release_pay(
    intent_id: int, status: str, pay_code: str, db_path: str = DEFAULT_DB_PATH
) -> PurchaseIntent | None:
    """Повертає спробу, коли агент підтвердив, що Pay не натискали."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE purchase_intents
            SET status = ?, pay_code = ?, pay_attempted_at = NULL, updated_at = ?
            WHERE id = ?
            """,
            (status, pay_code, time.time(), intent_id),
        )
        conn.commit()
    return get_intent(intent_id, db_path)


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
        checkout_id=row["checkout_id"] if "checkout_id" in row.keys() else "",
        expected_total_cents=(
            row["expected_total_cents"] if "expected_total_cents" in row.keys() else None
        ),
        expected_currency=row["expected_currency"] if "expected_currency" in row.keys() else "",
        pay_attempted_at=(
            float(row["pay_attempted_at"])
            if "pay_attempted_at" in row.keys() and row["pay_attempted_at"] is not None
            else None
        ),
        pay_code=row["pay_code"] if "pay_code" in row.keys() else "",
    )
