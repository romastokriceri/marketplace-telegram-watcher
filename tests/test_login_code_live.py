"""Live email/2FA code during a running Vinted login: agent queue, endpoint, server helpers.

Fake everything: no Playwright, no network. The code itself must never appear in output.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

import mac_client
import vinted_login_flow as vlf
from checkout import mac_agent

SECRET = {"X-Mac-Agent-Secret": "s3cret-for-tests"}
OTP = "482913"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SECRET", "s3cret-for-tests")
    mac_agent._STAGES.clear()
    mac_agent._LOGIN_OTPS.clear()
    yield
    mac_agent._STAGES.clear()
    mac_agent._LOGIN_OTPS.clear()


def run(coro):
    return asyncio.run(coro)


async def call(path: str, body: dict, headers=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.post(path, json=body, headers=headers)


# ---------------------------------------------------------------- agent queue


def test_code_is_queued_only_while_a_login_waits_for_a_person():
    assert mac_agent.queue_login_code("test1", OTP) == "no_login_running"
    mac_agent.set_stage("test1", "typing", "password")
    assert mac_agent.queue_login_code("test1", OTP) == "no_login_running"
    mac_agent.set_stage("test1", "waiting_human", "email_code")
    assert mac_agent.queue_login_code("test1", OTP) == "queued"


def test_bad_account_and_bad_code_are_rejected():
    mac_agent.set_stage("test1", "waiting_human", "email_code")
    assert mac_agent.queue_login_code("bad id!", OTP) == "bad_account"
    for bad in ("123", "12 34 56", "x" * 11, "", "12-345"):
        assert mac_agent.queue_login_code("test1", bad) == "bad_code"
    assert mac_agent._LOGIN_OTPS == {}


def test_code_is_used_once_and_expires(monkeypatch):
    mac_agent.set_stage("test1", "waiting_human", "email_code")
    assert mac_agent.queue_login_code("test1", OTP) == "queued"
    assert mac_agent._take_login_code("test1") == OTP
    assert mac_agent._take_login_code("test1") is None

    assert mac_agent.queue_login_code("test1", OTP) == "queued"
    now = mac_agent.time.monotonic()
    monkeypatch.setattr(mac_agent.time, "monotonic", lambda: now + mac_agent._LOGIN_OTP_TTL_S + 1)
    assert mac_agent._take_login_code("test1") is None


def test_code_selectors_accept_an_env_extra(monkeypatch):
    assert mac_agent._login_code_selectors() == mac_agent._LOGIN_CODE_SEL
    monkeypatch.setenv("MAC_AGENT_LOGIN_CODE_SEL", "input[name='otp']")
    assert mac_agent._login_code_selectors()[0] == "input[name='otp']"


def test_code_field_detection_never_raises_on_a_page_without_locator():
    class Bare:
        pass

    assert run(mac_agent._login_code_field(Bare())) is None


def test_code_field_detection_returns_the_first_visible_selector(monkeypatch):
    async def visible(page, sel):
        return sel == "input[name*='code' i]"

    monkeypatch.setattr(mac_agent, "_careful_visible", visible)
    assert run(mac_agent._login_code_field(object())) == "input[name*='code' i]"


# ---------------------------------------------------------------- endpoint


def test_endpoint_requires_the_secret_and_reports_status():
    async def go():
        assert (await call("/v1/login/code", {"account_id": "test1", "otp": OTP}, headers={})).status_code == 401
        r = (await call("/v1/login/code", {"account_id": "test1", "otp": OTP})).json()
        assert r["ok"] is False and r["code"] == "no_login_running"
        mac_agent.set_stage("test1", "waiting_human", "email_code")
        r = (await call("/v1/login/code", {"account_id": "test1", "otp": OTP})).json()
        assert r["ok"] is True and r["code"] == "queued"
        assert OTP not in str(r)

    run(go())


def test_endpoint_rejects_a_too_short_code():
    r = run(call("/v1/login/code", {"account_id": "test1", "otp": "12"}))
    assert r.status_code == 422


# ---------------------------------------------------------------- server side


def test_stage_text_prompts_for_a_code_and_keeps_old_texts():
    assert vlf.stage_text({"stage": "waiting_human", "detail": "email_code"}) == vlf.CODE_PROMPT_TEXT
    assert vlf.stage_text({"stage": "waiting_human", "detail": "code_field_not_found"}) == vlf.CODE_FIELD_MISSING_TEXT
    assert vlf.stage_text({"stage": "typing", "detail": "code"}) == vlf.CODE_TYPING_TEXT
    assert vlf.stage_text({"stage": "waiting_human", "detail": "captcha"}) == vlf.STAGE_TEXTS["waiting_human"]
    assert vlf.stage_text({"stage": "typing", "detail": "password"}) == vlf.STAGE_TEXTS["typing"]
    assert vlf.stage_text({"stage": "nope"}) is None


def test_mac_client_login_code_validates_before_any_request(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not reach the network")

    monkeypatch.setattr(mac_client, "_request", boom)
    assert mac_client.login_code("bad id", OTP)["code"] == "bad_request"
    assert mac_client.login_code("c1", "12")["code"] == "bad_request"


def test_submit_login_code_returns_only_ok_and_code(monkeypatch):
    seen = {}

    def fake(account_id, otp):
        seen["args"] = (account_id, otp)
        return {"ok": True, "code": "queued", "message": "x"}

    monkeypatch.setattr(mac_client, "login_code", fake)
    out = run(vlf.submit_login_code(777, OTP))
    assert out == {"ok": True, "code": "queued"}
    assert seen["args"] == ("c777", OTP)

    monkeypatch.setattr(mac_client, "login_code", lambda a, o: {"ok": False, "code": "no_login_running"})
    assert run(vlf.submit_login_code(777, OTP)) == {"ok": False, "code": "no_login_running"}

    monkeypatch.setattr(mac_client, "login_code", lambda a, o: {"ok": True, "code": "WEIRD CODE!"})
    assert run(vlf.submit_login_code(777, OTP)) == {"ok": False, "code": "agent_error"}
