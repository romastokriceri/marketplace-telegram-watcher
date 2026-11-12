"""Статуси Vinted-акаунтів і тимчасові облікові дані для входу через Mac-агента.

Ніяких cookies/storage_state тут немає: сесія живе в профілі Chrome на Mac.
Пароль зберігається лише в pending_credentials (Fernet, TTL 24 год) і стирається
при переході в logged_in. Усі з'єднання відкриваються з PRAGMA secure_delete=ON.

Ключ акаунта: (account_id, domain). account_id клієнта = c<chat_id>, тестового = test1.
Це відхилення від плану (там ключ chat_id+domain): інакше тестовий акаунт
власника конфліктував би з його ж реальним акаунтом у тому самому регіоні.
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

import sessions_db

DEFAULT_DB_PATH = sessions_db.DEFAULT_ACCOUNTS_DB_PATH

AWAITING_LOGIN = "awaiting_login"
LOGGING_IN = "logging_in"
NEEDS_HUMAN = "needs_human"
LOGGED_IN = "logged_in"
BLOCKED = "blocked"
ERROR = "error"
STATUSES = (AWAITING_LOGIN, LOGGING_IN, NEEDS_HUMAN, LOGGED_IN, BLOCKED, ERROR)

BLOCK_COOLDOWN_S = 3 * 3600
CREDENTIALS_TTL_S = 24 * 3600
LOGIN_STALE_S = 15 * 60  # logging_in старіше за це вважається покинутим

SOURCE_LOGIN = "login"
SOURCE_CHECK = "check"

# Код відповіді агента (або сервера) -> статус акаунта. Таблиця з плану + три доповнення:
# datadome_challenge (з check/prepare) -> needs_human, бо людина проходить його на Mac;
# agent_auth / agent_unconfigured -> error: це помилка налаштування сервера, а не клієнта.
CODE_TO_STATUS = {
    "ok": LOGGED_IN,
    "login_timeout": NEEDS_HUMAN,
    "datadome_challenge": NEEDS_HUMAN,
    "blocked": BLOCKED,
    "profile_busy": AWAITING_LOGIN,
    "agent_unreachable": AWAITING_LOGIN,
    "login_required": AWAITING_LOGIN,
    "bad_credentials": ERROR,
    "login_error": ERROR,
    "agent_auth": ERROR,
    "agent_unconfigured": ERROR,
}

_ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_DOMAIN_RE = re.compile(r"vinted\.[a-z.]{2,10}")
_SHORT_TO_HOST = {v: k for k, v in sessions_db.COOKIE_HOST_TO_DOMAIN.items()}


@dataclass(frozen=True)
class VintedAccount:
    account_id: str
    chat_id: int
    domain: str
    status: str
    status_detail: str
    attempts: int
    last_login_at: float | None
    last_check_at: float | None
    last_error_code: str
    blocked_until: float | None
    updated_at: float


def client_account_id(chat_id: int) -> str:
    return f"c{int(chat_id)}"


def validate_account_id(account_id: str) -> str:
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        raise ValueError("невірний account_id")
    return account_id


def validate_domain(domain: str) -> str:
    if not isinstance(domain, str) or not _DOMAIN_RE.fullmatch(domain):
        raise ValueError("невірний домен")
    return domain


def short_domain(domain: str) -> str:
    """vinted.fr -> fr, vinted.co.uk -> uk (формат user_sessions.domain)."""
    host = validate_domain(domain)
    for short, known in _SHORT_TO_HOST.items():
        if known == host:
            return short
    raise ValueError("домен не підтримується сесіями")


def host_for_short(short: str) -> str | None:
    """fr -> vinted.fr, uk -> vinted.co.uk; None для невідомого коду."""
    return _SHORT_TO_HOST.get((short or "").strip().lower())


def _open(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA secure_delete=ON")
    return conn


@contextmanager
def _tx(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = _open(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _tx(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vinted_accounts (
                account_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                domain TEXT NOT NULL,
                status TEXT NOT NULL,
                status_detail TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_login_at REAL,
                last_check_at REAL,
                last_error_code TEXT NOT NULL DEFAULT '',
                blocked_until REAL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (account_id, domain)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_vinted_accounts_chat ON vinted_accounts(chat_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_credentials (
                chat_id INTEGER NOT NULL,
                domain TEXT NOT NULL,
                email_enc TEXT NOT NULL,
                password_enc TEXT NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (chat_id, domain)
            )
            """
        )


