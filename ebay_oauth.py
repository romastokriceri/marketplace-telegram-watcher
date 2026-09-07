import base64
import hashlib
import hmac
import time
import urllib.parse

import httpx

from config import Config

AUTH_HOSTS = {
    "production": "auth.ebay.com",
    "sandbox": "auth.sandbox.ebay.com",
}
API_HOSTS = {
    "production": "api.ebay.com",
    "sandbox": "api.sandbox.ebay.com",
}

STATE_TTL_SECONDS = 15 * 60  # 15 хв на проходження логіну, потім лінк невалідний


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
    host = AUTH_HOSTS.get(config.ebay_environment, AUTH_HOSTS["production"])
    state = _sign_state(chat_id, config.oauth_state_secret)
    params = {
        "client_id": config.ebay_client_id,
        "redirect_uri": config.ebay_ru_name,
        "response_type": "code",
        "scope": config.ebay_oauth_scope,
        "state": state,
    }
    return f"https://{host}/oauth2/authorize?{urllib.parse.urlencode(params)}"


async def exchange_code_for_token(code: str, config: Config) -> dict:
    host = API_HOSTS.get(config.ebay_environment, API_HOSTS["production"])
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://{host}/identity/v1/oauth2/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.ebay_ru_name,
            },
            auth=(config.ebay_client_id, config.ebay_client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        response.raise_for_status()
        return response.json()


async def refresh_user_token(refresh_token: str, config: Config) -> dict:
    host = API_HOSTS.get(config.ebay_environment, API_HOSTS["production"])
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"https://{host}/identity/v1/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": config.ebay_oauth_scope,
            },
            auth=(config.ebay_client_id, config.ebay_client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        response.raise_for_status()
        return response.json()
