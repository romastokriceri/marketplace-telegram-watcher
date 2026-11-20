"""Підписані one-time лінки для Vinted Connect (логін-портал).

Клієнт НЕ вводить RuName і НЕ кладе JSON на сервер вручну.
Оператор раз прописує OAUTH_CALLBACK_BASE_URL + OAUTH_STATE_SECRET у .env.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse

from config import Config

TOKEN_TTL_SECONDS = 30 * 60

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
    "es": "vinted.es",
    "it": "vinted.it",
    "pl": "vinted.pl",
}

# Офіційна реєстрація в браузері (не Playwright Connect).
SIGNUP_PATH = "/member/signup/select_type?ref_url=%2F"


def signup_url(domain: str) -> str:
    host = DOMAIN_HOSTS.get((domain or "").strip().lower(), DOMAIN_HOSTS["de"])
    return f"https://www.{host}{SIGNUP_PATH}"


def signup_urls() -> list[tuple[str, str]]:
    """[(code, url), ...] для кнопок у Telegram."""
    return [(code, signup_url(code)) for code in DOMAIN_HOSTS]


def connect_config_problem(config: Config) -> str | None:
    if not (config.oauth_state_secret or "").strip():
        return "OAUTH_STATE_SECRET порожній."
    if not (config.oauth_callback_base_url or "").strip():
        return (
            "OAUTH_CALLBACK_BASE_URL порожній — публічний https-URL "
            "oauth_server (той самий, що для eBay callback)."
        )
    if not (config.accounts_encryption_key or "").strip():
        return "ACCOUNTS_ENCRYPTION_KEY порожній."
    return None


def mint_token(chat_id: int, secret: str) -> str:
    if not secret:
        raise ValueError("OAUTH_STATE_SECRET не заданий")
    timestamp = str(int(time.time()))
    payload = f"{chat_id}:{timestamp}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    raw = f"{payload}:{signature}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def verify_token(token: str, secret: str) -> int | None:
    """Повертає chat_id або None."""
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        chat_id_str, timestamp_str, signature = raw.split(":")
    except (ValueError, UnicodeDecodeError):
        return None
    payload = f"{chat_id_str}:{timestamp_str}"
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if time.time() - int(timestamp_str) > TOKEN_TTL_SECONDS:
        return None
    return int(chat_id_str)


def build_connect_url(
    chat_id: int, config: Config, *, mode: str = "login", domain: str = ""
) -> str:
    problem = connect_config_problem(config)
    if problem:
        raise ValueError(problem)
    base = config.oauth_callback_base_url.strip().rstrip("/")
    token = mint_token(chat_id, config.oauth_state_secret.strip())
    mode_norm = (mode or "login").strip().lower()
    if mode_norm not in {"login", "register"}:
        mode_norm = "login"
    params = {"token": token, "mode": mode_norm}
    dom = (domain or "").strip().lower()
    if dom in DOMAIN_HOSTS:
        params["domain"] = dom
    q = urllib.parse.urlencode(params)
    return f"{base}/vinted/connect?{q}"
