"""A8: POST /v1/profile/delete. Видаляє лише неактивний профіль; зайнятий, відкритий чи припаркований не чіпає."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent, ParkedCheckout, _Slot, profile_key

SECRET = "s3cret-for-tests"


class FakeCtx:
    async def close(self):
        pass


class FakePage:
    def __init__(self, closed=False):
        self.closed = closed

    def is_closed(self):
        return self.closed


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "0.2")
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())
    return tmp_path


def run(coro):
    return asyncio.run(coro)


def make_profile(account="test1", domain="vinted.fr", with_file=True):
    target = mac_agent._profile_for(account, domain)
    target.mkdir(parents=True, exist_ok=True)
    if with_file:
        (target / "Cookies").write_text("cookie-data")
        (target / "Default").mkdir()
    return target


async def delete_async(account="test1", domain="vinted.fr", secret=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.post(
            "/v1/profile/delete", json={"account_id": account, "domain": domain},
            headers={"X-Mac-Agent-Secret": secret},
        )


def delete(account="test1", domain="vinted.fr", secret=SECRET):
    return run(delete_async(account, domain, secret))


# ---------------------------------------------------------------- успіх


def test_an_idle_profile_is_deleted_completely():
    target = make_profile()
    r = delete().json()
    assert r == {"ok": True, "code": "ok", "message": "Профіль видалено.", "deleted": True}
    assert not target.exists()


def test_a_missing_profile_is_ok_and_nothing_is_deleted():
    r = delete("nobody").json()
    assert r["ok"] is True and r["deleted"] is False and r["code"] == "ok"


def test_only_the_named_profile_is_removed():
    keep = make_profile("test2")
    make_profile("test1")
    delete("test1")
    assert keep.exists() and (keep / "Cookies").exists()


def test_same_account_on_another_domain_is_a_different_profile():
    other = make_profile("test1", "vinted.de")
    delete("test1", "vinted.fr")
    assert other.exists()


def test_a_symlink_is_unlinked_and_its_target_is_left_alone(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "keep.txt").write_text("x")
    link = mac_agent._profile_for("test1", "vinted.fr")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(real, target_is_directory=True)
    r = delete().json()
    assert r["deleted"] is True and not link.is_symlink() and (real / "keep.txt").exists()


# ---------------------------------------------------------------- профіль, який не можна чіпати


def test_a_locked_profile_is_busy_and_kept(monkeypatch):
    target = make_profile()

    async def go():
        lease = await mac_agent.agent.acquire_profile("test1", "vinted.fr")
        try:
            return (await delete_async()).json()
        finally:
            lease.release()

    r = run(go())
    assert r["code"] == "profile_busy" and r["deleted"] is False and target.exists()


def test_an_open_chrome_window_is_busy_and_kept():
    target = make_profile()
    key = profile_key("test1", "vinted.fr")
    mac_agent.agent._slots[key] = _Slot(key, FakeCtx(), "held", None)
    r = delete().json()
    assert r["code"] == "profile_busy" and target.exists()


def test_a_parked_checkout_is_busy_and_kept():
    target = make_profile()
    key = profile_key("test1", "vinted.fr")
    mac_agent.agent._slots[key] = _Slot(
        key, FakeCtx(), "parked", ParkedCheckout("req-1", "fr", FakePage(), FakeCtx(), "test1")
    )
    r = delete().json()
    assert r["code"] == "profile_busy" and target.exists()


def test_a_stale_slot_with_a_closed_window_does_not_block_forever():
    target = make_profile()
    key = profile_key("test1", "vinted.fr")
    mac_agent.agent._slots[key] = _Slot(
        key, FakeCtx(), "parked", ParkedCheckout("req-1", "fr", FakePage(closed=True), FakeCtx(), "test1")
    )
    r = delete().json()
    assert r["ok"] is True and r["deleted"] is True and not target.exists()


def test_a_closed_slot_marked_closed_does_not_block():
    target = make_profile()
    key = profile_key("test1", "vinted.fr")
    slot = _Slot(key, FakeCtx(), "held", None, closed=True)
    mac_agent.agent._slots[key] = slot
    assert delete().json()["deleted"] is True and not target.exists()


def test_other_accounts_are_not_blocked_by_one_open_window():
    target = make_profile("test2")
    key = profile_key("test1", "vinted.fr")
    mac_agent.agent._slots[key] = _Slot(key, FakeCtx(), "held", None)
    assert delete("test2").json()["deleted"] is True and not target.exists()


# ---------------------------------------------------------------- перевірки вхідних даних


def test_bad_domain_and_account_delete_nothing():
    target = make_profile()
    assert delete(domain="evil.com").json()["code"] == "bad_domain"
    assert delete(account="a b").json()["code"] == "bad_account"
    assert delete(account="../test1").json()["code"] == "bad_account"
    assert target.exists()


def test_the_secret_is_required():
    target = make_profile()
    assert delete(secret="wrong").status_code == 401
    assert delete(secret="").status_code == 401
    assert target.exists()


def test_a_failed_removal_reports_delete_error_without_details(monkeypatch):
    make_profile()

    def boom(path):
        raise PermissionError("/private/secret/path")

    monkeypatch.setattr(mac_agent.shutil, "rmtree", boom)
    r = delete().json()
    assert r["code"] == "delete_error" and r["deleted"] is False and "secret" not in r["message"]


def test_the_lock_is_released_after_a_delete():
    make_profile()
    delete()
    assert delete().json()["code"] == "ok"  # a second call does not hang on a stuck lock


def test_deletion_is_logged_by_profile_name_only(capsys):
    make_profile()
    delete()
    out = capsys.readouterr().out
    assert "[profile] deleted acct-test1-vinted.fr" in out and "Cookies" not in out
