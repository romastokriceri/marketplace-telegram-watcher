"""A6d: перевірка Vinted проходиться у вікні агента, який чекає людину; агент сам нічого не натискає."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent

SECRET = "s3cret-for-tests"


def seq(values):
    """Async callable returning the given values in order; the last one repeats."""
    it = iter(values)
    last = [values[-1]]

    async def f(*a, **k):
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        return last[0]

    return f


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


class Ctx:
    def __init__(self):
        self.pages = []
        self.closed = False

    async def cookies(self):
        return []

    async def new_page(self):
        return FakePage()

    async def close(self):
        self.closed = True


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("MAC_AGENT_CHALLENGE_WAIT_S", "0.5")
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())


def session(monkeypatch, *, captcha, marker, blocked=seq([False])):
    ctx = Ctx()

    async def fake_ctx(key, account_id, domain):
        return ctx

    async def noop(*a, **k):
        return None

    async def out(page):
        return True

    monkeypatch.setattr(mac_agent.agent, "_profile_context", fake_ctx)
    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", out)
    monkeypatch.setattr(mac_agent, "_settle_page", noop)
    monkeypatch.setattr(mac_agent, "_careful_pause", noop)
    monkeypatch.setattr(mac_agent, "_careful_blocked", blocked)
    monkeypatch.setattr(mac_agent, "_captcha_on_page", captcha)
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker)

    async def post():
        transport = httpx.ASGITransport(app=mac_agent.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
            return await client.post(
                "/v1/session/check", json={"account_id": "test1", "domain": "vinted.fr"},
                headers={"X-Mac-Agent-Secret": SECRET},
            )

    body = run(post()).json()
    return body, ctx


def test_solved_check_in_the_window_becomes_ok(monkeypatch):
    body, ctx = session(monkeypatch, captcha=seq([True, True, False]), marker=seq([True]))
    assert body["ok"] is True and body["code"] == "ok" and body["logged_in"] is True
    assert ctx.closed is True


def test_no_one_solves_it_times_out_without_any_click_or_retry(monkeypatch):
    body, ctx = session(monkeypatch, captcha=seq([True]), marker=seq([False]))
    assert body["ok"] is False and body["code"] == "datadome_challenge"
    assert ctx.closed is True


def test_check_solved_but_no_account_is_login_required(monkeypatch):
    body, _ = session(monkeypatch, captcha=seq([True, False]), marker=seq([False]))
    assert body["ok"] is False and body["code"] == "login_required" and body["logged_in"] is False


def test_block_page_during_the_wait_starts_the_cooldown(monkeypatch):
    body, _ = session(monkeypatch, captcha=seq([True]), marker=seq([False]), blocked=seq([False, True]))
    assert body["code"] == "blocked" and body["ok"] is False
    assert mac_agent._block_cooldown_left("test1") > 0


def test_no_challenge_keeps_the_normal_fast_path(monkeypatch):
    body, _ = session(monkeypatch, captcha=seq([False]), marker=seq([True]))
    assert body["ok"] is True and body["code"] == "ok"


def test_the_wait_is_configurable_and_default_is_five_minutes(monkeypatch):
    monkeypatch.delenv("MAC_AGENT_CHALLENGE_WAIT_S", raising=False)
    assert mac_agent._challenge_wait_s() == 300.0
    monkeypatch.setenv("MAC_AGENT_CHALLENGE_WAIT_S", "42")
    assert mac_agent._challenge_wait_s() == 42.0


class TargetClosedError(Exception):
    pass


def test_window_closed_during_the_wait_is_reported_as_window_closed(monkeypatch):
    async def closed(self, ms):
        raise TargetClosedError("Target page, context or browser has been closed")

    monkeypatch.setattr(FakePage, "wait_for_timeout", closed)
    body, ctx = session(monkeypatch, captcha=seq([True]), marker=seq([False]))
    assert body["code"] == "window_closed" and body["ok"] is False
    assert "browser_error" != body["code"] and ctx.closed is True


def test_logged_in_account_is_ok_even_when_the_page_text_triggers_the_challenge_detector(monkeypatch):
    """Regression: a normal logged-in page was reported as datadome_challenge after a 5-minute wait."""
    body, ctx = session(monkeypatch, captcha=seq([True]), marker=seq([True]))
    assert body["ok"] is True and body["code"] == "ok" and body["logged_in"] is True
    assert ctx.closed is True
