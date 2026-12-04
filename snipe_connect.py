"""Signed connect-portal helpers and per-user BidSlammer key resolution."""

from __future__ import annotations

import urllib.parse

import accounts_db
from config import Config
from vinted_connect import connect_config_problem, mint_token, verify_token

PLATFORM_BIDSLAMMER = "bidslammer"
BIDSLAMMER_SIGNUP_URL = "https://www.bidslammer.com/"


def resolve_provider_credentials(
    requester_id: int | None,
    config: Config,
    provider: str = PLATFORM_BIDSLAMMER,
) -> str | None:
    """Resolve stored credentials/key for a sniper provider from accounts_db."""
    from snipe.provider import normalize_provider

    plat = normalize_provider(provider)
    candidates: list[int] = []
    for raw in (
        requester_id,
        getattr(config, "owner_chat_id", None),
        getattr(config, "owner_client_chat_id", None),
    ):
        if not raw:
            continue
        cid = int(raw)
        if cid not in candidates:
            candidates.append(cid)

    for cid in candidates:
        try:
            acc = accounts_db.get_account(
                cid,
                plat,
                config.accounts_encryption_key,
                config.accounts_db_path,
            )
        except Exception:
            acc = None
        if acc and (acc.access_token or "").strip():
            return acc.access_token.strip()
    return None


def build_snipe_connect_url(chat_id: int, config: Config) -> str:
    """Build signed URL to the domain form where a client links BidSlammer + eBay."""
    problem = connect_config_problem(config)
    if problem:
        raise ValueError(problem)
    base = config.oauth_callback_base_url.strip().rstrip("/")
    token = mint_token(chat_id, config.oauth_state_secret.strip())
    query = urllib.parse.urlencode({"token": token})
    return f"{base}/snipe/connect?{query}"


def resolve_user_bidslammer_api_key(
    requester_id: int | None,
    config: Config,
) -> str | None:
    """Resolve per-user BidSlammer API key from accounts_db (None if using global .env)."""
    candidates: list[int] = []
    for raw in (
        requester_id,
        getattr(config, "owner_chat_id", None),
        getattr(config, "owner_client_chat_id", None),
    ):
        if not raw:
            continue
        cid = int(raw)
        if cid not in candidates:
            candidates.append(cid)

    for cid in candidates:
        try:
            acc = accounts_db.get_account(
                cid,
                PLATFORM_BIDSLAMMER,
                config.accounts_encryption_key,
                config.accounts_db_path,
            )
        except Exception:
            acc = None
        if acc and (acc.access_token or "").strip():
            return acc.access_token.strip()
    return None


def resolve_bidslammer_api_key(
    requester_id: int | None,
    config: Config,
) -> str | None:
    """Resolve BidSlammer API key: per-user DB entry first, then global .env fallback."""
    user_key = resolve_user_bidslammer_api_key(requester_id, config)
    if user_key:
        return user_key
    fallback = (getattr(config, "bidslammer_api_key", "") or "").strip()
    return fallback or None


__all__ = [
    "BIDSLAMMER_SIGNUP_URL",
    "PLATFORM_BIDSLAMMER",
    "build_snipe_connect_url",
    "connect_config_problem",
    "resolve_bidslammer_api_key",
    "resolve_user_bidslammer_api_key",
    "verify_token",
]
