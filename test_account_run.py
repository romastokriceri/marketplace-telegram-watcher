"""Запуск входу й prepare на Mac-агенті з тестового акаунта в базі.

Працює на Windows-сервері (база тут, до Mac веде тунель). Секрет агента береться з
MAC_AGENT_SECRET: змінна середовища, потім .env, потім scripts/mac_proxy.env. Вводити не треба.

  python test_account_run.py login
  python test_account_run.py prepare https://www.vinted.fr/items/...
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import test_account_db as tdb

HERE = Path(__file__).resolve().parent


def _env_file_value(path: Path, name: str) -> str:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip().removeprefix("export ").strip() == name:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def setting(name: str) -> str:
    if os.getenv(name):
        return os.environ[name]
    for p in (HERE / ".env", Path.cwd() / ".env", HERE / "scripts" / "mac_proxy.env"):
        v = _env_file_value(p, name)
        if v:
            return v
    return ""


def agent_base() -> str:
    url = setting("MAC_CHECKOUT_URL").rstrip("/")
    if not url:
        raise RuntimeError("MAC_CHECKOUT_URL не заданий")
    i = url.find("/v1")
    return url[:i] if i != -1 else url


def _post(path: str, body: dict, timeout: float) -> dict:
    secret = setting("MAC_AGENT_SECRET")
    if not secret:
        raise RuntimeError("MAC_AGENT_SECRET не знайдено в env, .env чи scripts/mac_proxy.env")
    req = urllib.request.Request(
        agent_base() + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Mac-Agent-Secret": secret},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": f"http_{e.code}", "message": "Агент відхилив запит"}
    except Exception as e:  # мережа, тунель
        return {"ok": False, "code": "agent_unreachable", "message": f"Агент недоступний: {type(e).__name__}"}


def run_login(creds: dict, *, account_id: str = "test1", timeout_s: int = 300) -> dict:
    return _post("/v1/login", {"account_id": account_id, "domain": creds["domain"],
                               "email": creds["email"], "password": creds["password"],
                               "timeout_s": timeout_s}, timeout=timeout_s + 60)


def run_prepare(item_url: str) -> dict:
    import uuid
    return _post("/v1/prepare", {"request_id": uuid.uuid4().hex, "item_url": item_url}, timeout=300)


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
        res = run_prepare(argv[1])
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
