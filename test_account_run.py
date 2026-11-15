"""Запуск входу й prepare на Mac-агенті з тестового акаунта в базі.

Працює на Windows-сервері (база тут, до Mac веде тунель). Секрет агента береться з
MAC_AGENT_SECRET: змінна середовища, потім .env, потім scripts/mac_proxy.env. Вводити не треба.
Транспорт і коди помилок живуть у mac_client.py.

  python test_account_run.py login [--chat-id N]
  python test_account_run.py prepare https://www.vinted.fr/items/... [--chat-id N]

--chat-id потрібен, якщо тестовий акаунт збережено не під OWNER_CHAT_ID.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from pathlib import Path

import mac_client
import test_account_db as tdb
from mac_client import agent_base, setting  # noqa: F401 - лишено для зворотної сумісності


def run_login(creds: dict, *, account_id: str = "test1", timeout_s: int = 300) -> dict:
    return mac_client.login(account_id, creds["domain"], creds["email"], creds["password"],
                            timeout_s=timeout_s)


def run_prepare(item_url: str, *, account_id: str = "test1", domain: str = "vinted.fr") -> dict:
    return mac_client.prepare(uuid.uuid4().hex, item_url, account_id, domain)


def _known_chat_ids(db: str) -> list[int]:
    """chat_id, для яких у test_account є запис. Лише читання, файл не створюється."""
    try:
        uri = Path(db).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            return [int(r[0]) for r in conn.execute("SELECT chat_id FROM test_account")]
    except (sqlite3.Error, OSError, ValueError):
        return []


def _split_chat_id(argv: list[str]) -> tuple[list[str], int | None, bool]:
    """Виймає --chat-id N з аргументів. Повертає (решта, значення, чи_коректно)."""
    rest = list(argv)
    if "--chat-id" not in rest:
        return rest, None, True
    i = rest.index("--chat-id")
    try:
        value = int(rest[i + 1])
    except (IndexError, ValueError):
        return rest, None, False
    del rest[i : i + 2]
    return rest, value, True


def _owner_chat_id() -> int | None:
    """OWNER_CHAT_ID як число; None, якщо значення є, але не число."""
    raw = setting("OWNER_CHAT_ID").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        return None


def main(argv: list[str]) -> int:
    argv, chat_override, chat_ok = _split_chat_id(argv)
    if not chat_ok or not argv or argv[0] not in ("login", "prepare"):
        print(__doc__)
        return 2
    key = setting("ACCOUNTS_ENCRYPTION_KEY")
    db = setting("ACCOUNTS_DB_PATH") or tdb.DEFAULT_DB
    chat_id = chat_override if chat_override is not None else _owner_chat_id()
    if chat_id is None:
        print("OWNER_CHAT_ID у .env не є числом (перевірте рядок: значення, потім лише пробіл і #коментар).")
        return 2
    creds = tdb.get_credentials(chat_id, key, db)
    if creds is None:
        known = _known_chat_ids(db)
        print(f"Тестовий акаунт для chat_id={chat_id} не знайдено в {Path(db).resolve()}.")
        if known:
            print(f"Записи є для chat_id: {', '.join(str(c) for c in known)}. "
                  "Запустіть із --chat-id <одним із них>.")
        else:
            print("У цій БД тестових акаунтів немає: збережіть його на сторінці «Тестовий акаунт».")
        return 1
    if argv[0] == "login":
        res = run_login(creds)
    else:
        if len(argv) < 2:
            print("Потрібен URL лота")
            return 2
        res = run_prepare(argv[1], domain=creds["domain"])
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
