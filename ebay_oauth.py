import base64
import hashlib
import hmac
import logging
import os
import time
import urllib.parse

import httpx

from config import Config

logger = logging.getLogger(__name__)

AUTH_HOSTS = {
    "production": "auth.ebay.com",
    "sandbox": "auth.sandbox.ebay.com",
}
API_HOSTS = {
    "production": "api.ebay.com",
    "sandbox": "api.sandbox.ebay.com",
}

STATE_TTL_SECONDS = 30 * 60
DEFAULT_USER_SCOPE = "https://api.ebay.com/oauth/api_scope"


class EbayOAuthError(Exception):
    def __init__(self, message: str, status_code: int | None = None, body: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _allow_buy_order() -> bool:
    return os.getenv("EBAY_OAUTH_ALLOW_BUY_ORDER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def effective_oauth_scope(raw_scope: str) -> str:
    """buy.order is Limited Release — including it in consent/token calls
    makes eBay return HTTP 400 invalid_request for most apps."""
    parts = [p for p in raw_scope.split() if p]
    if not _allow_buy_order():
        dropped = [p for p in parts if "buy.order" in p]
        parts = [p for p in parts if "buy.order" not in p]
        if dropped:
            logger.warning(
                "Пропускаю eBay scope %s (немає Limited Release). "
                "Увімкнути: EBAY_OAUTH_ALLOW_BUY_ORDER=1",
                dropped,
            )
    if not parts:
        parts = [DEFAULT_USER_SCOPE]
    return " ".join(parts)


def ru_name_problem(ru_name: str) -> str | None:
    ru = (ru_name or "").strip()
    if not ru:
        return (
            "RuName eBay порожній. У Developer → User Tokens створіть RuName "
            "і впишіть його назву в .env (не URL)."
        )
    if ru.lower().startswith("http://") or ru.lower().startswith("https://"):
        return (
            "У полі RuName зараз URL. Потрібна саме назва RuName "
            "(наприклад YourApp-PRD-abc-123). Auth Accepted URL "
            "реєструється лише в кабінеті eBay."
        )
    return None


def oauth_origin_problem(config: Config) -> str | None:
    """oauth_server на localhost — без нього callback після eBay логіну мертвий.

    Аналог Vinted proxy-gate: env може бути ок, а origin/тунель — ні.
    Не плутати з oauth_config_problem (лише .env) — це runtime-чек.
    """
    import socket

    port = int(getattr(config, "oauth_callback_port", 0) or 0)
    if port <= 0:
        return "Порт OAuth-сервера не заданий (OAUTH_CALLBACK_PORT)."
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return None
    except OSError:
        return (
            f"OAuth-сервер не слухає 127.0.0.1:{port}. "
            "Запустіть run.bat (oauth_server) і scripts\\oauth_tunnel_fix.bat — "
            "інакше після логіну eBay браузер не повернеться в бота (522 / "
            "«не бачить домен»)."
        )


def oauth_config_problem(config: Config) -> str | None:
    """Повне префлайт-перевіряння перед кнопкою «Підключити eBay»."""
    if not (config.ebay_client_id or "").strip():
        return "eBay Client ID порожній (налаштування сервера)."
    if not (config.ebay_client_secret or "").strip():
        return "eBay Client Secret порожній (налаштування сервера)."
    if not (config.oauth_state_secret or "").strip():
        return "OAuth state secret порожній (налаштування сервера)."
    if not (config.oauth_callback_base_url or "").strip():
        return (
            "Публічний URL OAuth-сервера порожній. Без нього після логіну "
            "на eBay браузер не повернеться в бота (часто Cloudflare 522)."
        )
    base = config.oauth_callback_base_url.strip().lower()
    if not (base.startswith("https://") or base.startswith("http://")):
        return "Публічний URL OAuth має починатись з https://."
    key = (config.accounts_encryption_key or "").strip()
    if not key:
        return (
            "Ключ шифрування акаунтів порожній — після логіну eBay токен "
            "не збережеться. Оператор має задати ACCOUNTS_ENCRYPTION_KEY."
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode())
    except Exception:
        return (
            "Ключ шифрування акаунтів невалідний (не Fernet). "
            "Згенеруйте новий і оновіть .env на сервері."
        )
    return ru_name_problem(config.ebay_ru_name)


def ebay_connect_problem(config: Config) -> str | None:
    """Env + живий origin (для UI «Мої акаунти»)."""
    return oauth_config_problem(config) or oauth_origin_problem(config)


def user_facing_oauth_error(exc: BaseException) -> str:
    """Короткий текст для власниці без сирих env-імен."""
    text = str(exc).lower()
    if "invalid_request" in text or "invalid request" in text:
        return (
            "eBay відхилив запит (invalid_request). Найчастіше: "
            "невірний RuName, у scope зайвий buy.order, або Auth Accepted URL "
            "у кабінеті не збігається з OAuth-сервером."
        )
    if "invalid_client" in text or "unauthorized" in text:
        return "eBay не прийняв Client ID/Secret. Попросіть оператора перевірити ключі."
    if "expired" in text or "протух" in text:
        return "Посилання протухло. У боті знову: Мої акаунти → Підключити eBay."
    return (
        "Не вдалось завершити підключення eBay. Спробуйте ще раз у боті. "
        f"Деталі для оператора: {exc}"
    )


def _sign_state(chat_id: int, secret: str) -> str:
    if not secret:
        raise ValueError("OAUTH_STATE_SECRET не заданий у .env")
    timestamp = str(int(time.time()))
    payload = f"{chat_id}:{timestamp}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    raw = f"{payload}:{signature}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def verify_state(state: str, secret: str) -> int | None:
    """Повертає chat_id, якщо підпис валідний і не протух; інакше None."""
    try:
        raw = base64.urlsafe_b64decode(state.encode()).decode()
        chat_id_str, timestamp_str, signature = raw.split(":")
    except (ValueError, UnicodeDecodeError):
        return None

    payload = f"{chat_id_str}:{timestamp_str}"
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    if time.time() - int(timestamp_str) > STATE_TTL_SECONDS:
        return None
    return int(chat_id_str)


def build_authorize_url(chat_id: int, config: Config) -> str:
    problem = oauth_config_problem(config)
    if problem:
        raise ValueError(problem)
    host = AUTH_HOSTS.get(config.ebay_environment, AUTH_HOSTS["production"])
    state = _sign_state(chat_id, config.oauth_state_secret)
    params = {
        "client_id": config.ebay_client_id.strip(),
        "redirect_uri": config.ebay_ru_name.strip(),
        "response_type": "code",
        "scope": effective_oauth_scope(config.ebay_oauth_scope),
        "state": state,
    }
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"https://{host}/oauth2/authorize?{query}"


def _error_from_response(response: httpx.Response) -> EbayOAuthError:
    try:
        payload = response.json()
        description = (
            payload.get("error_description")
            or payload.get("error")
            or payload.get("error_id")
            or response.text
        )
    except ValueError:
        description = response.text
    return EbayOAuthError(
        f"eBay OAuth HTTP {response.status_code}: {description}",
        status_code=response.status_code,
        body=response.text,
    )


async def exchange_code_for_token(code: str, config: Config) -> dict:
    host = API_HOSTS.get(config.ebay_environment, API_HOSTS["production"])
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://{host}/identity/v1/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.ebay_ru_name.strip(),
            },
            auth=(config.ebay_client_id.strip(), config.ebay_client_secret.strip()),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if response.status_code != 200:
        logger.error("eBay token exchange failed: %s %s", response.status_code, response.text)
        raise _error_from_response(response)
    return response.json()


async def refresh_user_token(refresh_token: str, config: Config) -> dict:
    host = API_HOSTS.get(config.ebay_environment, API_HOSTS["production"])
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://{host}/identity/v1/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": effective_oauth_scope(config.ebay_oauth_scope),
            },
            auth=(config.ebay_client_id.strip(), config.ebay_client_secret.strip()),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if response.status_code != 200:
        logger.error("eBay token refresh failed: %s %s", response.status_code, response.text)
        raise _error_from_response(response)
    return response.json()
