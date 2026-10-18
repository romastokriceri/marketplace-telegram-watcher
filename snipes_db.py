import asyncio
import sqlite3
import time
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
    gixen_status: str = ""
    error_code: str = ""

    def end_time_dt(self) -> datetime:
        return datetime.fromisoformat(self.item_end_time)


def _connect(db_path: str = DEFAULT_SNIPES_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str = DEFAULT_SNIPES_DB_PATH) -> None:
    with _connect(db_path) as conn:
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
                gixen_status TEXT NOT NULL DEFAULT '',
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
            ("gixen_status", "TEXT NOT NULL DEFAULT ''"),
            ("error_code", "TEXT NOT NULL DEFAULT ''"),
        ):
            try:
                conn.execute(f"ALTER TABLE snipes ADD COLUMN {name} {definition}")
            except sqlite3.OperationalError:
                pass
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
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM snipes WHERE id = ?", (snipe_id,)).fetchone()
    return _from_row(row) if row else None


def get_snipes_for_owner(
    owner_chat_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH
) -> list[Snipe]:
    init_db(db_path)
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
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
    with _connect(db_path) as conn:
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
        gixen_status=str(row["gixen_status"]) if "gixen_status" in row.keys() else "",
        error_code=str(row["error_code"]) if "error_code" in row.keys() else "",
    )


def get_active_gixen_snipe(item_id: str, db_path: str = DEFAULT_SNIPES_DB_PATH) -> Snipe | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM snipes WHERE source='gixen' AND item_id=? AND status IN ('pending','scheduled') ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
    return _from_row(row) if row else None


def create_gixen_pending(
    owner_chat_id: int, item_id: str, title: str, max_bid: Decimal,
    fire_offset_ms: int, marketplace: str, db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> tuple[int | None, Snipe | None]:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM snipes WHERE source='gixen' AND item_id=? AND status IN ('pending','scheduled') ORDER BY id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        if existing:
            return None, _from_row(existing)
        cursor = conn.execute(
            "INSERT INTO snipes (owner_chat_id,item_id,title,max_bid,currency,item_end_time,fire_offset_ms,status,marketplace,source) VALUES (?,?,?,?,?,'',?,'pending',?,'gixen')",
            (owner_chat_id,item_id,title,float(max_bid),'EUR',fire_offset_ms,marketplace),
        )
        conn.commit()
        return int(cursor.lastrowid), None


def set_gixen_result(
    snipe_id: int, status: str, gixen_status: str = "", error_code: str = "",
    db_path: str = DEFAULT_SNIPES_DB_PATH,
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE snipes SET status=?,gixen_status=?,error_code=? WHERE id=? AND source='gixen'",
            (status,gixen_status,error_code,snipe_id),
        )
        conn.commit()


def update_gixen_bid(snipe_id: int, max_bid: Decimal, db_path: str = DEFAULT_SNIPES_DB_PATH) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE snipes SET max_bid=?,status='scheduled',error_code='' WHERE id=? AND source='gixen'",
            (float(max_bid),snipe_id),
        )
        conn.commit()


def cancel_gixen_snipe(snipe_id: int, owner_chat_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE snipes SET status='cancelled' WHERE id=? AND owner_chat_id=? AND source='gixen' AND status IN ('pending','scheduled')",
            (snipe_id,owner_chat_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_gixen_snipes_for_owner(owner_chat_id: int, db_path: str = DEFAULT_SNIPES_DB_PATH) -> list[Snipe]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM snipes WHERE owner_chat_id=? AND source='gixen' AND status IN ('pending','scheduled') ORDER BY id DESC",
            (owner_chat_id,),
        ).fetchall()
    return [_from_row(row) for row in rows]
