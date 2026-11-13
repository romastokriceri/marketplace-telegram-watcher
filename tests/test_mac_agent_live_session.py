"""A6b: сесія за refresh_token_web (не за кнопкою на головній); keepalive пропускає профілі без сесії."""

from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent, _profile_file_has_live_refresh, _refresh_live

SECRET = "s3cret-for-tests"
CHROME_OFFSET = 11644473600


def chrome_us(unix_s):
    return int((unix_s + CHROME_OFFSET) * 1_000_000)


def make_cookie_db(profile, rows):
    db = profile / "Default" / "Cookies"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("create table cookies (host_key text, name text, expires_utc integer)")
    con.executemany("insert into cookies values (?,?,?)", rows)
    con.commit()
    con.close()


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(profiles))
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MIN_S", "0")
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MAX_S", "0")
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    monkeypatch.setattr(mac_agent, "_KEEPALIVE", {"running": False, "started_at": 0, "finished_at": 0, "results": []})
    return profiles


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- refresh_token_web у списку cookie


def test_refresh_live_needs_a_persistent_unexpired_refresh_token():
    now = time.time()
    assert _refresh_live([{"name": "refresh_token_web", "expires": now + 3600}]) is True
    assert _refresh_live([{"name": "refresh_token_web", "expires": now - 60}]) is False
    assert _refresh_live([{"name": "refresh_token_web", "expires": -1}]) is False  # session cookie
    assert _refresh_live([{"name": "refresh_token_web"}]) is False
    assert _refresh_live([{"name": "access_token_web", "expires": now + 3600}]) is False
    assert _refresh_live([]) is False and _refresh_live(None) is False


# ---------------------------------------------------------------- той самий сигнал з файлу


def test_file_check_reads_expiry_and_ignores_other_hosts(env):
    now = time.time()
    live = env / "acct-a-vinted.fr"
    make_cookie_db(live, [(".www.vinted.fr", "refresh_token_web", chrome_us(now + 86400))])
    expired = env / "acct-b-vinted.fr"
    make_cookie_db(expired, [(".www.vinted.fr", "refresh_token_web", chrome_us(now - 86400))])
    other = env / "acct-c-vinted.fr"
    make_cookie_db(other, [(".example.com", "refresh_token_web", chrome_us(now + 86400))])
    missing = env / "acct-d-vinted.fr"
    missing.mkdir()
    assert _profile_file_has_live_refresh(live) is True
    assert _profile_file_has_live_refresh(expired) is False
    assert _profile_file_has_live_refresh(other) is False
    assert _profile_file_has_live_refresh(missing) is False


def test_file_check_never_writes_to_the_profile(env):
    now = time.time()
    profile = env / "acct-a-vinted.fr"
    make_cookie_db(profile, [(".www.vinted.fr", "refresh_token_web", chrome_us(now + 86400))])
    before = (profile / "Default" / "Cookies").read_bytes()
    _profile_file_has_live_refresh(profile)
    assert (profile / "Default" / "Cookies").read_bytes() == before
    assert not list(profile.rglob("*journal*"))


# ---------------------------------------------------------------- keepalive


def test_keepalive_skips_profiles_without_a_live_session_and_opens_no_chrome(env, monkeypatch):
    now = time.time()
    (env / "acct-a-vinted.fr").mkdir()  # no cookies at all
    make_cookie_db(env / "acct-b-vinted.fr", [(".www.vinted.fr", "refresh_token_web", chrome_us(now + 86400))])
    calls = []

    async def fake(payload):
        calls.append(payload.account_id)
        return mac_agent.SessionCheckResponse(ok=True, code="ok", message="x", logged_in=True)

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)
    results = run(mac_agent._run_keepalive())
    assert calls == ["b"]
    assert results == [
        {"profile": "acct-a-vinted.fr", "code": "no_session"},
        {"profile": "acct-b-vinted.fr", "code": "ok"},
    ]


def test_keepalive_default_interval_is_24_hours(monkeypatch):
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_H", raising=False)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(mac_agent.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(mac_agent, "_start_keepalive", lambda: True)
    with pytest.raises(asyncio.CancelledError):
        run(mac_agent._keepalive_scheduler())
    assert sleeps[1] == 24 * 3600


# ---------------------------------------------------------------- session/check


class FakePage:
    url = "https://www.vinted.fr/"

    async def goto(self, url, **kw):
        self.url = url

    async def reload(self, **kw):
        pass

    async def wait_for_load_state(self, *a, **k):
        pass

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)


class FakeCtx:
    def __init__(self, cookies):
        self.cookies_list = cookies
        self.pages = []

    async def cookies(self):
        return list(self.cookies_list)

    async def new_page(self):
        return FakePage()

    async def close(self):
        pass


def check_session(monkeypatch, cookies, logged_out_dom):
    ctx = FakeCtx(cookies)

    async def fake_ctx(key, account_id, domain):
        return ctx

    async def noop(*a, **k):
        return None

    async def no(*a, **k):
        return False

    async def dom(page):
        return logged_out_dom

    monkeypatch.setattr(mac_agent.agent, "_profile_context", fake_ctx)
    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", dom)
    monkeypatch.setattr(mac_agent, "_settle_page", noop)
    monkeypatch.setattr(mac_agent, "_careful_blocked", no)
    monkeypatch.setattr(mac_agent, "_captcha_on_page", no)
    monkeypatch.setattr(mac_agent, "_careful_pause", noop)

    async def post():
        transport = httpx.ASGITransport(app=mac_agent.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
            return await client.post(
                "/v1/session/check", json={"account_id": "test1", "domain": "vinted.fr"},
                headers={"X-Mac-Agent-Secret": SECRET},
            )

    return run(post()).json()


def test_live_refresh_token_is_enough_even_if_the_header_shows_a_login_button(monkeypatch):
    now = time.time()
    r = check_session(monkeypatch, [{"name": "refresh_token_web", "expires": now + 86400}], logged_out_dom=True)
    assert r["ok"] is True and r["code"] == "ok" and r["logged_in"] is True


def test_no_refresh_token_and_a_login_button_is_still_login_required(monkeypatch):
    r = check_session(monkeypatch, [], logged_out_dom=True)
    assert r["ok"] is False and r["code"] == "login_required"


def test_an_expired_refresh_token_is_login_required(monkeypatch):
    now = time.time()
    r = check_session(monkeypatch, [{"name": "refresh_token_web", "expires": now - 60}], logged_out_dom=True)
    assert r["ok"] is False and r["code"] == "login_required"
