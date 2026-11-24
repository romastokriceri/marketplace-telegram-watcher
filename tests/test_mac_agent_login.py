"""A3: login stages, /v1/session/check, bad_credentials hook, gates and captcha wiring.

Fake page/context only: no Playwright, no network, no real Vinted. The real
~/.vinted_agent_block_until file is never touched (redirected to tmp_path).
"""

from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx
import pytest

import vinted_session_capture
from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent, LoginRequest, profile_key

SECRET = {"X-Mac-Agent-Secret": "s3cret-for-tests"}
PASSWORD = "Sup3r-Secret-Pass!"
EMAIL = "someone.private@example.org"


def jwt(exp_in: float) -> str:
    def b64(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'none'})}.{b64({'exp': time.time() + exp_in})}.sig"


FRESH = [{"name": "access_token_web", "value": jwt(3600)}]
EXPIRED = [{"name": "access_token_web", "value": jwt(-3600)}]


class FakeKeyboard:
    def __init__(self) -> None:
        self.pressed: list[str] = []

    async def press(self, key: str) -> None:
        self.pressed.append(key)


class FakePage:
    """Deliberately has NO click/locator: any unexpected click fails the test."""

    def __init__(self, url: str = "https://www.vinted.fr/") -> None:
        self.url = url
        self.reloads = 0
        self.keyboard = FakeKeyboard()

    async def goto(self, url, **kw):
        self.url = url

    async def reload(self, **kw):
        self.reloads += 1

    async def wait_for_load_state(self, *a, **k):
        pass

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)


class FakeCtx:
    def __init__(self, page: FakePage, cookies=None) -> None:
        self.pages = [page]
        self._cookies = cookies if cookies is not None else []
        self.cookie_fn = None
        self.closed = False

    async def cookies(self):
        return self.cookie_fn() if self.cookie_fn else list(self._cookies)

    async def new_page(self):
        return self.pages[0]

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", "s3cret-for-tests")
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "0.1")
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.delenv("MAC_AGENT_LOGIN_ERROR_SEL", raising=False)
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "block_until")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    mac_agent._STAGES.clear()
    yield
    mac_agent._STAGES.clear()


def run(coro):
    return asyncio.run(coro)


