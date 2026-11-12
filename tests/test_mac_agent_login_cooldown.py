"""A3: у cooldown після блокування /v1/login не відкриває Chrome і не заходить на сайт."""

from __future__ import annotations

import asyncio
import time

import httpx

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent

SECRET = "s3cret-for-tests"
BODY = {"account_id": "test1", "domain": "vinted.fr", "email": "a@b.co", "password": "x", "timeout_s": 30}


def _post(headers):
    async def go():
        transport = httpx.ASGITransport(app=mac_agent.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
            return await client.post("/v1/login", json=BODY, headers=headers)

    return asyncio.run(go())


def test_login_during_cooldown_does_not_open_chrome(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "0.1")
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    block = tmp_path / "block_until"
    block.write_text(str(time.time() + 3600))
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", block)
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    opened = []

    async def must_not_open(*a, **k):
        opened.append(1)
        raise AssertionError("Chrome must not open during the block cooldown")

    monkeypatch.setattr(mac_agent.agent, "_profile_context", must_not_open)
    r = _post({"X-Mac-Agent-Secret": SECRET}).json()
    assert r["ok"] is False and r["code"] == "blocked" and "Chrome не відкривався" in r["message"]
    assert opened == []
