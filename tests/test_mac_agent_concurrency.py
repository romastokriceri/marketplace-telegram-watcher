"""A2: per-account lock, active-Chrome semaphore, parked checkout lifecycle.

Everything runs against fake Playwright objects: no browser, no network.
"""

from __future__ import annotations

import asyncio

import pytest

from checkout.mac_agent import (
    MacVintedAgent,
    ParkedCheckout,
    PrepareRequest,
    ProfileLaunchError,
    profile_key,
)

URL = "https://www.vinted.fr/items/123-test-item"


class FakePage:
    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(self) -> None:
        self.closed = False
        self.pages: list[FakePage] = []

    async def new_page(self) -> FakePage:
        page = FakePage()
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.closed = True
        for page in self.pages:
            page.closed = True


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path))
    monkeypatch.setenv("MAC_VINTED_TIMINGS_PATH", str(tmp_path / "t.jsonl"))
    monkeypatch.setenv("MAC_VINTED_SHOTS_DIR", str(tmp_path / "shots"))
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "0.1")
    monkeypatch.delenv("MAC_AGENT_MAX_ACTIVE", raising=False)
    monkeypatch.delenv("MAC_AGENT_MAX_PARKED", raising=False)
    monkeypatch.delenv("MAC_AGENT_PARK_TTL_S", raising=False)


def run(coro):
    return asyncio.run(coro)


def _agent_with_fake_launch(launched: list):
    agent = MacVintedAgent()

    async def fake_launch(account_id, domain):
        ctx = FakeContext()
        launched.append((account_id, domain, ctx))
        return ctx

    agent._launch_profile = fake_launch  # type: ignore[method-assign]
    return agent


def _parked(agent: MacVintedAgent, account: str, checkout_id: str, ctx=None) -> tuple[str, FakeContext, FakePage]:
    key = profile_key(account, "vinted.fr")
    ctx = ctx or FakeContext()
    page = FakePage()
    ctx.pages.append(page)
    agent._park(key, ParkedCheckout(checkout_id, "fr", page, context=ctx, account_id=account))
    return key, ctx, page


# ---- lock + semaphore -----------------------------------------------------------------


def test_same_account_second_acquire_gets_none_after_wait():
    async def go():
        agent = MacVintedAgent()
        first = await agent.acquire_profile("test1", "vinted.fr")
        assert first is not None
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        second = await agent.acquire_profile("test1", "vinted.fr")
        assert second is None
        assert 0.08 <= loop.time() - t0 < 1.0
        first.release()
        third = await agent.acquire_profile("test1", "vinted.fr")
        assert third is not None
        third.release()

    run(go())


def test_different_accounts_share_one_active_permit_by_default():
    async def go():
        agent = MacVintedAgent()
        a = await agent.acquire_profile("test1", "vinted.fr")
        assert a is not None
        assert await agent.acquire_profile("test2", "vinted.fr") is None
        a.release()
        b = await agent.acquire_profile("test2", "vinted.fr")
        assert b is not None
        b.release()

    run(go())