async def call(method: str, path: str, json_body=None, headers=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.request(method, path, json=json_body, headers=headers)


# ---------------------------------------------------------------- stages


def test_unknown_account_is_idle():
    assert mac_agent.get_stage("nobody") == {"stage": "idle", "since": 0, "detail": ""}
    assert mac_agent.get_stage("bad id!") == {"stage": "idle", "since": 0, "detail": ""}


def test_stage_since_changes_only_when_stage_changes(monkeypatch):
    clock = iter([100, 105, 110])  # one tick per set_stage call
    monkeypatch.setattr(mac_agent, "_now", lambda: next(clock))
    mac_agent.set_stage("test1", "typing", "email")
    mac_agent.set_stage("test1", "typing", "password")  # same stage: `since` stays 100
    assert mac_agent.get_stage("test1") == {"stage": "typing", "since": 100, "detail": "password"}
    mac_agent.set_stage("test1", "submitted")
    assert mac_agent.get_stage("test1") == {"stage": "submitted", "since": 110, "detail": ""}


def test_stage_rejects_unknown_names_and_ignores_bad_accounts():
    with pytest.raises(ValueError):
        mac_agent.set_stage("test1", "exploded")
    mac_agent.set_stage("../x", "typing")
    assert mac_agent._STAGES == {}


def test_stage_detail_is_truncated_and_stale_entries_pruned(monkeypatch):
    monkeypatch.setattr(mac_agent, "_now", lambda: 1_000)
    mac_agent.set_stage("old", "typing")
    monkeypatch.setattr(mac_agent, "_now", lambda: 1_000 + 7 * 3600)
    mac_agent.set_stage("new", "gates", "x" * 500)
    assert len(mac_agent.get_stage("new")["detail"]) == 120
    assert "old" not in mac_agent._STAGES


def test_contract_stage_list():
    assert mac_agent.LOGIN_STAGES == (
        "idle", "opening", "gates", "switching", "email_form",
        "typing", "submitted", "waiting_human", "verifying", "done",
    )


def test_status_endpoint_auth_and_payload():
    async def go():
        assert (await call("GET", "/v1/login/status/test1", headers={})).status_code == 401
        r = await call("GET", "/v1/login/status/test1")
        assert r.json() == {"stage": "idle", "since": 0, "detail": ""}
        mac_agent.set_stage("test1", "waiting_human", "captcha")
        body = (await call("GET", "/v1/login/status/test1")).json()
        assert body["stage"] == "waiting_human" and body["detail"] == "captcha" and body["since"] > 0
        assert (await call("GET", "/v1/login/status/bad%20id")).json()["detail"] == "bad_account"

    run(go())


def test_status_answers_while_the_profile_is_locked_by_a_running_login():
    async def go():
        lease = await mac_agent.agent.acquire_profile("test1", "vinted.fr")
        mac_agent.set_stage("test1", "typing", "password")
        r = await asyncio.wait_for(call("GET", "/v1/login/status/test1"), timeout=1.0)
        assert r.json()["stage"] == "typing"
        lease.release()

    run(go())


# ---------------------------------------------------------------- helpers


def test_fresh_access_token():
    assert mac_agent._fresh_access_token(FRESH) is True
    assert mac_agent._fresh_access_token(EXPIRED) is False
    assert mac_agent._fresh_access_token([]) is False
    assert mac_agent._fresh_access_token([{"name": "other", "value": "x"}]) is False
    assert mac_agent._fresh_access_token([{"name": "access_token_web", "value": "garbage"}]) is True


@pytest.mark.parametrize(
    "domain,expected",
    [("vinted.fr", "fr"), ("vinted.co.uk", "uk"), ("www.Vinted.AT", "at"), ("fr", "fr"), ("", "")],
)
def test_gate_code(domain, expected):
    assert mac_agent._gate_code(domain) == expected


class GateLocator:
    def __init__(self, page, name, visible):
        self.page, self.name, self.visible = page, name, visible

    @property
    def first(self):
        return self

    async def is_visible(self, timeout=0):
        return self.visible()

    async def click(self, timeout=0):
        self.page.events.append(("click", self.name))
        if self.name == "France":
            self.page.heading_open = False
        if self.name == "accept":
            self.page.cookie_open = False


class GatePage:
    def __init__(self, *, cookie=False, country=False):
        self.cookie_open, self.heading_open = cookie, country
        self.events: list[tuple] = []
        self.keyboard = FakeKeyboard()

    def locator(self, selector):
        return GateLocator(self, "accept", lambda: self.cookie_open and "Accept all" in selector)

    def get_by_text(self, arg, exact=False):
        if hasattr(arg, "search"):
            return GateLocator(self, "heading", lambda: self.heading_open)
        return GateLocator(self, arg, lambda: self.heading_open and arg == "France")

    async def wait_for_timeout(self, ms):
        self.events.append(("wait", ms))


def test_gates_use_the_country_for_a_full_domain_and_pause_before_each_click():
    async def go():
        page = GatePage(cookie=True, country=True)
        await MacVintedAgent()._dismiss_gates(page, "vinted.fr")
        clicks = [e for e in page.events if e[0] == "click"]
        assert ("click", "France") in clicks and ("click", "accept") in clicks
        assert page.keyboard.pressed == []  # used to press Escape for "vinted.fr"
        for i, event in enumerate(page.events):
            if event[0] == "click":
                before = page.events[i - 1]
                assert before[0] == "wait" and 500 <= before[1] <= 1500  # rule 4

    run(go())


def test_captcha_check_is_wired_to_the_real_helper_and_never_raises(monkeypatch):
    async def go():
        async def yes(page):
            return True

        async def boom(page):
            raise RuntimeError("x")

        monkeypatch.setattr(vinted_session_capture, "_page_looks_like_captcha", yes)
        assert await mac_agent._captcha_on_page(FakePage()) is True
        monkeypatch.setattr(vinted_session_capture, "_page_looks_like_captcha", boom)
        assert await mac_agent._captcha_on_page(FakePage()) is False

    run(go())


def test_careful_reveal_stops_on_captcha_instead_of_clicking(monkeypatch):
    """Regression: _page_looks_like_captcha used to be undefined here (NameError swallowed)."""

    async def go():
        stages = []

        async def yes(page):
            return True

        async def no_block(page):
            return False

        monkeypatch.setattr(vinted_session_capture, "_page_looks_like_captcha", yes)
        monkeypatch.setattr(mac_agent, "_careful_blocked", no_block)
        ok = await mac_agent._careful_reveal(
            FakePage(), full_domain="vinted.fr", on_stage=lambda s, d="": stages.append((s, d))
        )
        assert ok is False and stages == [("waiting_human", "captcha")]

    run(go())


def test_careful_reveal_reports_stages_when_the_form_is_already_open(monkeypatch):
    async def go():
        stages = []

        async def no(page, *a, **k):
            return False

        async def yes(page, *a, **k):
            return True

        async def noop(*a, **k):
            return None

        monkeypatch.setattr(mac_agent, "_captcha_on_page", no)
        monkeypatch.setattr(mac_agent, "_careful_blocked", no)
        monkeypatch.setattr(mac_agent, "_careful_country", no)
        monkeypatch.setattr(mac_agent, "_careful_email_form_visible", yes)
        monkeypatch.setattr(mac_agent.agent, "_dismiss_gates", noop)
        ok = await mac_agent._careful_reveal(
            FakePage(), full_domain="vinted.fr", on_stage=lambda s, d="": stages.append(s)
        )
        assert ok is True and stages == ["gates", "email_form"]

    run(go())


# ---------------------------------------------------------------- bad_credentials hook


def test_login_error_detection_needs_selectors_login_url_and_no_captcha(monkeypatch):
    async def go():
        visible = {"v": True}

        async def vis(page, sel):
            return visible["v"]

        async def no_captcha(page):
            return False

        monkeypatch.setattr(mac_agent, "_careful_visible", vis)
        monkeypatch.setattr(mac_agent, "_captcha_on_page", no_captcha)
        login = FakePage("https://www.vinted.fr/member/login")

        assert await mac_agent._login_error_visible(login) is False  # no selectors known yet (TODO)
        monkeypatch.setattr(mac_agent, "_LOGIN_ERROR_SEL", ["[role='alert']"])
        assert await mac_agent._login_error_visible(login) is True
        assert await mac_agent._login_error_visible(FakePage("https://www.vinted.fr/")) is False
        visible["v"] = False
        assert await mac_agent._login_error_visible(login) is False
        visible["v"] = True

        async def captcha(page):
            return True

        monkeypatch.setattr(mac_agent, "_captcha_on_page", captcha)
        assert await mac_agent._login_error_visible(login) is False

        monkeypatch.setattr(mac_agent, "_captcha_on_page", no_captcha)
        monkeypatch.setattr(mac_agent, "_LOGIN_ERROR_SEL", [])
        monkeypatch.setenv("MAC_AGENT_LOGIN_ERROR_SEL", "[data-testid='x']")
        assert await mac_agent._login_error_visible(login) is True

    run(go())


# ---------------------------------------------------------------- /v1/session/check


def _install_session(monkeypatch, *, cookies, logged_out=False, page=None, on_open=None):
    page = page or FakePage()
    ctx = FakeCtx(page, cookies)
    opened = []

    async def fake_profile_context(key, account_id, domain):
        opened.append(key)
        if on_open:
            on_open()
        return ctx

    async def noop(*a, **k):
        return None

    async def not_blocked(p):
        return False

    async def no_captcha(p):
        return False

    async def looks_out(p):
        return logged_out

    monkeypatch.setattr(mac_agent.agent, "_profile_context", fake_profile_context)
    monkeypatch.setattr(mac_agent.agent, "_dismiss_gates", noop)
    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", looks_out)
    monkeypatch.setattr(mac_agent, "_careful_blocked", not_blocked)
    monkeypatch.setattr(mac_agent, "_captcha_on_page", no_captcha)
    async def marker(_page):
        return not logged_out
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker)
    return page, ctx, opened


