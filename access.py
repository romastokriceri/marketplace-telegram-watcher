"""
Access control: хто має доступ до бота, і хто адмін (owner / owner_client).
Окрема SQLite БД (users + invites), не змішана з watches.
"""
import random
import sqlite3
from dataclasses import dataclass


@dataclass
class AccessUser:
    chat_id: int
    username: str
    role: str  # "owner" | "owner_client" | "user"
    active: bool
    invited_by: int | None
    added_at: str


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _migrate_users_table(conn: sqlite3.Connection) -> None:
    """Ідемпотентна міграція: домігровує колонки, яких бракує у застарілій
    таблиці users (наприклад, якщо база створювалась ще до появи added_at)."""
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}

    # SQLite не дозволяє ALTER TABLE ADD COLUMN з non-constant default
    # (CURRENT_TIMESTAMP), тому колонку додаємо без дефолту,
    # а значення для існуючих рядків проставляємо окремим UPDATE.
    migrations = [
        ("username", "ALTER TABLE users ADD COLUMN username TEXT NOT NULL DEFAULT ''"),
        ("role", "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'"),
        ("active", "ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1"),
        ("invited_by", "ALTER TABLE users ADD COLUMN invited_by INTEGER"),
        ("added_at", "ALTER TABLE users ADD COLUMN added_at TIMESTAMP"),
    ]

    for col_name, ddl in migrations:
        if col_name not in existing_cols:
            conn.execute(ddl)
            if col_name == "added_at":
                conn.execute(
                    "UPDATE users SET added_at = CURRENT_TIMESTAMP WHERE added_at IS NULL"
                )


def init_access_db(db_path: str) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                active INTEGER NOT NULL DEFAULT 1,
                invited_by INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        _migrate_users_table(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                created_by INTEGER NOT NULL,
                source_chat_id INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def ensure_seed_user(chat_id: int | None, username: str, role: str, db_path: str) -> None:
    """Гарантує що owner/owner_client з .env завжди активні з потрібною роллю."""
    if not chat_id:
        return
    init_access_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT chat_id FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (chat_id, username, role, active, added_at) "
                "VALUES (?, ?, ?, 1, CURRENT_TIMESTAMP)",
                (chat_id, username, role),
            )
        else:
            conn.execute(
                "UPDATE users SET role = ?, active = 1 WHERE chat_id = ?",
                (role, chat_id),
            )
        conn.commit()


def get_user(chat_id: int, db_path: str) -> AccessUser | None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
    return _user_from_row(row) if row else None


def list_users(db_path: str) -> list[AccessUser]:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY active DESC, added_at"
        ).fetchall()
    return [_user_from_row(r) for r in rows]


def add_user(chat_id: int, username: str, role: str, invited_by: int | None, db_path: str) -> None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (chat_id, username, role, active, invited_by, added_at)
            VALUES (?, ?, ?, 1, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chat_id) DO UPDATE SET active = 1, username = excluded.username
            """,
            (chat_id, username, role, invited_by),
        )
        conn.commit()


def deactivate_user(chat_id: int, db_path: str) -> None:
    with _connect(db_path) as conn:
        conn.execute("UPDATE users SET active = 0 WHERE chat_id = ?", (chat_id,))
        conn.commit()


def reactivate_user(chat_id: int, db_path: str) -> None:
    with _connect(db_path) as conn:
        conn.execute("UPDATE users SET active = 1 WHERE chat_id = ?", (chat_id,))
        conn.commit()


def generate_invite(created_by: int, source_chat_id: int, db_path: str) -> str:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        existing = {r["code"] for r in conn.execute("SELECT code FROM invites WHERE active = 1")}
        code = None
        for _ in range(50):
            candidate = f"{random.randint(0, 9999):04d}"
            if candidate not in existing:
                code = candidate
                break
        if code is None:
            raise RuntimeError("Не вдалось згенерувати унікальний код")
        conn.execute(
            "INSERT INTO invites (code, created_by, source_chat_id, active) VALUES (?, ?, ?, 1)",
            (code, created_by, source_chat_id),
        )
        conn.commit()
    return code


def get_invite(code: str, db_path: str) -> dict | None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM invites WHERE code = ? AND active = 1", (code,)
        ).fetchone()
    return dict(row) if row else None


def revoke_invite(code: str, db_path: str) -> bool:
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE invites SET active = 0 WHERE code = ? AND active = 1", (code,)
        )
        conn.commit()
        return cur.rowcount > 0


def _user_from_row(row: sqlite3.Row) -> AccessUser:
    return AccessUser(
        chat_id=int(row["chat_id"]),
        username=str(row["username"]),
        role=str(row["role"]),
        active=bool(row["active"]),
        invited_by=row["invited_by"],
        added_at=str(row["added_at"]),
    )