def test_max_active_can_be_raised(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_MAX_ACTIVE", "2")

    async def go():
        agent = MacVintedAgent()
        a = await agent.acquire_profile("test1", "vinted.fr")
        b = await agent.acquire_profile("test2", "vinted.fr")
        assert a is not None and b is not None
        assert await agent.acquire_profile("test3", "vinted.fr") is None
        a.release()
        b.release()

    run(go())


def test_failed_semaphore_wait_releases_the_account_lock():
    async def go():
        agent = MacVintedAgent()
        a = await agent.acquire_profile("test1", "vinted.fr")
        assert await agent.acquire_profile("test2", "vinted.fr") is None  # waited on the semaphore
        a.release()
        # test2's lock must not have leaked
        b = await agent.acquire_profile("test2", "vinted.fr")
        assert b is not None
        b.release()

    run(go())


def test_release_is_idempotent():
    async def go():
        agent = MacVintedAgent()
        lease = await agent.acquire_profile("test1", "vinted.fr")
        lease.release()
        lease.release()
        again = await agent.acquire_profile("test1", "vinted.fr")
        assert again is not None
        # a double release must not have inflated the semaphore
        assert await agent.acquire_profile("test2", "vinted.fr") is None
        again.release()

    run(go())


def test_two_concurrent_prepares_for_one_account_second_gets_profile_busy():
    """Acceptance A2: the second prepare gets profile_busy, not a browser crash."""

    async def go():
        agent = MacVintedAgent()
        gate = asyncio.Event()
        launches = []

        async def slow_launch(account_id, domain):
            launches.append(account_id)
            await gate.wait()
            raise ProfileLaunchError("Fake")

        agent._launch_profile = slow_launch  # type: ignore[method-assign]
        req = lambda rid: PrepareRequest(request_id=rid, item_url=URL, account_id="test1", domain="vinted.fr")  # noqa: E731

        first = asyncio.create_task(agent.prepare(req("req-00000001")))
        await asyncio.sleep(0.02)  # let it take the lease and block inside launch
        second = await agent.prepare(req("req-00000002"))
        assert second.ok is False and second.code == "profile_busy"
        assert launches == ["test1"]  # the second request never touched Chrome

        gate.set()
        done = await first
        assert done.code == "browser_error"
        # lease is free again afterwards
        lease = await agent.acquire_profile("test1", "vinted.fr")
        assert lease is not None
        lease.release()

    run(go())


# ---- parked checkout lifecycle -----------------------------------------------------------


def test_new_prepare_context_replaces_old_parked_checkout():
    async def go():
        launched: list = []
        agent = _agent_with_fake_launch(launched)
        key, old_ctx, old_page = _parked(agent, "test1", "req-old-0001")
        assert agent.has_parked(key)

        ctx = await agent._profile_context(key, "test1", "vinted.fr")
        assert old_ctx.closed and old_page.closed
        assert ctx is not old_ctx and len(launched) == 1
        assert not agent.has_parked(key)
        assert key not in agent._ttl_tasks

    run(go())


def test_held_challenge_window_is_reused_not_relaunched():
    async def go():
        launched: list = []
        agent = _agent_with_fake_launch(launched)
        key = profile_key("test1", "vinted.fr")
        ctx = FakeContext()
        agent._hold(key, ctx)
        got = await agent._profile_context(key, "test1", "vinted.fr")
        assert got is ctx and launched == [] and not ctx.closed

    run(go())


def test_cancel_closes_parked_and_rejects_unknown_ids():
    async def go():
        agent = MacVintedAgent()
        key, ctx, page = _parked(agent, "test1", "req-abc-0001")
        assert await agent.cancel("req-other-0002") is False
        assert await agent.cancel("req-abc-000é") is False  # non-ASCII must not raise
        assert not ctx.closed
        assert await agent.cancel("req-abc-0001") is True
        assert ctx.closed and page.closed
        assert not agent.has_parked(key) and key not in agent._ttl_tasks
        assert await agent.cancel("req-abc-0001") is False

    run(go())


def test_parked_checkout_closes_itself_after_ttl(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_PARK_TTL_S", "0.1")

    async def go():
        agent = MacVintedAgent()
        key, ctx, page = _parked(agent, "test1", "req-ttl-00001")
        assert agent.has_parked(key)
        await asyncio.sleep(0.4)
        assert ctx.closed and page.closed
        assert not agent.has_parked(key)
        assert key not in agent._slots

    run(go())


def test_ttl_is_rearmed_when_parked_again(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_PARK_TTL_S", "0.3")

    async def go():
        agent = MacVintedAgent()
        key, ctx1, _ = _parked(agent, "test1", "req-ttl-00001")
        await asyncio.sleep(0.2)
        await agent._drop_slot(key)  # replaced by a new prepare...
        key, ctx2, _ = _parked(agent, "test1", "req-ttl-00002")  # ...which parks again
        await asyncio.sleep(0.2)  # the old timer (0.3 s) would have fired by now
        assert not ctx2.closed and agent.has_parked(key)
        await asyncio.sleep(0.4)
        assert ctx2.closed

    run(go())


def test_ttl_waits_for_an_active_request_on_the_same_profile(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_PARK_TTL_S", "0.1")
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "5")

    async def go():
        agent = MacVintedAgent()
        key, ctx, _ = _parked(agent, "test1", "req-ttl-00001")
        lease = await agent.acquire_profile("test1", "vinted.fr")
        await asyncio.sleep(0.3)  # TTL fired but the profile is in use
        assert not ctx.closed
        lease.release()
        await asyncio.sleep(0.2)
        assert ctx.closed

    run(go())


def test_parked_slot_cap(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_MAX_PARKED", "2")

    async def go():
        agent = MacVintedAgent()
        _parked(agent, "a1", "req-cap-00001")
        _parked(agent, "a2", "req-cap-00002")
        assert agent._slot_available(profile_key("a1", "vinted.fr"))  # replaces its own
        assert not agent._slot_available(profile_key("a3", "vinted.fr"))
        await agent._drop_slot(profile_key("a2", "vinted.fr"))
        assert agent._slot_available(profile_key("a3", "vinted.fr"))
        for key in list(agent._slots):
            await agent._drop_slot(key)

    run(go())


def test_human_closing_the_window_frees_the_slot_count():
    async def go():
        agent = MacVintedAgent()
        key, ctx, page = _parked(agent, "test1", "req-gone-0001")
        page.closed = True
        assert not agent.has_parked(key)
        await agent._drop_slot(key)

    run(go())