BODY = {"account_id": "test1", "domain": "vinted.fr"}


def test_check_ok_for_a_logged_in_profile_without_any_click(monkeypatch):
    page, ctx, opened = _install_session(monkeypatch, cookies=FRESH)
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["ok"] and r["code"] == "ok" and r["logged_in"] and r["token_fresh"]
    assert ctx.closed and opened == [profile_key("test1", "vinted.fr")]
    assert page.reloads == 0 and page.url == "https://www.vinted.fr/"


def test_check_login_required_on_an_empty_profile_tries_one_reload(monkeypatch):
    page, ctx, _ = _install_session(monkeypatch, cookies=[])
    async def marker(p):
        return False
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker)
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["ok"] is False and r["code"] == "login_required"
    assert r["logged_in"] is False and r["token_fresh"] is False
    # A stale profile is deliberately left open for a human to repair in the
    # same persistent Chrome profile; a later check will close/reconcile it.
    assert page.reloads == 1 and not ctx.closed
    assert mac_agent.agent._slots[profile_key("test1", "vinted.fr")].kind == "held"


def test_check_fresh_token_but_login_button_visible_is_login_required(monkeypatch):
    _, ctx, _ = _install_session(monkeypatch, cookies=FRESH, logged_out=True)
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["code"] == "login_required" and r["token_fresh"] is True and r["logged_in"] is False