def _row_to_account(row: sqlite3.Row) -> VintedAccount:
    return VintedAccount(
        account_id=row["account_id"],
        chat_id=row["chat_id"],
        domain=row["domain"],
        status=row["status"],
        status_detail=row["status_detail"],
        attempts=row["attempts"],
        last_login_at=row["last_login_at"],
        last_check_at=row["last_check_at"],
        last_error_code=row["last_error_code"],
        blocked_until=row["blocked_until"],
        updated_at=row["updated_at"],
    )


def ensure_account(
    chat_id: int,
    domain: str,
    account_id: str | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> VintedAccount:
    """Створює рядок awaiting_login, якщо його ще немає. Повертає поточний стан."""
    account_id = validate_account_id(client_account_id(chat_id) if account_id is None else account_id)
    validate_domain(domain)
    init_db(db_path)
    with _tx(db_path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO vinted_accounts
                (account_id, chat_id, domain, status, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (account_id, int(chat_id), domain, AWAITING_LOGIN, time.time()),
        )
    acc = get_account(account_id, domain, db_path)
    assert acc is not None
    return acc


def get_account(
    account_id: str, domain: str, db_path: str = DEFAULT_DB_PATH
) -> VintedAccount | None:
    init_db(db_path)
    conn = _open(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM vinted_accounts WHERE account_id = ? AND domain = ?",
            (account_id, domain),
        ).fetchone()
    finally:
        conn.close()
    return _row_to_account(row) if row else None


def list_accounts(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> list[VintedAccount]:
    init_db(db_path)
    conn = _open(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM vinted_accounts WHERE chat_id = ? ORDER BY domain, account_id",
            (int(chat_id),),
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_account(r) for r in rows]


def list_client_accounts(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> list[VintedAccount]:
    """Лише клієнтські акаунти c<chat_id> (без тестового test1)."""
    own = client_account_id(chat_id)
    return [a for a in list_accounts(chat_id, db_path) if a.account_id == own]


def list_all_accounts(db_path: str = DEFAULT_DB_PATH) -> list[VintedAccount]:
    init_db(db_path)
    conn = _open(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM vinted_accounts ORDER BY chat_id, domain, account_id"
        ).fetchall()
    finally:
        conn.close()
    return [_row_to_account(r) for r in rows]


def set_status(
    account_id: str,
    domain: str,
    status: str,
    *,
    detail: str = "",
    error_code: str | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    if status not in STATUSES:
        raise ValueError(f"невідомий статус: {status}")
    init_db(db_path)
    with _tx(db_path) as conn:
        conn.execute(
            """
            UPDATE vinted_accounts
            SET status = ?, status_detail = ?, last_error_code = COALESCE(?, last_error_code),
                updated_at = ?
            WHERE account_id = ? AND domain = ?
            """,
            (status, detail[:200], error_code, time.time(), account_id, domain),
        )


def try_begin_login(
    account_id: str,
    domain: str,
    *,
    now: float | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> str:
    """Атомарний серверний lock на вхід. Повертає started | busy | blocked | missing.

    started: статус став logging_in, attempts збільшено.
    blocked: діє cooldown після blocked (3 год), вхід не запускати.
    busy: вхід уже виконується (logging_in молодший за LOGIN_STALE_S).
    """
    now = time.time() if now is None else now
    init_db(db_path)
    with _tx(db_path) as conn:
        row = conn.execute(
            "SELECT status, updated_at, blocked_until FROM vinted_accounts "
            "WHERE account_id = ? AND domain = ?",
            (account_id, domain),
        ).fetchone()
        if row is None:
            return "missing"
        if row["blocked_until"] and row["blocked_until"] > now:
            return "blocked"
        if row["status"] == LOGGING_IN and now - row["updated_at"] < LOGIN_STALE_S:
            return "busy"
        conn.execute(
            """
            UPDATE vinted_accounts
            SET status = ?, status_detail = '', attempts = attempts + 1, updated_at = ?
            WHERE account_id = ? AND domain = ?
            """,
            (LOGGING_IN, now, account_id, domain),
        )
    return "started"


def apply_agent_code(
    account_id: str,
    domain: str,
    code: str,
    detail: str = "",
    *,
    source: str = SOURCE_LOGIN,
    now: float | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> str:
    """Застосовує код відповіді агента (чи сервера) до акаунта. Повертає новий статус.

    ok після входу: attempts=0, last_login_at, пароль із pending_credentials стирається,
    user_sessions отримує active (лише для клієнтського акаунта c<chat_id>).
    blocked: blocked_until = now + 3 год. Невідомий код -> error.
    """
    now = time.time() if now is None else now
    status = CODE_TO_STATUS.get(code, ERROR)
    init_db(db_path)
    with _tx(db_path) as conn:
        row = conn.execute(
            "SELECT chat_id FROM vinted_accounts WHERE account_id = ? AND domain = ?",
            (account_id, domain),
        ).fetchone()
        if row is None:
            raise KeyError("акаунт не знайдено")
        chat_id = row["chat_id"]
        ok = status == LOGGED_IN
        conn.execute(
            """
            UPDATE vinted_accounts SET
                status = ?, status_detail = ?,
                last_error_code = ?,
                attempts = CASE WHEN ? THEN 0 ELSE attempts END,
                last_login_at = CASE WHEN ? AND ? = 'login' THEN ? ELSE last_login_at END,
                last_check_at = CASE WHEN ? OR ? = 'check' THEN ? ELSE last_check_at END,
                blocked_until = ?,
                updated_at = ?
            WHERE account_id = ? AND domain = ?
            """,
            (
                status, detail[:200],
                "" if ok else code,
                ok,
                ok, source, now,
                ok, source, now,
                now + BLOCK_COOLDOWN_S if status == BLOCKED else None,
                now,
                account_id, domain,
            ),
        )
        if ok and source == SOURCE_LOGIN and account_id == client_account_id(chat_id):
            conn.execute(
                "DELETE FROM pending_credentials WHERE chat_id = ? AND domain = ?",
                (chat_id, domain),
            )
    if account_id == client_account_id(chat_id):
        _sync_user_sessions(chat_id, domain, status, db_path)
    return status


def _sync_user_sessions(chat_id: int, domain: str, status: str, db_path: str) -> None:
    """Сумісність зі старим кодом бота, поки B5 не переробить перевірки has_active_session."""
    try:
        short = short_domain(domain)
    except ValueError:
        return
    if status == LOGGED_IN:
        sessions_db.init_db(db_path)
        sessions_db.activate_without_blob(chat_id, sessions_db.PLATFORM_VINTED, short, db_path)
    elif status != LOGGING_IN:
        existing = sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if any(s.domain == short for s in existing):
            sessions_db.set_session_status(
                chat_id, sessions_db.PLATFORM_VINTED, short, sessions_db.STATUS_INVALID,
                db_path=db_path,
            )


def delete_account(
    chat_id: int,
    domain: str,
    account_id: str | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    """Стирає рядок акаунта. Для клієнтського c<chat_id> ще й тимчасовий пароль і user_sessions.

    Тестовий акаунт (test1) ділить (chat_id, domain) із клієнтським, тому його видалення
    не торкається пароля й сесій клієнта.
    """
    account_id = validate_account_id(
        client_account_id(chat_id) if account_id is None else account_id
    )
    init_db(db_path)
    is_client = account_id == client_account_id(chat_id)
    with _tx(db_path) as conn:
        conn.execute(
            "DELETE FROM vinted_accounts WHERE account_id = ? AND domain = ?",
            (account_id, domain),
        )
        if is_client:
            conn.execute(
                "DELETE FROM pending_credentials WHERE chat_id = ? AND domain = ?",
                (int(chat_id), domain),
            )
    if is_client:
        try:
            sessions_db.delete_domain(
                chat_id, sessions_db.PLATFORM_VINTED, short_domain(domain), db_path
            )
        except ValueError:
            pass


def delete_all_credentials(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> int:
    """Стирає всі тимчасові паролі користувача (усі регіони)."""
    init_db(db_path)
    with _tx(db_path) as conn:
        return conn.execute(
            "DELETE FROM pending_credentials WHERE chat_id = ?", (int(chat_id),)
        ).rowcount


# ---- pending_credentials -------------------------------------------------------------


def put_credentials(
    chat_id: int,
    domain: str,
    email: str,
    password: str,
    encryption_key: str,
    *,
    ttl_s: int = CREDENTIALS_TTL_S,
    now: float | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    validate_domain(domain)
    email = (email or "").strip()
    if not email or not password:
        raise ValueError("email і пароль обов'язкові")
    fernet = sessions_db._fernet(encryption_key)
    now = time.time() if now is None else now
    email_enc = fernet.encrypt(email.encode()).decode()
    password_enc = fernet.encrypt(password.encode()).decode()
    init_db(db_path)
    with _tx(db_path) as conn:
        conn.execute(
            """
            INSERT INTO pending_credentials (chat_id, domain, email_enc, password_enc, expires_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, domain) DO UPDATE SET
                email_enc = excluded.email_enc,
                password_enc = excluded.password_enc,
                expires_at = excluded.expires_at
            """,
            (int(chat_id), domain, email_enc, password_enc, now + ttl_s),
        )


def get_credentials(
    chat_id: int,
    domain: str,
    encryption_key: str,
    *,
    now: float | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> dict | None:
    """{'email', 'password'} або None (немає, прострочено або ключ не підходить)."""
    now = time.time() if now is None else now
    init_db(db_path)
    with _tx(db_path) as conn:
        row = conn.execute(
            "SELECT email_enc, password_enc, expires_at FROM pending_credentials "
            "WHERE chat_id = ? AND domain = ?",
            (int(chat_id), domain),
        ).fetchone()
        if row is None:
            return None
        if row["expires_at"] <= now:
            conn.execute(
                "DELETE FROM pending_credentials WHERE chat_id = ? AND domain = ?",
                (int(chat_id), domain),
            )
            return None
    try:
        fernet = sessions_db._fernet(encryption_key)
        return {
            "email": fernet.decrypt(row["email_enc"].encode()).decode(),
            "password": fernet.decrypt(row["password_enc"].encode()).decode(),
        }
    except Exception:  # noqa: BLE001 - без тексту винятку, щоб нічого не просочилось у лог
        return None


def has_credentials(
    chat_id: int, domain: str, *, now: float | None = None, db_path: str = DEFAULT_DB_PATH
) -> bool:
    now = time.time() if now is None else now
    init_db(db_path)
    conn = _open(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM pending_credentials WHERE chat_id = ? AND domain = ? AND expires_at > ?",
            (int(chat_id), domain, now),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def delete_credentials(chat_id: int, domain: str, db_path: str = DEFAULT_DB_PATH) -> None:
    init_db(db_path)
    with _tx(db_path) as conn:
        conn.execute(
            "DELETE FROM pending_credentials WHERE chat_id = ? AND domain = ?",
            (int(chat_id), domain),
        )


def purge_expired(now: float | None = None, db_path: str = DEFAULT_DB_PATH) -> int:
    now = time.time() if now is None else now
    init_db(db_path)
    with _tx(db_path) as conn:
        return conn.execute(
            "DELETE FROM pending_credentials WHERE expires_at <= ?", (now,)
        ).rowcount
