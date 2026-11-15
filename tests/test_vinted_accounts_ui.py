import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("telegram")

import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_accounts_ui as ui  # noqa: E402
import vinted_login_flow as flow  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT = 111
OWNER = 999
FR = "vinted.fr"
PW = "plain-pw-XYZ-123"


@pytest.fixture()
def db(tmp_path):
    p = str(tmp_path / "accounts.db")
    sessions_db.init_db(p)
    va.init_db(p)
    return p


@pytest.fixture()
def cfg(db):
    return SimpleNamespace(accounts_db_path=db, accounts_encryption_key=KEY, owner_chat_id=OWNER)


@pytest.fixture()
def agent(monkeypatch):
    a = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", a.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    yield a
    a.stop()


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)


def texts(bot):
    return [m["text"] for m in bot.sent]


def buttons(rows):
    return [(b.text, b.callback_data) for row in rows for b in row]


# ---- рядки меню ----

@pytest.mark.parametrize("status,has_retry", [
    (va.AWAITING_LOGIN, True), (va.NEEDS_HUMAN, True), (va.ERROR, True),
    (va.BLOCKED, False), (va.LOGGING_IN, False), (va.LOGGED_IN, None),
])
def test_account_rows_by_status(db, status, has_retry):
    va.ensure_account(CHAT, FR, db_path=db)
    va.set_status("c111", FR, status, db_path=db)
    b = buttons(ui.account_rows(CHAT, db))
    if has_retry is None:
        assert b == []
        return
    assert any("fr" in t for t, _ in b)
    assert (("account:vinted:retry:fr" in [d for _, d in b]) is has_retry)


def test_rows_exclude_test_account_and_other_chats(db):
    va.ensure_account(CHAT, FR, account_id="test1", db_path=db)
    va.ensure_account(222, FR, db_path=db)
    assert ui.account_rows(CHAT, db) == []


def test_blocked_row_shows_minutes(db):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "blocked", now=1000.0, db_path=db)
    b = buttons(ui.account_rows(CHAT, db, now=1000.0 + 3600))
    assert any("хв" in t for t, _ in b)


def test_callback_data_within_telegram_limit(db):
    for host in ("vinted.co.uk", "vinted.com", "vinted.pl"):
        va.ensure_account(CHAT, host, db_path=db)
    for _, data in buttons(ui.account_rows(CHAT, db)):
        assert len(data.encode()) <= 64


# ---- рішення про повтор ----

def test_decide_retry_kinds(db):
    assert ui.decide_retry(CHAT, "xx", db).kind == "unknown"
    assert ui.decide_retry(CHAT, "fr", db).kind == "missing"
    va.ensure_account(CHAT, FR, db_path=db)
    assert ui.decide_retry(CHAT, "fr", db).kind == "need_connect"
    va.put_credentials(CHAT, FR, "a@b.c", PW, KEY, db_path=db)
    d = ui.decide_retry(CHAT, "fr", db)
    assert d.kind == "start" and d.host == FR
    va.try_begin_login("c111", FR, db_path=db)
    assert ui.decide_retry(CHAT, "fr", db).kind == "busy"
    va.apply_agent_code("c111", FR, "blocked", db_path=db)
    assert ui.decide_retry(CHAT, "fr", db).kind == "blocked"


# ---- повтор входу ----

def run(coro):
    return asyncio.run(coro)