def test_check_recovers_after_the_reload_refreshes_the_token(monkeypatch):
    page, ctx, _ = _install_session(monkeypatch, cookies=[])
    async def marker(p):
        return p.reloads >= 1
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker)
    ctx.cookie_fn = lambda: FRESH if page.reloads >= 1 else []
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["ok"] and r["code"] == "ok" and page.reloads == 1


def test_check_blocked_sets_cooldown_and_next_call_does_not_open_chrome(monkeypatch):
    _, ctx, opened = _install_session(monkeypatch, cookies=FRESH)

    async def blocked(p):
        return True

    monkeypatch.setattr(mac_agent, "_careful_blocked", blocked)
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["code"] == "blocked" and ctx.closed
    assert mac_agent._block_cooldown_left() > 0
    opened.clear()
    r2 = run(call("POST", "/v1/session/check", BODY)).json()
    assert r2["code"] == "blocked" and opened == []


def test_check_reports_datadome_challenge(monkeypatch):
    _, ctx, _ = _install_session(monkeypatch, cookies=FRESH)
    monkeypatch.setenv("MAC_AGENT_CHALLENGE_WAIT_S", "0")
    async def guest(_page):
        return False
    monkeypatch.setattr(mac_agent, "_marker_logged_in", guest)

    async def captcha(p):
        return True

    monkeypatch.setattr(mac_agent, "_captcha_on_page", captcha)
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["code"] == "datadome_challenge" and r["logged_in"] is False and ctx.closed


