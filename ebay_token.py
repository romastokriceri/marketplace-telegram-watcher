"""
Спільна логіка "видай дійсний eBay access_token для юзера, рефрешачи за
потреби". Винесено окремо від ebay_sniper.py, бо той самий код потрібен і
telegram-команді /snipe (щоб одразу перевірити лот при створенні завдання),
і самому сніперу в момент пострілу.

TODO: якщо в ebay_oauth.py вже є еквівалент refresh — видалити дублікат
звідси і переключити обидва місця виклику на нього.
"""
import base64
import logging
import time

import httpx

import accounts_db
from config import Config
from ebay_oauth import effective_oauth_scope

logger = logging.getLogger(__name__)

OAUTH_TOKEN_URL_PRODUCTION = "https://api.ebay.com/identity/v1/oauth2/token"
OAUTH_TOKEN_URL_SANDBOX = "https://api.sandbox.ebay.com/identity/v1/oauth2/token"

TOKEN_REFRESH_BUFFER_SECONDS = 120


class TokenRefreshError(Exception):
    pass


async def _refresh_token(refresh_token: str, config: Config) -> dict:
    url = OAUTH_TOKEN_URL_SANDBOX if config.ebay_environment == "sandbox" else OAUTH_TOKEN_URL_PRODUCTION
    basic = base64.b64encode(f"{config.ebay_client_id}:{config.ebay_client_secret}".encode()).decode()

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "scope": effective_oauth_scope(config.ebay_oauth_scope),
            },
        )
    if resp.status_code != 200:
        raise TokenRefreshError(f"eBay token refresh failed: {resp.status_code} {resp.text}")
    return resp.json()


async def ensure_fresh_token(owner_chat_id: int, config: Config) -> str | None:
    """None означає: акаунт не підключений, або рефреш-токен відсутній/недійсний —
    викликач має попросити юзера перепідключити eBay в «🔐 Мої акаунти»."""
    try:
        account = accounts_db.get_account(
            owner_chat_id,
            "ebay",
            config.accounts_encryption_key,
            config.accounts_db_path,
        )
    except Exception:
        # Аналог «сесія пошкоджена»: ключ ротували / blob битий — не падати в снайпі.
        logger.exception(
            "owner=%s: eBay token decrypt failed — need reauth", owner_chat_id
        )
        return None
    if account is None:
        return None

    if account.expires_at - time.time() > TOKEN_REFRESH_BUFFER_SECONDS:
        return account.access_token

    if not account.refresh_token:
        logger.warning(
            "owner=%s: access token expired and no refresh_token stored", owner_chat_id
        )
        return None

    try:
        token_data = await _refresh_token(account.refresh_token, config)
    except TokenRefreshError:
        logger.exception("owner=%s: refresh failed", owner_chat_id)
        return None
    except Exception:
        logger.exception("owner=%s: refresh unexpected error", owner_chat_id)
        return None

    try:
        accounts_db.save_account(
            chat_id=owner_chat_id,
            platform="ebay",
            access_token=token_data["access_token"],
            refresh_token=token_data.get("refresh_token", account.refresh_token),
            expires_at=time.time() + float(token_data.get("expires_in") or 0),
            encryption_key=config.accounts_encryption_key,
            db_path=config.accounts_db_path,
        )
    except Exception:
        logger.exception("owner=%s: could not persist refreshed eBay token", owner_chat_id)
        # Токен ще валідний для цього запиту, навіть якщо save впав.
        return token_data.get("access_token")
    return token_data["access_token"]
