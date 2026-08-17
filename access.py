import secrets
import sqlite3
import string
from dataclasses import dataclass
from typing import Any


DEFAULT_ACCESS_DB_PATH = "access.db"


@dataclass(frozen=True)
class AccessUser:
    chat_id: int
    username: str
    role: str
    active: bool
    invited_by: int | None
    created_at: str


def _connect(db_path: str = DEFAULT_ACCESS_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_access_db(db_path: str = DEFAULT_ACCESS_DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                active INTEGER NOT NULL DEFAULT 1,
                invited_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                created_by INTEGER,
                source_chat_id INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def ensure_seed_user(
    chat_id: int | None,
    username: str,
    role: str,
    db_path: str = DEFAULT_ACCESS_DB_PATH,
) -> None:
    if chat_id is None:
        return
    init_access_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (chat_id, username, role, active, invited_by)
            VALUES (?, ?, ?, 1, NULL)
            ON CONFLICT(chat_id) DO UPDATE SET
                username = excluded.username,
                role = excluded.role,
                active = 1
            """,
            (chat_id, username, role),
        )
        conn.commit()


def add_user(
    chat_id: int,
    username: str,
    role: str,
    invited_by: int | None,
    db_path: str = DEFAULT_ACCESS_DB_PATH,
) -> None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (chat_id, username, role, active, invited_by)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                username = excluded.username,
                role = excluded.role,
                active = 1,
                invited_by = excluded.invited_by
            """,
            (chat_id, username or "", role, invited_by),
        )
        conn.commit()


def get_user(chat_id: int, db_path: str = DEFAULT_ACCESS_DB_PATH) -> AccessUser | None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
    return _user_from_row(row) if row is not None else None


def list_users(db_path: str = DEFAULT_ACCESS_DB_PATH) -> list[AccessUser]:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY active DESC, role, chat_id").fetchall()
    return [_user_from_row(row) for row in rows]


def deactivate_user(chat_id: int, db_path: str = DEFAULT_ACCESS_DB_PATH) -> None:
    _set_user_active(chat_id, False, db_path)


def reactivate_user(chat_id: int, db_path: str = DEFAULT_ACCESS_DB_PATH) -> None:
    _set_user_active(chat_id, True, db_path)


def _set_user_active(chat_id: int, active: bool, db_path: str) -> None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("UPDATE users SET active = ? WHERE chat_id = ?", (int(active), chat_id))
        conn.commit()


def generate_invite(
    created_by: int,
    source_chat_id: int,
    db_path: str = DEFAULT_ACCESS_DB_PATH,
) -> str:
    init_access_db(db_path)
    alphabet = string.ascii_uppercase + string.digits
    with _connect(db_path) as conn:
        for _ in range(20):
            code = "".join(secrets.choice(alphabet) for _ in range(4))
            try:
                conn.execute(
                    "INSERT INTO invites (code, created_by, source_chat_id, active) VALUES (?, ?, ?, 1)",
                    (code, created_by, source_chat_id),
                )
                conn.commit()
                return code
            except sqlite3.IntegrityError:
                continue
    raise RuntimeError("Could not generate unique invite code")


def get_invite(code: str, db_path: str = DEFAULT_ACCESS_DB_PATH) -> dict[str, Any] | None:
    init_access_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM invites WHERE code = ? AND active = 1",
            (code.strip().upper(),),
        ).fetchone()
    return dict(row) if row is not None else None


def _user_from_row(row: sqlite3.Row) -> AccessUser:
    return AccessUser(
        chat_id=int(row["chat_id"]),
        username=str(row["username"]),
        role=str(row["role"]),
        active=bool(row["active"]),
        invited_by=row["invited_by"],
        created_at=str(row["created_at"]),
    )