def test_check_profile_busy_when_locked_parked_or_unlaunchable(monkeypatch):
    _, _, opened = _install_session(monkeypatch, cookies=FRESH)

    async def go():
        lease = await mac_agent.agent.acquire_profile("test1", "vinted.fr")
        r = (await call("POST", "/v1/session/check", BODY)).json()
        lease.release()
        return r

    assert run(go())["code"] == "profile_busy" and opened == []

    class Parked:
        def is_closed(self):
            return False

    key = profile_key("test1", "vinted.fr")
    mac_agent.agent._slots[key] = mac_agent._Slot(
        key, FakeCtx(FakePage()), "parked", mac_agent.ParkedCheckout("req-1", "fr", Parked())
    )
    assert run(call("POST", "/v1/session/check", BODY)).json()["code"] == "profile_busy"
    mac_agent.agent._slots.clear()

    async def cannot_launch(*a):
        raise mac_agent.ProfileLaunchError("TargetClosedError")

    monkeypatch.setattr(mac_agent.agent, "_profile_context", cannot_launch)
    assert run(call("POST", "/v1/session/check", BODY)).json()["code"] == "profile_busy"


def test_check_validation_and_browser_error(monkeypatch):
    page, ctx, _ = _install_session(monkeypatch, cookies=FRESH)
    assert run(call("POST", "/v1/session/check", {**BODY, "account_id": "a b"})).json()["code"] == "bad_account"
    assert run(call("POST", "/v1/session/check", {**BODY, "domain": "evil.com"})).json()["code"] == "bad_domain"
    assert run(call("POST", "/v1/session/check", BODY, headers={})).status_code == 401

    async def broken_goto(*a, **k):
        raise RuntimeError("net::ERR")

    page.goto = broken_goto
    r = run(call("POST", "/v1/session/check", BODY)).json()
    assert r["code"] == "browser_error" and ctx.closed


# ---------------------------------------------------------------- /v1/login flow


def _install_login(monkeypatch, *, cookies_start, form_error=False, reveal=True):
    page = FakePage()
    state = {"submitted": False}
    ctx = FakeCtx(page)
    ctx.cookie_fn = lambda: FRESH if (state["submitted"] and not form_error) else cookies_start
    history: list[tuple[str, str]] = []
    real_set_stage = mac_agent.set_stage

    def recording_set_stage(account_id, stage, detail=""):
        history.append((stage, detail))
        real_set_stage(account_id, stage, detail)

    async def fake_ctx(key, account_id, domain):
        return ctx

    async def noop(*a, **k):
        return None

    async def not_blocked(p):
        return False

    async def no_captcha(p):
        return False

    async def looks_out(p):
        return not state["submitted"] or form_error

    async def fake_reveal(p, *, full_domain, on_stage=None):
        mac_agent._emit(on_stage, "gates")
        mac_agent._emit(on_stage, "email_form")
        p.url = "https://www.vinted.fr/member/login"
        return reveal

    async def fake_fill(p, selectors, value, *, timeout=8000):
        return True

    async def fake_click(p, selectors):
        state["submitted"] = True
        return True

    monkeypatch.setattr(mac_agent, "set_stage", recording_set_stage)
    monkeypatch.setattr(mac_agent.agent, "_profile_context", fake_ctx)
    monkeypatch.setattr(mac_agent.agent, "_dismiss_gates", noop)
    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", looks_out)
    monkeypatch.setattr(mac_agent, "_careful_blocked", not_blocked)
    monkeypatch.setattr(mac_agent, "_captcha_on_page", no_captcha)
    monkeypatch.setattr(mac_agent, "_page_is_blocked", not_blocked)
    monkeypatch.setattr(mac_agent, "_careful_reveal", fake_reveal)
    monkeypatch.setattr(mac_agent, "_human_fill", fake_fill)
    monkeypatch.setattr(vinted_session_capture, "_click_first", fake_click)
    monkeypatch.setattr(mac_agent, "_LOGIN_ERROR_MIN_DELAY_S", 0.0)
    async def marker(_page):
        return state["submitted"] and not form_error
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker)
    return page, ctx, history


LOGIN = {"account_id": "test1", "domain": "vinted.fr", "email": EMAIL, "password": PASSWORD, "timeout_s": 30}


