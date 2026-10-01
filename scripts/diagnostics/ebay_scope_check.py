"""Check the scopes of the stored eBay user token without printing the token.

Run on the bot server from the repository root:
    venv\\Scripts\\python.exe scripts\\diagnostics\\ebay_scope_check.py
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")


async def main() -> int:
    from accounts_db import get_account
    from config import load_config

    config = load_config()
    owner_raw = (os.getenv("OWNER_CLIENT_CHAT_ID") or os.getenv("OWNER_CHAT_ID") or "").strip()
    if not owner_raw.isdigit():
        print("FAIL: OWNER_CHAT_ID або OWNER_CLIENT_CHAT_ID не заданий")
        return 2

    account = get_account(
        int(owner_raw),
        "ebay",
        config.accounts_encryption_key,
        config.accounts_db_path,
    )
    if account is None:
        print(f"FAIL: eBay account not found for chat_id={owner_raw}")
        return 2

    basic = base64.b64encode(
        f"{config.ebay_client_id}:{config.ebay_client_secret}".encode()
    ).decode()
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            "https://api.ebay.com/identity/v1/oauth2/token/introspect",
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"token": account.access_token, "token_type_hint": "access_token"},
        )

    if response.status_code != 200:
        print(f"FAIL: eBay introspection HTTP {response.status_code}: {response.text[:300]}")
        return 1

    payload = response.json()
    scopes = str(payload.get("scope") or "").split()
    has_buy_order = "https://api.ebay.com/oauth/api_scope/buy.order" in scopes
    print(f"active={bool(payload.get('active'))}")
    print(f"username={payload.get('username') or '(hidden)'}")
    print(f"buy.order={'YES' if has_buy_order else 'NO'}")
    print("scopes:")
    for scope in scopes:
        print(f"  {scope}")
    return 0 if payload.get("active") and has_buy_order else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
