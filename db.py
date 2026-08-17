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
    owner_chat_id: int | None = None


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
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                owner_chat_id INTEGER
            )
            """
        )
        # Міграція для БД створених до появи owner_chat_id
        try:
            conn.execute("ALTER TABLE watches ADD COLUMN owner_chat_id INTEGER")
        except sqlite3.OperationalError:
            pass  # колонка вже є
        conn.commit()


def create_watch(
    platform: str,
    params_json: str,
    owner_chat_id: int,
    tag: str = "",
    url: str = "",
    active: bool = True,
    db_path: str = DEFAULT_DB_PATH,
) -> int:
    init_db(db_path)
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO watches (platform, url, params_json, tag, active, owner_chat_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (platform, url, params_json, tag, int(active), owner_chat_id),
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


def get_tags(db_path: str = DEFAULT_DB_PATH, owner_chat_id: int | None = None) -> list[str]:
    init_db(db_path)
    query = "SELECT DISTINCT tag FROM watches WHERE tag != ''"
    args: tuple = ()
    if owner_chat_id is not None:
        query += " AND owner_chat_id = ?"
        args = (owner_chat_id,)
    query += " ORDER BY tag"
    with _connect(db_path) as conn:
        rows = conn.execute(query, args).fetchall()
    return [str(row["tag"]) for row in rows]


def get_watches(db_path: str = DEFAULT_DB_PATH, owner_chat_id: int | None = None) -> list[Watch]:
    init_db(db_path)
    query = """
        SELECT id, platform, url, params_json, tag, active, created_at, owner_chat_id
        FROM watches
    """
    args: tuple = ()
    if owner_chat_id is not None:
        query += " WHERE owner_chat_id = ?"
        args = (owner_chat_id,)
    query += " ORDER BY active DESC, id"
    with _connect(db_path) as conn:
        rows = conn.execute(query, args).fetchall()
    return [_watch_from_row(row) for row in rows]


async def get_active_watches(db_path: str = DEFAULT_DB_PATH) -> list[Watch]:
    """Всі активні watches, БЕЗ фільтра власника — потрібен scheduler.py щоб постити
    результат у чат конкретного owner_chat_id кожного watch."""
    return await asyncio.to_thread(_get_active_watches_sync, db_path)


def _get_active_watches_sync(db_path: str) -> list[Watch]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, platform, url, params_json, tag, active, created_at, owner_chat_id
            FROM watches
            WHERE active = 1
            ORDER BY id
            """
        ).fetchall()
    return [_watch_from_row(row) for row in rows]


def clone_watches(source_chat_id: int, target_chat_id: int, db_path: str = DEFAULT_DB_PATH) -> int:
    """Копіює всі АКТИВНІ watches source_chat_id у нові записи для target_chat_id.
    Повертає кількість склонованих watches."""
    init_db(db_path)
    source_watches = get_watches(db_path, owner_chat_id=source_chat_id)
    count = 0
    for w in source_watches:
        if not w.active:
            continue
        create_watch(
            platform=w.platform,
            params_json=w.params_json,
            owner_chat_id=target_chat_id,
            tag=w.tag,
            url=w.url,
            active=True,
            db_path=db_path,
        )
        count += 1
    return count


def _watch_from_row(row: sqlite3.Row) -> Watch:
    return Watch(
        id=int(row["id"]),
        platform=str(row["platform"]),
        url=str(row["url"]),
        params_json=str(row["params_json"]),
        tag=str(row["tag"]),
        active=bool(row["active"]),
        created_at=str(row["created_at"]),
        owner_chat_id=row["owner_chat_id"],
    )