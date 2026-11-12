"""Зашифровані браузерні сесії (Vinted storage_state), окремо від OAuth у user_accounts.

Не змішувати з анонімними requests.Session у vinted_parser.py.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet

DEFAULT_ACCOUNTS_DB_PATH = "data/accounts.db"
DEFAULT_SESSION_IMPORT_PATH = "vinted_session.json"

PLATFORM_VINTED = "vinted"
DOMAIN_PENDING = "_"

STATUS_AWAITING_IMPORT = "awaiting_import"
STATUS_ACTIVE = "active"
STATUS_INVALID = "invalid"
STATUS_REVOKED = "revoked"

CURRENT_KEY_ID = 1

COOKIE_HOST_TO_DOMAIN = {
    "vinted.de": "de",
    "vinted.fr": "fr",
    "vinted.co.uk": "uk",
    "vinted.com": "us",
    "vinted.es": "es",
    "vinted.it": "it",
    "vinted.pl": "pl",
}


class SessionImportError(Exception):
    pass


@dataclass(frozen=True)
class UserSessionMeta:
    chat_id: int
    platform: str
    domain: str
    key_id: int
    consented_at: float
    linked_at: float
    last_validated_at: float | None
    status: str


def _fernet(encryption_key: str) -> Fernet:
    if not encryption_key:
        raise ValueError(
            "ACCOUNTS_ENCRYPTION_KEY не заданий — без нього неможливо безпечно "
            "зберігати сесії. Згенеруйте: "
            "python3 -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\""
        )
    return Fernet(encryption_key.encode())


def init_db(db_path: str = DEFAULT_ACCOUNTS_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                chat_id INTEGER NOT NULL,
                platform TEXT NOT NULL,
                domain TEXT NOT NULL,
                blob_enc TEXT NOT NULL DEFAULT '',
                key_id INTEGER NOT NULL DEFAULT 1,
                consented_at REAL NOT NULL,
                linked_at REAL NOT NULL,
                last_validated_at REAL,
                status TEXT NOT NULL,
                PRIMARY KEY (chat_id, platform, domain)
            )
            """
        )
        conn.commit()


def list_sessions(
    chat_id: int,
    platform: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> list[UserSessionMeta]:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT chat_id, platform, domain, key_id, consented_at,
                   linked_at, last_validated_at, status
            FROM user_sessions
            WHERE chat_id = ? AND platform = ?
            ORDER BY domain
            """,
            (chat_id, platform),
        ).fetchall()
    return [_meta_from_row(row) for row in rows]


def has_active_session(
    chat_id: int,
    platform: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> bool:
    return any(s.status == STATUS_ACTIVE for s in list_sessions(chat_id, platform, db_path))


def record_consent(
    chat_id: int,
    platform: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    """Дозволяє/оновлює pending-рядок для наступного імпорту.

    Можна викликати знову, коли вже є active-сесії інших регіонів
    (uk + fr + us у одного chat_id) — PRIMARY KEY по (chat_id, platform, domain).
    """
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_sessions
                (chat_id, platform, domain, blob_enc, key_id, consented_at,
                 linked_at, last_validated_at, status)
            VALUES (?, ?, ?, '', ?, ?, ?, NULL, ?)
            ON CONFLICT(chat_id, platform, domain) DO UPDATE SET
                consented_at = excluded.consented_at,
                linked_at = excluded.linked_at,
                status = excluded.status,
                blob_enc = '',
                last_validated_at = NULL
            """,
            (
                chat_id,
                platform,
                DOMAIN_PENDING,
                CURRENT_KEY_ID,
                now,
                now,
                STATUS_AWAITING_IMPORT,
            ),
        )
        conn.commit()


