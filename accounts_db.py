import sqlite3
import time
from dataclasses import dataclass

from cryptography.fernet import Fernet

DEFAULT_ACCOUNTS_DB_PATH = "data/accounts.db"


@dataclass(frozen=True)
class UserAccount:
    chat_id: int
    platform: str
    access_token: str
    refresh_token: str | None
    expires_at: float
    linked_at: float


def _fernet(encryption_key: str) -> Fernet:
    if not encryption_key:
        raise ValueError(
            "ACCOUNTS_ENCRYPTION_KEY не заданий — без нього неможливо безпечно "
            "зберігати OAuth-токени. Згенеруйте: "
            "python3 -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        )
    return Fernet(encryption_key.encode())


def init_db(db_path: str = DEFAULT_ACCOUNTS_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_accounts (
                chat_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                access_token TEXT NOT NULL,
                refresh_token TEXT,
                expires_at REAL NOT NULL,
                linked_at REAL NOT NULL,
                PRIMARY KEY (chat_id, platform)
            )
            """
        )
        conn.commit()


def save_account(
    chat_id: int,
    platform: str,
    access_token: str,
    refresh_token: str | None,
    expires_at: float,
    encryption_key: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    fernet = _fernet(encryption_key)
    enc_access = fernet.encrypt(access_token.encode()).decode()
    enc_refresh = fernet.encrypt(refresh_token.encode()).decode() if refresh_token else None

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_accounts
                (chat_id, platform, access_token, refresh_token, expires_at, linked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, platform) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at,
                linked_at = excluded.linked_at
            """,
            (chat_id, platform, enc_access, enc_refresh, expires_at, time.time()),
        )
        conn.commit()


def get_account(
    chat_id: int,
    platform: str,
    encryption_key: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> UserAccount | None:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM user_accounts WHERE chat_id = ? AND platform = ?",
            (chat_id, platform),
        ).fetchone()

    if row is None:
        return None

    fernet = _fernet(encryption_key)
    access_token = fernet.decrypt(row["access_token"].encode()).decode()
    refresh_token = (
        fernet.decrypt(row["refresh_token"].encode()).decode()
        if row["refresh_token"]
        else None
    )
    return UserAccount(
        chat_id=row["chat_id"],
        platform=row["platform"],
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=row["expires_at"],
        linked_at=row["linked_at"],
    )


def has_account(
    chat_id: int, platform: str, db_path: str = DEFAULT_ACCOUNTS_DB_PATH
) -> bool:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM user_accounts WHERE chat_id = ? AND platform = ?",
            (chat_id, platform),
        ).fetchone()
    return row is not None


def account_usable(
    chat_id: int,
    platform: str,
    encryption_key: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> bool:
    """True лише якщо рядок є і токен розшифровується (після ротації ключа — False)."""
    if not has_account(chat_id, platform, db_path):
        return False
    try:
        return get_account(chat_id, platform, encryption_key, db_path) is not None
    except Exception:
        return False


def delete_account(
    chat_id: int, platform: str, db_path: str = DEFAULT_ACCOUNTS_DB_PATH
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM user_accounts WHERE chat_id = ? AND platform = ?",
            (chat_id, platform),
        )
        conn.commit()
