"""HTTP-клієнт до Mac-агента (контракт: docs/mac_agent_api.md).

Кожна функція повертає dict із ключами ok і code, ніколи не кидає виняток.
Коди сервера (не агента): agent_unreachable, agent_auth, agent_unconfigured,
agent_error, bad_request.

Пароль ніколи не логується: тіло запиту не потрапляє ні в логи, ні в повідомлення.
Тіла HTTP-помилок теж не повертаються: валідаційна відповідь FastAPI (422) повторює
вхідні дані, тобто й пароль.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
HEALTH_TIMEOUT_S = 3.0

_ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_DOMAIN_RE = re.compile(r"vinted\.[a-z.]{2,10}")


# ---- налаштування (env, потім .env, потім scripts/mac_proxy.env) ---------------------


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


# ---- транспорт ----------------------------------------------------------------------


def _fail(code: str, message: str, **extra) -> dict:
    return {"ok": False, "code": code, "message": message, **extra}


def _request(method: str, path: str, body: dict | None = None, *, timeout: float) -> dict:
    try:
        base = agent_base()
    except RuntimeError:
        return _fail("agent_unconfigured", "Адреса Mac-агента не налаштована")
    secret = setting("MAC_AGENT_SECRET")
    if not secret:
        return _fail("agent_unconfigured", "Секрет Mac-агента не налаштований")

    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Mac-Agent-Secret": secret}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return _fail("agent_auth", "Mac-агент відхилив секрет")
        return _parse_http_error(e)
    except Exception as e:  # noqa: BLE001 - мережа, тунель, таймаут; лише ім'я типу
        return _fail("agent_unreachable", f"Mac недоступний: {type(e).__name__}")
    return _parse_body(raw)


def _parse_body(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return _fail("agent_error", "Агент відповів не JSON")
    if not isinstance(parsed, dict):
        return _fail("agent_error", "Агент відповів неочікуваним форматом")
    parsed.setdefault("ok", False)
    parsed.setdefault("code", "ok" if parsed["ok"] else "agent_error")
    return parsed


def _parse_http_error(e: urllib.error.HTTPError) -> dict:
    """Агент може віддавати структурований код і з 4xx (напр. 409 profile_busy).

    Приймаємо тіло лише якщо воно має рядковий code і не схоже на валідаційну
    помилку FastAPI (ключ detail): та містить вхідні дані.
    """
    try:
        parsed = json.loads(e.read())
    except Exception:  # noqa: BLE001
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("code"), str) and "detail" not in parsed:
        parsed.setdefault("ok", False)
        return parsed
    return _fail("agent_error", f"Агент повернув HTTP {e.code}")


def _bad(message: str) -> dict:
    return _fail("bad_request", message)


def _check_account(account_id: str, domain: str | None = None) -> dict | None:
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        return _bad("невірний account_id")
    if domain is not None and (not isinstance(domain, str) or not _DOMAIN_RE.fullmatch(domain)):
        return _bad("невірний домен")
    return None


# ---- контракт -----------------------------------------------------------------------


def health() -> dict:
    return _request("GET", "/health", timeout=HEALTH_TIMEOUT_S)


def _preflight() -> dict | None:
    """None, якщо агент відповідає; інакше готовий результат-помилка."""
    h = health()
    if h.get("ok"):
        return None
    if h.get("code") in ("agent_unreachable", "agent_auth", "agent_unconfigured"):
        return h
    return _fail("agent_unreachable", "Mac недоступний")


def login(
    account_id: str, domain: str, email: str, password: str, timeout_s: int = 300
) -> dict:
    err = _check_account(account_id, domain)
    if err:
        return err
    pre = _preflight()
    if pre:
        return pre
    return _request(
        "POST",
        "/v1/login",
        {
            "account_id": account_id,
            "domain": domain,
            "email": email,
            "password": password,
            "timeout_s": timeout_s,
        },
        timeout=timeout_s + 60,
    )


def login_status(account_id: str) -> dict:
    err = _check_account(account_id)
    if err:
        return err
    return _request(
        "GET", "/v1/login/status/" + urllib.parse.quote(account_id, safe=""), timeout=5
    )


def session_check(account_id: str, domain: str) -> dict:
    err = _check_account(account_id, domain)
    if err:
        return err
    return _request(
        "POST", "/v1/session/check", {"account_id": account_id, "domain": domain}, timeout=120
    )


def prepare(request_id: str, item_url: str, account_id: str, domain: str) -> dict:
    err = _check_account(account_id, domain)
    if err:
        return err
    pre = _preflight()
    if pre:
        return pre
    return _request(
        "POST",
        "/v1/prepare",
        {
            "request_id": request_id,
            "item_url": item_url,
            "account_id": account_id,
            "domain": domain,
        },
        timeout=300,
    )


def pay(checkout_id: str, expected_total_cents: int, currency: str) -> dict:
    if not checkout_id:
        return _bad("порожній checkout_id")
    return _request(
        "POST",
        "/v1/pay/" + urllib.parse.quote(checkout_id, safe=""),
        {"expected_total_cents": int(expected_total_cents), "currency": currency},
        timeout=150,  # агент чекає підтвердження до 90 с
    )


def cancel(checkout_id: str) -> dict:
    if not checkout_id:
        return _bad("порожній checkout_id")
    return _request(
        "POST", "/v1/cancel/" + urllib.parse.quote(checkout_id, safe=""), {}, timeout=30
    )


def profile_delete(account_id: str, domain: str) -> dict:
    err = _check_account(account_id, domain)
    if err:
        return err
    return _request(
        "POST", "/v1/profile/delete", {"account_id": account_id, "domain": domain}, timeout=30
    )
