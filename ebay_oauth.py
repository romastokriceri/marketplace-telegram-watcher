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

STATE_TTL_SECONDS = 15 * 60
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
        return "EBAY_RU_NAME порожній — у кабінеті eBay (User Tokens) треба створити RuName і вписати його в .env."
    if ru.lower().startswith("http://") or ru.lower().startswith("https://"):
        return (
            "EBAY_RU_NAME зараз виглядає як URL. eBay очікує RuName "
            "(наприклад YourApp-PRD-abc-123), а не https://.../ebay/callback. "
            "Auth Accepted URL реєструється в кабінеті, у .env йде саме RuName."
        )
    return None


def oauth_config_problem(config: Config) -> str | None:
    if not (config.ebay_client_id or "").strip():
        return "EBAY_CLIENT_ID порожній."
    if not (config.oauth_state_secret or "").strip():
        return "OAUTH_STATE_SECRET порожній."
    return ru_name_problem(config.ebay_ru_name)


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