def test_retry_after_agent_down_then_up(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.put_credentials(CHAT, FR, "a@b.c", PW, KEY, db_path=db)
    agent.stop()
    bot = FakeBot()
    t = time.time()
    run(ui.retry_and_report(bot, CHAT, FR, config=cfg, reply_markup_factory=lambda c: "KB"))
    assert time.time() - t < 5
    assert va.get_account("c111", FR, db).status == va.AWAITING_LOGIN
    assert "Mac недоступний" in texts(bot)[0] and bot.sent[0]["reply_markup"] == "KB"

    agent2 = FakeAgent().start(agent.port)
    try:
        agent2.set_login("ok")
        bot2 = FakeBot()
        run(ui.retry_and_report(bot2, CHAT, FR, config=cfg))
    finally:
        agent2.stop()
    assert va.get_account("c111", FR, db).status == va.LOGGED_IN
    assert texts(bot2)[0].startswith("✅")
    assert not va.has_credentials(CHAT, FR, db_path=db)


def test_retry_blocked_notifies_owner(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.put_credentials(CHAT, FR, "a@b.c", PW, KEY, db_path=db)
    agent.set_login("blocked")
    bot = FakeBot()
    run(ui.retry_and_report(bot, CHAT, FR, config=cfg))
    assert [m["chat_id"] for m in bot.sent] == [CHAT, OWNER]
    assert "a@b.c" not in "".join(texts(bot))


def test_retry_messages_never_contain_password(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.put_credentials(CHAT, FR, "a@b.c", PW, KEY, db_path=db)
    agent.set("POST", "/v1/login", 422, {"detail": [{"input": {"password": PW}}]})
    bot = FakeBot()
    run(ui.retry_and_report(bot, CHAT, FR, config=cfg))
    assert PW not in "".join(texts(bot))


# ---- перевірка ----

def test_check_mac_and_legacy(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    # окрема стара сесія з blob в іншому регіоні (імпорт файлом)
    sessions_db.record_consent(CHAT, "vinted", db)
    sessions_db.save_blob(CHAT, "vinted", "de", {"cookies": []}, KEY, consented_at=1.0, db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": True})
    calls = []

    async def legacy(cid, domain):
        calls.append(domain)
        return True, "legacy ok"

    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg, legacy_check=legacy))
    text = texts(bot)[0]
    assert "✅ fr: сесія активна" in text and "✅ de: legacy ok" in text
    assert calls == ["de"]  # fr перевіряв Mac, не legacy
    assert agent.count("/v1/session/check") == 1


def test_check_login_required_updates_status(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": False, "code": "login_required"})
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg))
    assert va.get_account("c111", FR, db).status == va.AWAITING_LOGIN
    assert "❌ fr" in texts(bot)[0]


@pytest.mark.parametrize("code", ["profile_busy"])
def test_check_inconclusive_keeps_status(db, cfg, agent, code):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": False, "code": code})
    run(ui.check_and_report(FakeBot(), CHAT, config=cfg))
    assert va.get_account("c111", FR, db).status == va.LOGGED_IN


def test_check_agent_down_keeps_status(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    agent.stop()
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg))
    assert va.get_account("c111", FR, db).status == va.LOGGED_IN
    assert "Mac недоступний" in texts(bot)[0]


def test_check_logged_in_false_means_login_required(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": False})
    run(ui.check_and_report(FakeBot(), CHAT, config=cfg))
    assert va.get_account("c111", FR, db).status == va.AWAITING_LOGIN


def test_check_blocked_cooldown_skips_agent(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "blocked", db_path=db)
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg))
    assert agent.count("/v1/session/check") == 0 and "пауза" in texts(bot)[0]


def test_check_nothing_to_check(db, cfg):
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg))
    assert "Немає Vinted-акаунтів" in texts(bot)[0]


# ---- spawn і forget ----

def test_spawn_keeps_reference_and_cleans_up():
    async def main():
        data = {}
        done = asyncio.Event()

        async def job():
            await asyncio.sleep(0.05)
            done.set()

        task = ui.spawn(data, job())
        assert task in data["vinted_tasks"]
        await done.wait()
        await asyncio.sleep(0.01)
        assert not data["vinted_tasks"]

    asyncio.run(main())


def test_forget_accounts_all_and_single(db):
    sessions_db.record_consent(CHAT, "vinted", db)
    for host in (FR, "vinted.de"):
        va.ensure_account(CHAT, host, db_path=db)
        va.put_credentials(CHAT, host, "a@b.c", PW, KEY, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    va.ensure_account(CHAT, FR, account_id="test1", db_path=db)

    assert ui.forget_accounts(CHAT, db, short="fr") == 1
    assert va.get_account("c111", FR, db) is None
    assert not va.has_credentials(CHAT, FR, db_path=db)
    assert [s.domain for s in sessions_db.list_sessions(CHAT, "vinted", db)] == []
    assert va.get_account("c111", "vinted.de", db) is not None

    assert ui.forget_accounts(CHAT, db) == 1
    assert [a.account_id for a in va.list_accounts(CHAT, db)] == ["test1"]  # test1 не чіпаємо
    assert not va.has_credentials(CHAT, "vinted.de", db_path=db)


def test_legacy_session_not_checked_in_mac_mode_but_explained(db, cfg, agent):
    """Без legacy_check (режим Mac) стару blob-сесію не перевіряємо, а пояснюємо."""
    sessions_db.record_consent(CHAT, "vinted", db)
    sessions_db.save_blob(CHAT, "vinted", "de", {"cookies": []}, KEY, consented_at=1.0, db_path=db)
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg, legacy_check=None))
    text = texts(bot)[0]
    assert "de: стара сесія з файлу не використовується в режимі Mac" in text
    assert "Connect" in text and "❌" not in text
    assert agent.count("/v1/session/check") == 0  # і Mac не чіпаємо: Mac-акаунтів немає


def test_mac_accounts_are_still_checked_when_legacy_is_disabled(db, cfg, agent):
    va.ensure_account(CHAT, FR, db_path=db)
    va.apply_agent_code("c111", FR, "ok", db_path=db)
    sessions_db.record_consent(CHAT, "vinted", db)
    sessions_db.save_blob(CHAT, "vinted", "de", {"cookies": []}, KEY, consented_at=1.0, db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": True})
    bot = FakeBot()
    run(ui.check_and_report(bot, CHAT, config=cfg, legacy_check=None))
    text = texts(bot)[0]
    assert "✅ fr: сесія активна" in text and "de: стара сесія" in text
    assert agent.count("/v1/session/check") == 1
