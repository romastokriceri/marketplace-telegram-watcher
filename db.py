import asyncio
import sqlite3
from dataclasses import dataclass


DEFAULT_DB_PATH = "items.db"


@dataclass
class Watch:
    id: int
    platform: str
    url: str
    params_json: str
    tag: str
    active: bool
    created_at: str


def _connect(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                params_json TEXT NOT NULL,
                tag TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def create_watch(
    platform: str,
    params_json: str,
    tag: str = "",
    url: str = "",
    active: bool = True,
    db_path: str = DEFAULT_DB_PATH,
) -> int:
    init_db(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO watches (platform, url, params_json, tag, active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (platform, url, params_json, tag, int(active)),
        )
        conn.commit()
        return int(cursor.lastrowid)


def set_active(watch_id: int, active: bool, db_path: str = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE watches SET active = ? WHERE id = ?",
            (int(active), watch_id),
        )
        conn.commit()


def delete_watch(watch_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
        conn.commit()


def get_tags(db_path: str = DEFAULT_DB_PATH) -> list[str]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT tag FROM watches WHERE tag != '' ORDER BY tag"
        ).fetchall()
    return [str(row["tag"]) for row in rows]


def get_watches(db_path: str = DEFAULT_DB_PATH) -> list[Watch]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, platform, url, params_json, tag, active, created_at
            FROM watches
            ORDER BY active DESC, id
            """
        ).fetchall()
    return [_watch_from_row(row) for row in rows]


async def get_active_watches(db_path: str = DEFAULT_DB_PATH) -> list[Watch]:
    return await asyncio.to_thread(_get_active_watches_sync, db_path)


def _get_active_watches_sync(db_path: str) -> list[Watch]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, platform, url, params_json, tag, active, created_at
            FROM watches
            WHERE active = 1
            ORDER BY id
            """
        ).fetchall()
    return [_watch_from_row(row) for row in rows]


def _watch_from_row(row: sqlite3.Row) -> Watch:
    return Watch(
        id=int(row["id"]),
        platform=str(row["platform"]),
        url=str(row["url"]),
        params_json=str(row["params_json"]),
        tag=str(row["tag"]),
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
    )
