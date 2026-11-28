import asyncio
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

DEFAULT_SNIPES_DB_PATH = "data/snipes.db"

STATUS_PENDING = "pending"
STATUS_FIRED = "fired"
STATUS_WON = "won"
STATUS_LOST = "lost"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


@dataclass
class Snipe:
    id: int
    owner_chat_id: int
    item_id: str
    title: str
    max_bid: float
    currency: str
    item_end_time: str  # ISO8601 UTC, напр. "2026-09-05T18:30:00+00:00"
    fire_offset_ms: int
    status: str
    result_text: str
    created_at: str
    marketplace: str = "de"
    source: str = "legacy"
    provider_status: str = ""
    error_code: str = ""

    def end_time_dt(self) -> datetime:
        return datetime.fromisoformat(self.item_end_time)


def _connect(db_path: str = DEFAULT_SNIPES_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _connection(db_path: str = DEFAULT_SNIPES_DB_PATH):
    """Always close the SQLite handle (``Connection.__exit__`` does not)."""
    conn = _connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: str = DEFAULT_SNIPES_DB_PATH) -> None:
    with _connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_chat_id INTEGER NOT NULL,
                item_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                max_bid REAL NOT NULL,
                currency TEXT NOT NULL DEFAULT 'EUR',
                item_end_time TEXT NOT NULL,
                fire_offset_ms INTEGER NOT NULL DEFAULT 3000,
                status TEXT NOT NULL DEFAULT 'pending',
                result_text TEXT NOT NULL DEFAULT '',
                marketplace TEXT NOT NULL DEFAULT 'de',
                source TEXT NOT NULL DEFAULT 'legacy',
                provider_status TEXT NOT NULL DEFAULT '',
                error_code TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_snipes_status_end "
            "ON snipes(status, item_end_time)"
        )
        # Міграція для вже існуючих snipes.db, створених до появи marketplace:
        # SQLite не підтримує "ADD COLUMN IF NOT EXISTS", тому просто ловимо
        # OperationalError, якщо колонка вже є (напр. при кожному наступному
        # запуску after перший раз).
        try:
            conn.execute(
                "ALTER TABLE snipes ADD COLUMN marketplace TEXT NOT NULL DEFAULT 'de'"
            )
        except sqlite3.OperationalError:
            pass
        for name, definition in (
            ("source", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("provider_status", "TEXT NOT NULL DEFAULT ''"),
            ("error_code", "TEXT NOT NULL DEFAULT ''"),
        ):
            try:
                conn.execute(f"ALTER TABLE snipes ADD COLUMN {name} {definition}")
            except sqlite3.OperationalError:
                pass
        # Databases created by the retired Gixen implementation used the
        # provider-neutral value in a poorly named column. Preserve it during
        # the one-way schema upgrade so active historic rows remain visible.
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(snipes)").fetchall()
        }
        if "gixen_status" in columns and "provider_status" in columns:
            conn.execute(
                "UPDATE snipes SET provider_status=gixen_status "
                "WHERE provider_status='' AND gixen_status<>''"
            )
        conn.commit()


def create_snipe(
    owner_chat_id: int,
    item_id: str,
    max_bid: float,
    item_end_time: str,
    currency: str = "EUR",
    title: str = "",
    fire_offset_ms: int = 3000,
    marketplace: str = "de",
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> int:
    init_db(db_path)
    with _connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO snipes
                (owner_chat_id, item_id, title, max_bid, currency, item_end_time, fire_offset_ms, marketplace)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (owner_chat_id, item_id, title, max_bid, currency, item_end_time, fire_offset_ms, marketplace),
        )
        conn.commit()
        return int(cursor.lastrowid)


def get_snipe(snipe_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH) -> Snipe | None:
    init_db(db_path)
    with _connection(db_path) as conn:
        row = conn.execute("SELECT * FROM snipes WHERE id = ?", (snipe_id,)).fetchone()
    return _from_row(row) if row else None


def get_snipes_for_owner(
    owner_chat_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH
) -> list[Snipe]:
    init_db(db_path)
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM snipes WHERE owner_chat_id = ? ORDER BY item_end_time",
            (owner_chat_id,),
        ).fetchall()
    return [_from_row(r) for r in rows]