def delete_domain(
    chat_id: int,
    platform: str,
    domain: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute(
            "DELETE FROM user_sessions WHERE chat_id = ? AND platform = ? AND domain = ?",
            (chat_id, platform, domain),
        )
        conn.commit()


def delete_archive(
    chat_id: int,
    platform: str,
    domain: str | None = None,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> int:
    """Стирає архівні копії старих blob (user_sessions_archive). domain=None: усі регіони.

    Викликається лише з видалення акаунта користувачем; службові скрипти скидання
    архів не чіпають. Якщо таблиці ще немає, повертає 0.
    """
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        try:
            if domain is None:
                cur = conn.execute(
                    "DELETE FROM user_sessions_archive WHERE chat_id = ? AND platform = ?",
                    (chat_id, platform),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM user_sessions_archive "
                    "WHERE chat_id = ? AND platform = ? AND domain = ?",
                    (chat_id, platform, domain),
                )
        except sqlite3.OperationalError:
            return 0
        conn.commit()
        return cur.rowcount


def save_blob(
    chat_id: int,
    platform: str,
    domain: str,
    storage_state: dict,
    encryption_key: str,
    consented_at: float,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    if domain == DOMAIN_PENDING:
        raise ValueError("domain не може бути placeholder для імпорту")
    fernet = _fernet(encryption_key)
    payload = json.dumps(storage_state, ensure_ascii=False, separators=(",", ":"))
    blob_enc = fernet.encrypt(payload.encode()).decode()
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO user_sessions
                (chat_id, platform, domain, blob_enc, key_id, consented_at,
                 linked_at, last_validated_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
            ON CONFLICT(chat_id, platform, domain) DO UPDATE SET
                blob_enc = excluded.blob_enc,
                key_id = excluded.key_id,
                consented_at = excluded.consented_at,
                linked_at = excluded.linked_at,
                last_validated_at = NULL,
                status = excluded.status
            """,
            (
                chat_id,
                platform,
                domain,
                blob_enc,
                CURRENT_KEY_ID,
                consented_at,
                now,
                STATUS_ACTIVE,
            ),
        )
        conn.execute(
            """
            DELETE FROM user_sessions
            WHERE chat_id = ? AND platform = ? AND domain = ?
            """,
            (chat_id, platform, DOMAIN_PENDING),
        )
        conn.commit()


def _archive_blob_row(
    conn: sqlite3.Connection, chat_id: int, platform: str, domain: str, now: float
) -> None:
    """Копіює рядок із непорожнім blob_enc в user_sessions_archive перед перезаписом.

    Старі зашифровані сесії не видаляємо: Mac-вхід у той самий регіон лише замінює
    робочий рядок, а попередній стан лишається в архіві.
    """
    row = conn.execute(
        "SELECT blob_enc FROM user_sessions WHERE chat_id = ? AND platform = ? AND domain = ?",
        (chat_id, platform, domain),
    ).fetchone()
    if row is None or not row[0]:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_sessions_archive (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            domain TEXT NOT NULL,
            blob_enc TEXT NOT NULL,
            key_id INTEGER NOT NULL,
            consented_at REAL NOT NULL,
            linked_at REAL NOT NULL,
            last_validated_at REAL,
            status TEXT NOT NULL,
            archived_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO user_sessions_archive
            (chat_id, platform, domain, blob_enc, key_id, consented_at, linked_at,
             last_validated_at, status, archived_at)
        SELECT chat_id, platform, domain, blob_enc, key_id, consented_at, linked_at,
               last_validated_at, status, ?
        FROM user_sessions WHERE chat_id = ? AND platform = ? AND domain = ?
        """,
        (now, chat_id, platform, domain),
    )


def activate_without_blob(
    chat_id: int,
    platform: str,
    domain: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    """Mac-вхід успішний: ставить active з порожнім blob_enc (сесія живе в профілі Chrome на Mac).

    Потрібно лише для сумісності: has_active_session()/list_sessions() у боті
    мають і далі бачити акаунт активним. load_blob() для такого рядка поверне None.
    Прибирає pending-рядок після згоди (domain='_'), як save_blob().
    """
    if domain == DOMAIN_PENDING:
        raise ValueError("domain не може бути placeholder")
    now = time.time()
    with sqlite3.connect(db_path) as conn:
        _archive_blob_row(conn, chat_id, platform, domain, now)
        row = conn.execute(
            "SELECT MAX(consented_at) FROM user_sessions "
            "WHERE chat_id = ? AND platform = ? AND consented_at > 0",
            (chat_id, platform),
        ).fetchone()
        consented_at = float(row[0]) if row and row[0] else now
        conn.execute(
            """
            INSERT INTO user_sessions
                (chat_id, platform, domain, blob_enc, key_id, consented_at,
                 linked_at, last_validated_at, status)
            VALUES (?, ?, ?, '', ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, platform, domain) DO UPDATE SET
                blob_enc = '',
                last_validated_at = excluded.last_validated_at,
                status = excluded.status
            """,
            (chat_id, platform, domain, CURRENT_KEY_ID, consented_at, now, now, STATUS_ACTIVE),
        )
        conn.execute(
            "DELETE FROM user_sessions WHERE chat_id = ? AND platform = ? AND domain = ?",
            (chat_id, platform, DOMAIN_PENDING),
        )
        conn.commit()


def load_blob(
    chat_id: int,
    platform: str,
    domain: str,
    encryption_key: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> dict | None:
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT blob_enc, status FROM user_sessions
            WHERE chat_id = ? AND platform = ? AND domain = ?
            """,
            (chat_id, platform, domain),
        ).fetchone()
    if row is None or row["status"] != STATUS_ACTIVE or not row["blob_enc"]:
        return None
    plaintext = _fernet(encryption_key).decrypt(row["blob_enc"].encode()).decode()
    return json.loads(plaintext)


def delete_platform(
    chat_id: int,
    platform: str,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute(
            "DELETE FROM user_sessions WHERE chat_id = ? AND platform = ?",
            (chat_id, platform),
        )
        conn.commit()


def set_session_status(
    chat_id: int,
    platform: str,
    domain: str,
    status: str,
    *,
    touch_validated: bool = False,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> None:
    now = time.time() if touch_validated else None
    with sqlite3.connect(db_path) as conn:
        if touch_validated:
            conn.execute(
                """
                UPDATE user_sessions
                SET status = ?, last_validated_at = ?
                WHERE chat_id = ? AND platform = ? AND domain = ?
                """,
                (status, now, chat_id, platform, domain),
            )
        else:
            conn.execute(
                """
                UPDATE user_sessions
                SET status = ?
                WHERE chat_id = ? AND platform = ? AND domain = ?
                """,
                (status, chat_id, platform, domain),
            )
        conn.commit()


def infer_vinted_domain(storage_state: dict) -> str:
    cookies = storage_state.get("cookies") or []
    if not isinstance(cookies, list):
        raise SessionImportError("storage_state.cookies має бути списком")
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        host = (cookie.get("domain") or "").lower().strip()
        host = host.lstrip(".")
        if host.startswith("www."):
            host = host[4:]
        domain = COOKIE_HOST_TO_DOMAIN.get(host)
        if domain:
            return domain
    raise SessionImportError(
        "у файлі немає cookie з доменом vinted.de / .fr / .co.uk / .com / .es / .it / .pl"
    )


def import_storage_state_dict(
    chat_id: int,
    encryption_key: str,
    storage_state: dict,
    platform: str = PLATFORM_VINTED,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
    *,
    preferred_domain: str | None = None,
) -> str:
    """Шифрує вже отриманий Playwright storage_state у БД. Повертає domain."""
    sessions = list_sessions(chat_id, platform, db_path)
    consented = [s for s in sessions if s.consented_at > 0]
    if not consented:
        raise SessionImportError("спочатку підтвердіть згоду в меню акаунтів")

    if not isinstance(storage_state, dict) or "cookies" not in storage_state:
        raise SessionImportError("очікується Playwright storage_state (поле cookies)")

    try:
        domain = infer_vinted_domain(storage_state)
    except SessionImportError:
        if preferred_domain and preferred_domain in COOKIE_HOST_TO_DOMAIN.values():
            domain = preferred_domain
        else:
            raise

    consented_at = max(s.consented_at for s in consented)
    save_blob(
        chat_id=chat_id,
        platform=platform,
        domain=domain,
        storage_state=storage_state,
        encryption_key=encryption_key,
        consented_at=consented_at,
        db_path=db_path,
    )
    return domain


def import_storage_state_file(
    chat_id: int,
    encryption_key: str,
    path: str | Path = DEFAULT_SESSION_IMPORT_PATH,
    platform: str = PLATFORM_VINTED,
    db_path: str = DEFAULT_ACCOUNTS_DB_PATH,
) -> str:
    """Читає Playwright storage_state JSON, шифрує, пише в БД. Повертає domain-код."""
    file_path = Path(path)
    if not file_path.is_file():
        raise SessionImportError(f"файл не знайдено: {file_path}")

    try:
        storage_state = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SessionImportError("файл не є валідним JSON") from exc

    return import_storage_state_dict(
        chat_id, encryption_key, storage_state, platform=platform, db_path=db_path
    )


def _meta_from_row(row: sqlite3.Row) -> UserSessionMeta:
    last = row["last_validated_at"]
    return UserSessionMeta(
        chat_id=row["chat_id"],
        platform=row["platform"],
        domain=row["domain"],
        key_id=row["key_id"],
        consented_at=row["consented_at"],
        linked_at=row["linked_at"],
        last_validated_at=float(last) if last is not None else None,
        status=row["status"],
    )
