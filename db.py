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
    owner_chat_id: int
    require_pets_allowed: bool = False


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
                owner_chat_id INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Міграція: multi-user підтримка (owner_chat_id)
        try:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN owner_chat_id INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass

        # Міграція: персональний фільтр "дозволено з тваринами" (Kleinanzeigen)
        try:
            conn.execute(
                "ALTER TABLE watches ADD COLUMN require_pets_allowed INTEGER NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass

        conn.commit()


def create_watch(
    platform: str,
    params_json: str,
    owner_chat_id: int,
    tag: str = "",
    url: str = "",
    active: bool = True,
    require_pets_allowed: bool = False,
    db_path: str = DEFAULT_DB_PATH,
) -> int:
    init_db(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO watches (platform, url, params_json, tag, active, owner_chat_id, require_pets_allowed)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                platform,
                url,
                params_json,
                tag,
                int(active),
                owner_chat_id,
                int(require_pets_allowed),
            ),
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


def set_require_pets_allowed(
    watch_id: int, value: bool, db_path: str = DEFAULT_DB_PATH
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "UPDATE watches SET require_pets_allowed = ? WHERE id = ?",
            (int(value), watch_id),
        )
        conn.commit()


def delete_watch(watch_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
        conn.commit()


def get_tags(
    db_path: str = DEFAULT_DB_PATH, owner_chat_id: int | None = None
) -> list[str]:
    init_db(db_path)
    with _connect(db_path) as conn:
        if owner_chat_id is None:
            rows = conn.execute(
                "SELECT DISTINCT tag FROM watches WHERE tag != '' ORDER BY tag"
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT DISTINCT tag FROM watches
                WHERE tag != '' AND owner_chat_id = ?
                ORDER BY tag
                """,
                (owner_chat_id,),
            ).fetchall()
    return [str(row["tag"]) for row in rows]


def get_watches(
    db_path: str = DEFAULT_DB_PATH, owner_chat_id: int | None = None
) -> list[Watch]:
    init_db(db_path)
    with _connect(db_path) as conn:
        if owner_chat_id is None:
            rows = conn.execute(
                """
                SELECT id, platform, url, params_json, tag, active, created_at, owner_chat_id, require_pets_allowed
                FROM watches
                ORDER BY active DESC, id
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, platform, url, params_json, tag, active, created_at, owner_chat_id, require_pets_allowed
                FROM watches
                WHERE owner_chat_id = ?
                ORDER BY active DESC, id
                """,
                (owner_chat_id,),
            ).fetchall()
    return [_watch_from_row(row) for row in rows]


async def get_active_watches(db_path: str = DEFAULT_DB_PATH) -> list[Watch]:
    """Усі активні watches всіх користувачів (для scheduler.py)."""
    return await asyncio.to_thread(_get_active_watches_sync, db_path)


def _get_active_watches_sync(db_path: str) -> list[Watch]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, platform, url, params_json, tag, active, created_at, owner_chat_id, require_pets_allowed
            FROM watches
            WHERE active = 1
            ORDER BY id
            """
        ).fetchall()
    return [_watch_from_row(row) for row in rows]


def clone_watches(
    source_chat_id: int, dest_chat_id: int, db_path: str = DEFAULT_DB_PATH
) -> int:
    """При активації інвайту копіює всі активні watches джерела новому користувачу.
    require_pets_allowed НЕ клонується (встановлюється в 0) — персональний фільтр."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT platform, url, params_json, tag
            FROM watches
            WHERE owner_chat_id = ? AND active = 1
            """,
            (source_chat_id,),
        ).fetchall()
        for row in rows:
            conn.execute(
                """
                INSERT INTO watches (platform, url, params_json, tag, active, owner_chat_id, require_pets_allowed)
                VALUES (?, ?, ?, ?, 1, ?, 0)
                """,
                (
                    row["platform"],
                    row["url"],
                    row["params_json"],
                    row["tag"],
                    dest_chat_id,
                ),
            )
        conn.commit()
        return len(rows)


def _watch_from_row(row: sqlite3.Row) -> Watch:
    return Watch(
        id=int(row["id"]),
        platform=str(row["platform"]),
        url=str(row["url"]),
        params_json=str(row["params_json"]),
        tag=str(row["tag"]),
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
        owner_chat_id=int(row["owner_chat_id"]),
        require_pets_allowed=bool(row["require_pets_allowed"]),
    )