async def get_due_snipes(
    within_seconds: float, db_path: str = DEFAULT_SNIPES_DB_PATH
) -> list[Snipe]:
    """Snipes зі статусом pending, чий item_end_time настане протягом
    найближчих within_seconds. Викликається сніпером кожні N хвилин, щоб
    підхопити нові завдання, не тримаючи всі snipes в пам'яті постійно."""
    return await asyncio.to_thread(_get_due_snipes_sync, within_seconds, db_path)


def _get_due_snipes_sync(within_seconds: float, db_path: str) -> list[Snipe]:
    init_db(db_path)
    cutoff = datetime.fromtimestamp(
        time.time() + within_seconds, tz=timezone.utc
    ).isoformat()
    with _connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM snipes
            WHERE status = ? AND source = 'legacy' AND item_end_time <= ?
            ORDER BY item_end_time
            """,
            (STATUS_PENDING, cutoff),
        ).fetchall()
    return [_from_row(r) for r in rows]


def get_all_pending(db_path: str = DEFAULT_SNIPES_DB_PATH) -> list[Snipe]:
    init_db(db_path)
    with _connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM snipes
            WHERE status = ? AND source = 'legacy'
            ORDER BY item_end_time
            """,
            (STATUS_PENDING,),
        ).fetchall()
    return [_from_row(r) for r in rows]


async def get_all_pending_async(db_path: str = DEFAULT_SNIPES_DB_PATH) -> list[Snipe]:
    return await asyncio.to_thread(get_all_pending, db_path)


