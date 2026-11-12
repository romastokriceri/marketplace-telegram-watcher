"""Запуск входу й prepare на Mac-агенті з тестового акаунта в базі.

Працює на Windows-сервері (база тут, до Mac веде тунель). Секрет агента береться з
MAC_AGENT_SECRET: змінна середовища, потім .env, потім scripts/mac_proxy.env. Вводити не треба.
Транспорт і коди помилок живуть у mac_client.py.

  python test_account_run.py login
  python test_account_run.py prepare https://www.vinted.fr/items/...
"""
from __future__ import annotations

import json
import sys
import uuid

import mac_client
import test_account_db as tdb
from mac_client import agent_base, setting  # noqa: F401 - лишено для зворотної сумісності


def run_login(creds: dict, *, account_id: str = "test1", timeout_s: int = 300) -> dict:
    return mac_client.login(account_id, creds["domain"], creds["email"], creds["password"],
                            timeout_s=timeout_s)


def run_prepare(item_url: str, *, account_id: str = "test1", domain: str = "vinted.fr") -> dict:
    return mac_client.prepare(uuid.uuid4().hex, item_url, account_id, domain)


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("login", "prepare"):
        print(__doc__)
        return 2
    key = setting("ACCOUNTS_ENCRYPTION_KEY")
    db = setting("ACCOUNTS_DB_PATH") or tdb.DEFAULT_DB
    chat_id = int(setting("OWNER_CHAT_ID") or 0)
    creds = tdb.get_credentials(chat_id, key, db)
    if creds is None:
        print("Тестовий акаунт не збережений (або інший chat_id).")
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