def test_login_success_walks_the_stages_and_never_prints_credentials(monkeypatch, capsys):
    _, ctx, history = _install_login(monkeypatch, cookies_start=[])
    r = run(call("POST", "/v1/login", LOGIN)).json()
    assert r["ok"] and r["code"] == "ok" and r["logged_in"] and not r["already_logged_in"]
    assert r["profile"] == "acct-test1-vinted.fr"
    names = [s for s, _ in history]
    order = ["opening", "gates", "verifying", "email_form", "typing", "submitted"]
    positions = [names.index(n) for n in order]
    assert positions == sorted(positions)
    assert names[-1] == "done" and names.count("typing") == 2
    assert ("verifying", "existing_session") in history
    assert ("typing", "email") in history and ("typing", "password") in history
    assert history[-2:] == [("verifying", "token"), ("done", "")]
    assert mac_agent.get_stage("test1")["stage"] == "done" and ctx.closed
    out = capsys.readouterr()
    assert PASSWORD not in out.out + out.err and EMAIL not in out.out + out.err
    assert PASSWORD not in json.dumps(r) and PASSWORD not in repr(history)


def test_login_already_logged_in_skips_typing(monkeypatch):
    _, _, history = _install_login(monkeypatch, cookies_start=FRESH)

    async def logged_in_ui(p):
        return False

    monkeypatch.setattr(mac_agent.agent, "_looks_logged_out", logged_in_ui)
    async def marker_on(_page):
        return True
    monkeypatch.setattr(mac_agent, "_marker_logged_in", marker_on)
    r = run(call("POST", "/v1/login", LOGIN)).json()
    assert r["ok"] and r["already_logged_in"]
    assert [s for s, _ in history] == ["opening", "gates", "verifying", "done"]
    final = mac_agent.get_stage("test1")
    assert final["stage"] == "done" and final["detail"] == "already_logged_in"


def test_login_bad_credentials_when_error_selector_matches(monkeypatch, capsys):
    _, ctx, _ = _install_login(monkeypatch, cookies_start=[], form_error=True)
    monkeypatch.setattr(mac_agent, "_LOGIN_ERROR_SEL", ["[role='alert']"])

    async def visible(page, sel):
        return True

    monkeypatch.setattr(mac_agent, "_careful_visible", visible)
    r = run(call("POST", "/v1/login", LOGIN)).json()
    assert r["ok"] is False and r["code"] == "bad_credentials" and r["logged_in"] is False
    final = mac_agent.get_stage("test1")
    assert final["stage"] == "idle" and final["detail"] == "bad_credentials"
    assert ctx.closed
    out = capsys.readouterr()
    assert PASSWORD not in out.out + out.err


def test_login_without_known_error_selector_never_guesses_bad_credentials(monkeypatch):
    _install_login(monkeypatch, cookies_start=[], form_error=True)
    payload = LoginRequest.model_construct(**{**LOGIN, "timeout_s": 1})
    resp = run(mac_agent._login_impl(payload, mac_agent._LoginRun()))
    assert resp.code == "login_timeout"


def test_busy_login_reply_does_not_overwrite_the_running_logins_stage(monkeypatch):
    _install_login(monkeypatch, cookies_start=[])

    async def go():
        lease = await mac_agent.agent.acquire_profile("test1", "vinted.fr")
        mac_agent.set_stage("test1", "typing", "password")
        r = (await call("POST", "/v1/login", LOGIN)).json()
        stage = mac_agent.get_stage("test1")
        lease.release()
        return r, stage

    r, stage = run(go())
    assert r["code"] == "profile_busy"
    assert stage["stage"] == "typing" and stage["detail"] == "password"


def test_login_waiting_human_when_the_form_does_not_open(monkeypatch):
    _, _, history = _install_login(monkeypatch, cookies_start=[], reveal=False)
    payload = LoginRequest.model_construct(**{**LOGIN, "timeout_s": 1})
    resp = run(mac_agent._login_impl(payload, mac_agent._LoginRun()))
    assert resp.code == "login_timeout"
    assert ("waiting_human", "form_not_opened") in history
