"""A6: keepalive. Лише фейки: без Playwright, мережі й справжнього Vinted."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent, SessionCheckResponse

SECRET = "s3cret-for-tests"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(profiles))
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MIN_S", "0")
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_PAUSE_MAX_S", "0")
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_H", raising=False)
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_FIRST_S", raising=False)
    monkeypatch.setattr(mac_agent, "_keepalive_targets", lambda: mac_agent._list_profiles())
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    monkeypatch.setattr(mac_agent, "_KEEPALIVE", {"running": False, "started_at": 0, "finished_at": 0, "results": []})
    mac_agent._KEEPALIVE_TASKS.clear()


def run(coro):
    return asyncio.run(coro)


def make_profiles(*names):
    root = mac_agent._profiles_root()
    for name in names:
        (root / name).mkdir()


def fake_check(monkeypatch, codes=None, default="ok"):
    calls = []

    async def fake(payload):
        calls.append((payload.account_id, payload.domain))
        code = (codes or {}).get(payload.account_id, default)
        return SessionCheckResponse(ok=code == "ok", code=code, message="x", logged_in=code == "ok")

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)
    return calls


# ---------------------------------------------------------------- перелік профілів


def test_profiles_are_listed_sorted_and_junk_is_ignored(tmp_path):
    make_profiles("acct-b-vinted.fr", "acct-a_1-vinted.co.uk", "acct-with-dash-vinted.de",
                  "acct-bad name-vinted.fr", "acct-x-evil.com", "random", "acct--vinted.fr", "acct-x-vinted.")
    (mac_agent._profiles_root() / "acct-file-vinted.fr").write_text("not a dir")
    assert mac_agent._list_profiles() == [
        ("a_1", "vinted.co.uk"),
        ("b", "vinted.fr"),
        ("with-dash", "vinted.de"),
    ]


def test_account_id_that_contains_vinted_is_split_correctly():
    make_profiles("acct-x-vinted-vinted.fr")
    assert mac_agent._list_profiles() == [("x-vinted", "vinted.fr")]


def test_missing_profile_directory_means_no_profiles(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "does-not-exist"))
    assert mac_agent._list_profiles() == []


def test_listed_profiles_match_the_names_the_agent_creates():
    for account_id, domain in (("test1", "vinted.fr"), ("a-b_c", "vinted.co.uk")):
        make_profiles(mac_agent.profile_name(account_id, domain))
    assert mac_agent._list_profiles() == [("a-b_c", "vinted.co.uk"), ("test1", "vinted.fr")]


# ---------------------------------------------------------------- прогін


def test_every_profile_is_checked_in_order_with_pauses_only_between(monkeypatch):
    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr", "acct-c-vinted.de")
    calls = fake_check(monkeypatch)
    pauses = []

    async def fake_sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(mac_agent.asyncio, "sleep", fake_sleep)
    results = run(mac_agent._run_keepalive())
    assert calls == [("a", "vinted.fr"), ("b", "vinted.fr"), ("c", "vinted.de")]
    assert results == [
        {"profile": "acct-a-vinted.fr", "code": "ok"},
        {"profile": "acct-b-vinted.fr", "code": "ok"},
        {"profile": "acct-c-vinted.de", "code": "ok"},
    ]
    assert len(pauses) == 2  # none before the first profile


def test_pause_is_between_30_and_90_seconds_by_default(monkeypatch):
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_PAUSE_MIN_S")
    monkeypatch.delenv("MAC_AGENT_KEEPALIVE_PAUSE_MAX_S")
    values = {mac_agent._keepalive_pause_s() for _ in range(200)}
    assert min(values) >= 30 and max(values) <= 90 and len(values) > 1


@pytest.mark.parametrize("stop_code", ["blocked", "datadome_challenge"])
def test_a_block_or_challenge_stops_the_run(monkeypatch, stop_code):
    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr", "acct-c-vinted.fr")
    calls = fake_check(monkeypatch, {"b": stop_code})
    results = run(mac_agent._run_keepalive())
    assert [c[0] for c in calls] == ["a", "b"]
    assert [r["code"] for r in results] == ["ok", stop_code]


def test_other_failures_do_not_stop_the_run(monkeypatch):
    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr", "acct-c-vinted.fr")
    calls = fake_check(monkeypatch, {"a": "profile_busy", "b": "login_required"})
    results = run(mac_agent._run_keepalive())
    assert [c[0] for c in calls] == ["a", "b", "c"]
    assert [r["code"] for r in results] == ["profile_busy", "login_required", "ok"]


def test_global_cooldown_checks_nothing_and_opens_no_chrome(monkeypatch):
    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr")
    calls = fake_check(monkeypatch)
    mac_agent._mark_blocked("other")
    results = run(mac_agent._run_keepalive())
    assert calls == [] and results == [{"profile": "*", "code": "blocked"}]


def test_an_account_cooldown_skips_only_that_profile(monkeypatch, tmp_path):
    import json

    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr")
    calls = fake_check(monkeypatch)
    (tmp_path / "state.json").write_text(json.dumps({"global_until": 0, "accounts": {"a": time.time() + 600}}))
    results = run(mac_agent._run_keepalive())
    assert calls == [("b", "vinted.fr")]
    assert results == [{"profile": "acct-a-vinted.fr", "code": "blocked"}, {"profile": "acct-b-vinted.fr", "code": "ok"}]


def test_log_has_profile_names_and_codes_only(monkeypatch, capsys):
    make_profiles("acct-a-vinted.fr")

    async def fake(payload):
        return SessionCheckResponse(ok=True, code="ok", message="someone.private@example.org", logged_in=True)

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)
    run(mac_agent._run_keepalive())
    out = capsys.readouterr().out
    assert "[keepalive] acct-a-vinted.fr -> ok" in out and "someone.private" not in out


def test_the_real_session_check_is_still_what_the_route_serves(monkeypatch):
    """The route and keepalive share one implementation (no second copy that can drift)."""
    calls = []

    async def fake(payload):
        calls.append(payload.account_id)
        return SessionCheckResponse(ok=True, code="ok", message="x")

    monkeypatch.setattr(mac_agent, "_check_session_impl", fake)

    async def go():
        transport = httpx.ASGITransport(app=mac_agent.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
            return await client.post("/v1/session/check", json={"account_id": "test1", "domain": "vinted.fr"},
                                     headers={"X-Mac-Agent-Secret": SECRET})

    assert run(go()).json()["code"] == "ok" and calls == ["test1"]


# ---------------------------------------------------------------- маршрути


async def api(method, path, secret=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.request(method, path, headers={"X-Mac-Agent-Secret": secret})


async def wait_idle():
    for _ in range(200):
        if not mac_agent._KEEPALIVE["running"]:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("keepalive did not finish")


def test_routes_require_the_secret():
    async def go():
        return (await api("POST", "/v1/keepalive", secret="wrong")).status_code, (
            await api("GET", "/v1/keepalive/status", secret="wrong")
        ).status_code

    assert run(go()) == (401, 401)
    assert mac_agent._KEEPALIVE["running"] is False


def test_start_runs_in_the_background_and_status_shows_the_result(monkeypatch):
    make_profiles("acct-a-vinted.fr", "acct-b-vinted.fr")
    fake_check(monkeypatch)

    async def go():
        first = (await api("POST", "/v1/keepalive")).json()
        await wait_idle()
        status = (await api("GET", "/v1/keepalive/status")).json()
        return first, status

    first, status = run(go())
    assert first == {"started": True, "running": True, "profiles": 2}
    assert status["running"] is False and status["started_at"] > 0 and status["finished_at"] >= status["started_at"]
    assert [r["code"] for r in status["results"]] == ["ok", "ok"]


def test_a_second_start_while_running_does_not_start_another_run(monkeypatch):
    make_profiles("acct-a-vinted.fr")
    started = []

    async def go():
        release = asyncio.Event()

        async def slow(payload):
            started.append(payload.account_id)
            await release.wait()
            return SessionCheckResponse(ok=True, code="ok", message="x")

        monkeypatch.setattr(mac_agent, "_check_session_impl", slow)
        one = (await api("POST", "/v1/keepalive")).json()
        await asyncio.sleep(0.01)
        two = (await api("POST", "/v1/keepalive")).json()
        release.set()
        await wait_idle()
        return one, two

    one, two = run(go())
    assert one["started"] is True and two["started"] is False and two["running"] is True
    assert started == ["a"]


def test_an_unexpected_error_ends_the_run_cleanly_without_leaking_details(monkeypatch):
    make_profiles("acct-a-vinted.fr")

    async def boom(payload):
        raise RuntimeError("secret-detail")

    monkeypatch.setattr(mac_agent, "_check_session_impl", boom)

    async def go():
        await api("POST", "/v1/keepalive")
        await wait_idle()
        return (await api("GET", "/v1/keepalive/status")).json()

    status = run(go())
    assert status["running"] is False and status["results"] == [{"profile": "*", "code": "error"}]
    assert "secret-detail" not in str(status)
    assert run(api("POST", "/v1/keepalive")).json()["started"] is True  # and it can run again


# ---------------------------------------------------------------- планувальник і завершення


def test_scheduler_is_off_when_the_interval_is_zero(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_H", "0")
    started = []
    monkeypatch.setattr(mac_agent, "_start_keepalive", lambda: started.append(1) or True)
    run(asyncio.wait_for(mac_agent._keepalive_scheduler(), timeout=1))
    assert started == []


def test_scheduler_waits_then_starts_runs_repeatedly(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_H", "0.00001")  # 36 ms
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_FIRST_S", "0.05")
    starts = []
    monkeypatch.setattr(mac_agent, "_start_keepalive", lambda: starts.append(time.monotonic()) or True)

    async def go():
        task = asyncio.get_running_loop().create_task(mac_agent._keepalive_scheduler())
        t0 = time.monotonic()
        await asyncio.sleep(0.01)
        early = len(starts)
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return t0, early

    t0, early = run(go())
    assert early == 0  # nothing at startup: the first run waits FIRST_S
    assert len(starts) >= 2 and starts[0] - t0 >= 0.04


def test_default_schedule_is_every_six_hours_after_five_minutes(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(mac_agent.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(mac_agent, "_start_keepalive", lambda: True)
    with pytest.raises(asyncio.CancelledError):
        run(mac_agent._keepalive_scheduler())
    assert sleeps == [300.0, 24 * 3600, 24 * 3600]


def test_shutdown_cancels_the_scheduler_and_a_running_keepalive(monkeypatch):
    """The agent must exit on Ctrl+C: nothing the keepalive started may outlive the lifespan."""
    make_profiles("acct-a-vinted.fr")
    monkeypatch.setenv("MAC_AGENT_KEEPALIVE_H", "1")
    cancelled = []

    async def never_returns(payload):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append("check")
            raise

    monkeypatch.setattr(mac_agent, "_check_session_impl", never_returns)

    async def go():
        async with mac_agent._lifespan(mac_agent.app):
            await api("POST", "/v1/keepalive")
            await asyncio.sleep(0.02)
            assert mac_agent._KEEPALIVE["running"] is True
        return set(mac_agent._KEEPALIVE_TASKS), mac_agent._KEEPALIVE["running"]

    leftover, running = run(asyncio.wait_for(go(), timeout=3))
    assert cancelled == ["check"] and leftover == set() and running is False
