"""A6c: вхід за маркерами шапки (user-menu-button без header--login-button); keepalive лише для зазначених акаунтів."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent

SECRET = "s3cret-for-tests"
LOGGED = "[data-testid='user-menu-button']"
GUEST = "[data-testid='header--login-button']"


class Loc:
    def __init__(self, visible):
        self.visible = visible

    @property
    def first(self):
        return self

    async def count(self):
        return 1 if self.visible else 0

    async def is_visible(self, timeout=0):
        return bool(self.visible)


class MarkerPage:
    url = "https://www.vinted.fr/"

    def __init__(self, visible=()):
        self.visible = set(visible)

    def locator(self, selector):
        return Loc(selector in self.visible)

    async def goto(self, url, **kw):
        self.url = url

    async def reload(self, **kw):
        pass

    async def wait_for_load_state(self, *a, **k):
        pass

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)


class Ctx:
    def __init__(self, page, cookies=()):
        self.page = page
        self.pages = []
        self._cookies = list(cookies)

    async def cookies(self):
        return list(self._cookies)

    async def new_page(self):
        return self.page

    async def close(self):
        pass


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MIN_S", "0")
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MAX_S", "0")
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_ACCOUNTS", raising=False)
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    monkeypatch.setattr(mac_agent, "_KEEPALIVE", {"running": False, "started_at": 0, "finished_at": 0, "results": []})


# ---------------------------------------------------------------- маркери


def test_marker_needs_the_account_menu_and_no_guest_button():
    def logged(visible):
        return run(mac_agent._marker_logged_in(MarkerPage(visible)))

    assert logged({LOGGED}) is True
    assert logged(set()) is False
    assert logged({GUEST}) is False
    assert logged({LOGGED, GUEST}) is False


# ---------------------------------------------------------------- session/check


def check(monkeypatch, page, cookies=()):
    ctx = Ctx(page, cookies)

    async def fake_ctx(key, account_id, domain):
        return ctx

    async def noop(*a, **k):
        return None

    async def no(*a, **k):
        return False

    async def out(page):
        return True

    monkeypatch.setattr(mac_agent.agent, "_profile_context", fake_ctx)
    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", out)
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


def test_logged_in_account_is_ok(monkeypatch):
    r = check(monkeypatch, MarkerPage({LOGGED}))
    assert r["ok"] is True and r["code"] == "ok" and r["logged_in"] is True


def test_guest_with_a_refresh_token_is_not_logged_in(monkeypatch):
    """test2 case: a guest profile holds refresh_token_web and still must not count as logged in."""
    refresh = [{"name": "refresh_token_web", "expires": 9999999999.0}]
    r = check(monkeypatch, MarkerPage({GUEST}), cookies=refresh)
    assert r["ok"] is False and r["code"] == "login_required"


def test_guest_without_cookies_is_not_logged_in(monkeypatch):
    r = check(monkeypatch, MarkerPage({GUEST}))
    assert r["ok"] is False and r["code"] == "login_required"


def test_both_markers_visible_is_not_logged_in(monkeypatch):
    r = check(monkeypatch, MarkerPage({LOGGED, GUEST}))
    assert r["ok"] is False and r["code"] == "login_required"


# ---------------------------------------------------------------- keepalive: лише зазначені акаунти


def test_keepalive_targets_are_empty_unless_listed(monkeypatch):
    make = mac_agent._profile_for
    make("test1", "vinted.fr").mkdir(parents=True)
    assert mac_agent._keepalive_targets() == []
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_ACCOUNTS", "test1")
    assert mac_agent._keepalive_targets() == [("test1", "vinted.fr")]


def test_keepalive_checks_only_the_listed_accounts(monkeypatch):
    for name in ("acct-a-vinted.fr", "acct-b-vinted.fr", "acct-c-vinted.fr"):
        (mac_agent._profiles_root() / name).mkdir(parents=True)
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_ACCOUNTS", " b , c ")
    calls = []

    async def fake(payload):
        calls.append(payload.account_id)
        return mac_agent.SessionCheckResponse(ok=True, code="ok", message="x", logged_in=True)

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)
    results = run(mac_agent._run_keepalive())
    assert calls == ["b", "c"]
    assert [r["profile"] for r in results] == ["acct-b-vinted.fr", "acct-c-vinted.fr"]


def test_keepalive_does_nothing_when_no_accounts_are_listed(monkeypatch):
    (mac_agent._profiles_root() / "acct-a-vinted.fr").mkdir(parents=True)
    calls = []

    async def fake(payload):
        calls.append(payload.account_id)
        return mac_agent.SessionCheckResponse(ok=True, code="ok", message="x", logged_in=True)

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)
    assert run(mac_agent._run_keepalive()) == [] and calls == []