def set_status(
    snipe_id: int,
    status: str,
    result_text: str = "",
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> None:
    init_db(db_path)
    with _connection(db_path) as conn:
        conn.execute(
            "UPDATE snipes SET status = ?, result_text = ? WHERE id = ?",
            (status, result_text, snipe_id),
        )
        conn.commit()


def update_end_time(
    snipe_id: int, item_end_time: str, db_path: str = DEFAULT_SNIPES_DB_PATH
) -> None:
    """Продавець іноді продовжує лістинг — плановик звіряє це перед пострілом."""
    init_db(db_path)
    with _connection(db_path) as conn:
        conn.execute(
            "UPDATE snipes SET item_end_time = ? WHERE id = ?",
            (item_end_time, snipe_id),
        )
        conn.commit()


def cancel_snipe(
    snipe_id: int, owner_chat_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH
) -> bool:
    """Скасовує, лише якщо снайп належить owner_chat_id і ще pending."""
    init_db(db_path)
    with _connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE snipes SET status = ?
            WHERE id = ? AND owner_chat_id = ? AND status = ? AND source = 'legacy'
            """,
            (STATUS_CANCELLED, snipe_id, owner_chat_id, STATUS_PENDING),
        )
        conn.commit()
        return cursor.rowcount > 0


def _from_row(row: sqlite3.Row) -> Snipe:
    return Snipe(
        id=int(row["id"]),
        owner_chat_id=int(row["owner_chat_id"]),
        item_id=str(row["item_id"]),
        title=str(row["title"]),
        max_bid=float(row["max_bid"]),
        currency=str(row["currency"]),
        item_end_time=str(row["item_end_time"]),
        fire_offset_ms=int(row["fire_offset_ms"]),
        status=str(row["status"]),
        result_text=str(row["result_text"]),
        created_at=str(row["created_at"]),
        marketplace=str(row["marketplace"]) if row["marketplace"] else "de",
        source=str(row["source"]) if "source" in row.keys() else "legacy",
        provider_status=(
            str(row["provider_status"])
            if "provider_status" in row.keys()
            else str(row["gixen_status"]) if "gixen_status" in row.keys() else ""
        ),
        error_code=str(row["error_code"]) if "error_code" in row.keys() else "",
    )


def get_active_provider_snipe(item_id: str, provider: str, db_path: str = DEFAULT_SNIPES_DB_PATH) -> Snipe | None:
    init_db(db_path)
    with _connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM snipes WHERE source=? AND item_id=? AND status IN ('pending','scheduled') ORDER BY id DESC LIMIT 1",
            (provider, item_id),
        ).fetchone()
    return _from_row(row) if row else None


def create_provider_pending(
    owner_chat_id: int, item_id: str, title: str, max_bid: Decimal,
    fire_offset_ms: int, marketplace: str, provider: str,
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> tuple[int | None, Snipe | None]:
    init_db(db_path)
    with _connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM snipes WHERE source=? AND item_id=? AND status IN ('pending','scheduled') ORDER BY id DESC LIMIT 1",
            (provider, item_id),
        ).fetchone()
        if existing:
            return None, _from_row(existing)
        cursor = conn.execute(
            "INSERT INTO snipes (owner_chat_id,item_id,title,max_bid,currency,item_end_time,fire_offset_ms,status,marketplace,source) VALUES (?,?,?,?,?,'',?,'pending',?,?)",
            (owner_chat_id, item_id, title, float(max_bid), 'EUR', fire_offset_ms, marketplace, provider),
        )
        conn.commit()
        return int(cursor.lastrowid), None


def set_provider_result(
    snipe_id: int, status: str, provider_status: str, error_code: str,
    provider: str, db_path: str = DEFAULT_SNIPES_DB_PATH,
    expected_status: str | None = None,
) -> bool:
    """Write a provider outcome. With ``expected_status`` the row is only
    touched if it still has that status (guards against a user cancelling
    while the monitor was waiting on the network). Returns True if updated."""
    init_db(db_path)
    sql = "UPDATE snipes SET status=?,provider_status=?,error_code=? WHERE id=? AND source=?"
    args: list = [status, provider_status, error_code, snipe_id, provider]
    if expected_status is not None:
        sql += " AND status=?"
        args.append(expected_status)
    with _connection(db_path) as conn:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.rowcount > 0


def update_provider_bid(
    snipe_id: int, max_bid: Decimal, provider: str,
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> None:
    init_db(db_path)
    with _connection(db_path) as conn:
        conn.execute(
            "UPDATE snipes SET max_bid=?,status='scheduled',error_code='' WHERE id=? AND source=?",
            (float(max_bid), snipe_id, provider),
        )
        conn.commit()


def cancel_provider_snipe(
    snipe_id: int, owner_chat_id: int, provider: str,
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> bool:
    init_db(db_path)
    with _connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE snipes SET status='cancelled' WHERE id=? AND owner_chat_id=? AND source=? AND status IN ('pending','scheduled')",
            (snipe_id, owner_chat_id, provider),
        )
        conn.commit()
        return cur.rowcount > 0


def get_provider_snipes_for_owner(
    owner_chat_id: int, provider: str, db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> list[Snipe]:
    init_db(db_path)
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM snipes WHERE owner_chat_id=? AND source=? AND status IN ('pending','scheduled') ORDER BY id DESC",
            (owner_chat_id, provider),
        ).fetchall()
    return [_from_row(row) for row in rows]


def get_scheduled_provider_snipes(
    provider: str, db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> list[Snipe]:
    init_db(db_path)
    with _connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM snipes WHERE source=? AND status='scheduled' ORDER BY id ASC",
            (provider,),
        ).fetchall()
    return [_from_row(row) for row in rows]


def get_stale_provider_snipes(
    provider: str, owner_chat_id: int | None = None,
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> list[Snipe]:
    """Rows left by a crash (``fail_pending``) whose provider state is unknown."""
    init_db(db_path)
    sql = "SELECT * FROM snipes WHERE source=? AND status='error' AND error_code='StalePending'"
    args: list = [provider]
    if owner_chat_id is not None:
        sql += " AND owner_chat_id=?"
        args.append(owner_chat_id)
    with _connection(db_path) as conn:
        rows = conn.execute(sql + " ORDER BY id ASC", args).fetchall()
    return [_from_row(row) for row in rows]


def fail_pending(provider: str, db_path: str = DEFAULT_SNIPES_DB_PATH) -> int:
    """Turn leftover 'pending' rows of a provider into 'error'.

    Call only at process start, when no provider call can be in flight.
    Returns the number of rows changed. The provider may still hold a live
    snipe for such a row, so the error text tells the user to check it.
    """
    init_db(db_path)
    with _connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE snipes SET status='error', error_code='StalePending' "
            "WHERE source=? AND status='pending'",
            (provider,),
        )
        conn.commit()
        return cur.rowcount
