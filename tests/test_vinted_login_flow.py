import asyncio
import logging
import socket
import sys
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_login_flow as flow  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT = 111
DOM = "vinted.fr"
PW = "plain-pw-XYZ-123"
CREDS = {"email": "a@b.c", "password": PW}


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "accounts.db")
    sessions_db.init_db(path)
    va.init_db(path)
    return path


@pytest.fixture()
def agent(monkeypatch):
    a = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", a.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    yield a
    a.stop()


def run(db, **kw):
    kw.setdefault("poll_interval_s", 0.1)
    return asyncio.run(flow.run_login(CHAT, DOM, encryption_key=KEY, db_path=db, **kw))


def test_ok_logs_in_and_wipes_password(db, agent):
    agent.set_login("ok")
    out = run(db, credentials=CREDS)
    assert out.ok and out.status == va.LOGGED_IN and out.code == "ok"
    assert not va.has_credentials(CHAT, DOM, db_path=db)
    assert PW.encode() not in Path(db).read_bytes()
    sent = [b for m, p, b in agent.seen if p == "/v1/login"][0]
    assert sent["account_id"] == "c111" and sent["password"] == PW
    sess = sessions_db.list_sessions(CHAT, "vinted", db)
    assert [(s.domain, s.status) for s in sess] == [("fr", sessions_db.STATUS_ACTIVE)]


@pytest.mark.parametrize(
    "code,status",
    [
        ("login_timeout", va.NEEDS_HUMAN),
        ("datadome_challenge", va.NEEDS_HUMAN),
        ("blocked", va.BLOCKED),
        ("profile_busy", va.AWAITING_LOGIN),
        ("bad_credentials", va.ERROR),
        ("login_error", va.ERROR),
        ("login_required", va.AWAITING_LOGIN),
        ("brand_new_code", va.ERROR),
    ],
)
def test_every_code_gets_status_and_texts(db, agent, code, status):
    agent.set_login(code)
    out = run(db, credentials=CREDS)
    assert not out.ok and out.status == status
    assert out.title and out.message and out.next_step
    assert va.get_account("c111", DOM, db).status == status


def test_failed_login_keeps_password_for_retry_then_retry_works(db, agent):
    agent.set_login("login_timeout")
    run(db, credentials=CREDS)
    assert va.has_credentials(CHAT, DOM, db_path=db)
    agent.set_login("ok")
    out = run(db)  # без credentials: бере з pending_credentials
    assert out.ok
    assert [b["password"] for m, p, b in agent.seen if p == "/v1/login"] == [PW, PW]
    assert not va.has_credentials(CHAT, DOM, db_path=db)


def test_bad_credentials_deletes_pending(db, agent):
    agent.set_login("bad_credentials")
    run(db, credentials=CREDS)
    assert not va.has_credentials(CHAT, DOM, db_path=db)
    assert run(db).code == "credentials_missing"


def test_agent_down_is_fast_and_retryable(db, agent):
    agent.stop()
    t = time.time()
    out = run(db, credentials=CREDS)
    assert out.code == "agent_unreachable" and out.status == va.AWAITING_LOGIN
    assert time.time() - t < 5
    assert va.has_credentials(CHAT, DOM, db_path=db)


def test_blocked_cooldown_makes_no_agent_calls(db, agent):
    agent.set_login("blocked")
    first = run(db, credentials=CREDS)
    assert first.notify_operator is True
    calls = agent.count("/v1/login")
    second = run(db)
    assert second.code == "blocked_cooldown" and second.status == va.BLOCKED
    assert "хв" in second.message
    assert agent.count("/v1/login") == calls


def test_concurrent_logins_second_is_busy(db, agent):
    agent.set_login("ok", delay=1.0)

    async def both():
        a = asyncio.create_task(flow.run_login(CHAT, DOM, encryption_key=KEY, db_path=db,
                                               credentials=CREDS, poll_interval_s=0.1))
        await asyncio.sleep(0.3)
        b = await flow.run_login(CHAT, DOM, encryption_key=KEY, db_path=db,
                                 credentials=CREDS, poll_interval_s=0.1)
        return await a, b

    first, second = asyncio.run(both())
    assert first.ok and second.code == "login_busy"
    assert agent.count("/v1/login") == 1


def test_stages_are_reported(db, agent):
    agent.set_login("ok", delay=1.0)
    agent.routes[("GET", "/v1/login/status/c111")] = lambda body, n: (
        200, {"stage": ["opening", "typing", "verifying"][min(n - 1, 2)]}, 0)
    stages: list[str] = []
    out = run(db, credentials=CREDS, on_stage=stages.append)
    assert out.ok
    assert flow.STAGE_TEXTS["opening"] in stages and flow.STAGE_TEXTS["typing"] in stages


def test_async_stage_callback_and_failing_callback(db, agent):
    agent.set_login("ok", delay=0.5)
    seen = []

    async def cb(text):
        seen.append(text)
        raise RuntimeError("boom")

    assert run(db, credentials=CREDS, on_stage=cb).ok
    assert seen


def test_password_not_in_logs_or_outcome(db, agent, caplog):
    caplog.set_level(logging.DEBUG)
    agent.set("POST", "/v1/login", 422, {"detail": [{"input": {"password": PW}}]})
    out = run(db, credentials=CREDS)
    blob = caplog.text + repr(out) + repr(va.get_account("c111", DOM, db))
    assert PW not in blob
    assert out.status == va.ERROR


def test_credentials_missing_changes_nothing(db, agent):
    out = run(db)
    assert out.code == "credentials_missing" and agent.count("/v1/login") == 0
    assert va.get_account("c111", DOM, db).status == va.AWAITING_LOGIN


def test_missing_encryption_key(db, agent):
    out = asyncio.run(flow.run_login(CHAT, DOM, encryption_key="", db_path=db, credentials=CREDS))
    assert out.code == "agent_unconfigured" and agent.count("/v1/login") == 0


def test_test_account_variant_stores_nothing(db, agent):
    agent.set_login("ok")
    out = run(db, account_id="test1", credentials=CREDS, persist_credentials=False)
    assert out.ok
    assert not va.has_credentials(CHAT, DOM, db_path=db)
    assert sessions_db.list_sessions(CHAT, "vinted", db) == []
    sent = [b for m, p, b in agent.seen if p == "/v1/login"][0]
    assert sent["account_id"] == "test1"


def test_blocking_wrapper(db, agent):
    agent.set_login("ok")
    out = flow.run_login_blocking(CHAT, DOM, encryption_key=KEY, db_path=db,
                                  credentials=CREDS, poll_interval_s=0.1)
    assert out.ok
