"""Тестовий акаунт Vinted: логін і пароль зашифровані Fernet (ключ ACCOUNTS_ENCRYPTION_KEY).

Номери карток, CVV, IBAN, адреса, ПІБ і телефон тут НЕ зберігаються: їх тримає сам Vinted
в акаунті. Зберігаємо лише прапорець «адресу й картку додано» та, за бажанням, 4 цифри.
"""
from __future__ import annotations

import re
import sqlite3
import time

from cryptography.fernet import Fernet

DEFAULT_DB = "data/accounts.db"
KEY_ID = 1


def _fernet(key: str) -> Fernet:
    if not key:
        raise ValueError("ACCOUNTS_ENCRYPTION_KEY не заданий")
    return Fernet(key.encode())


def init_db(db_path: str = DEFAULT_DB) -> None:
    with sqlite3.connect(db_path) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS test_account (
                chat_id INTEGER PRIMARY KEY,
                domain TEXT NOT NULL,
                email_enc TEXT NOT NULL,
                password_enc TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                addr_card_ok INTEGER NOT NULL DEFAULT 0,
                card_last4 TEXT NOT NULL DEFAULT '',
                key_id INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            )"""
        )
        c.commit()


def save(chat_id: int, key: str, *, domain: str, email: str, password: str,
         label: str = "", addr_card_ok: bool = False, card_last4: str = "",
         db_path: str = DEFAULT_DB) -> None:
    init_db(db_path)
    f = _fernet(key)
    email = email.strip()
    if not email:
        raise ValueError("email порожній")
    if not re.fullmatch(r"vinted\.[a-z.]{2,10}", domain):
        raise ValueError("невірний домен")
    card_last4 = card_last4.strip()
    if card_last4 and not re.fullmatch(r"\d{4}", card_last4):
        raise ValueError("останні цифри картки: рівно 4 цифри")
    with sqlite3.connect(db_path) as c:
        old = c.execute("SELECT password_enc FROM test_account WHERE chat_id=?", (chat_id,)).fetchone()
        if password:
            pw_enc = f.encrypt(password.encode()).decode()
        elif old:
            pw_enc = old[0]  # порожнє поле = лишити поточний пароль
        else:
            raise ValueError("пароль порожній")
        c.execute(
            """INSERT INTO test_account
               (chat_id, domain, email_enc, password_enc, label, addr_card_ok, card_last4, key_id, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 domain=excluded.domain, email_enc=excluded.email_enc,
                 password_enc=excluded.password_enc, label=excluded.label,
                 addr_card_ok=excluded.addr_card_ok, card_last4=excluded.card_last4,
                 key_id=excluded.key_id, updated_at=excluded.updated_at""",
            (chat_id, domain, f.encrypt(email.encode()).decode(), pw_enc,
             label.strip()[:60], int(addr_card_ok), card_last4, KEY_ID, time.time()),
        )
        c.commit()


def _mask(email: str) -> str:
    name, _, host = email.partition("@")
    return (name[:2] + "***@" + host) if host else name[:2] + "***"


def get_meta(chat_id: int, key: str, db_path: str = DEFAULT_DB) -> dict | None:
    """Дані для показу в UI. Пароль не повертається ніколи."""
    init_db(db_path)
    with sqlite3.connect(db_path) as c:
        c.row_factory = sqlite3.Row
        r = c.execute("SELECT * FROM test_account WHERE chat_id=?", (chat_id,)).fetchone()
    if r is None:
        return None
    try:
        email = _fernet(key).decrypt(r["email_enc"].encode()).decode()
    except Exception:
        email = ""
    return {"domain": r["domain"], "email_masked": _mask(email) if email else "(ключ не підходить)",
            "label": r["label"], "addr_card_ok": bool(r["addr_card_ok"]),
            "card_last4": r["card_last4"], "updated_at": r["updated_at"]}


def get_credentials(chat_id: int, key: str, db_path: str = DEFAULT_DB) -> dict | None:
    init_db(db_path)
    with sqlite3.connect(db_path) as c:
        c.row_factory = sqlite3.Row
        r = c.execute("SELECT * FROM test_account WHERE chat_id=?", (chat_id,)).fetchone()
    if r is None:
        return None
    f = _fernet(key)
    return {"domain": r["domain"], "email": f.decrypt(r["email_enc"].encode()).decode(),
            "password": f.decrypt(r["password_enc"].encode()).decode(), "label": r["label"]}


def delete(chat_id: int, db_path: str = DEFAULT_DB) -> bool:
    init_db(db_path)
    with sqlite3.connect(db_path) as c:
        c.execute("PRAGMA secure_delete=ON")  # затирає видалені сторінки, а не лишає їх у файлі
        n = c.execute("DELETE FROM test_account WHERE chat_id=?", (chat_id,)).rowcount
        c.commit()
    return n > 0
