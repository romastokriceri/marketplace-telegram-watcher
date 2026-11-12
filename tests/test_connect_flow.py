"""Маршрути Connect через Mac (B3): форма, стадії, статуси, сповіщення. Фейковий агент."""
import logging
import sys
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("fastapi")
pytest.importorskip("multipart")

import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT = 111
OWNER = 999
TOKEN = "111-abcdefghijklmnopqrstuvwxyz"
PW = "plain-pw-XYZ-123"
FORM = {"token": TOKEN, "domain": "fr", "email": "a@b.c", "password": PW, "mode": "login"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "accounts.db")
    monkeypatch.setenv("ACCOUNTS_DB_PATH", db)
    monkeypatch.setenv("ACCOUNTS_ENCRYPTION_KEY", KEY)
    monkeypatch.setenv("OAUTH_STATE_SECRET", "s")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("OWNER_CHAT_ID", str(OWNER))
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    agent = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
    sys.modules.pop("oauth_server", None)
    import oauth_server

    sent: list[tuple[int, str]] = []

    async def fake_notify(chat_id, text):
        sent.append((chat_id, text))

    monkeypatch.setattr(oauth_server, "_notify", fake_notify)
    monkeypatch.setattr(
        oauth_server, "verify_token",
        lambda token, secret: int(token.split("-")[0]) if token.startswith("111-") else None,
    )
    monkeypatch.setattr(oauth_server.vinted_login_flow, "STAGE_POLL_INTERVAL_S", 0.1)
    yield oauth_server, agent, sent, db
    agent.stop()
    sys.modules.pop("oauth_server", None)


def _client(mod):
    from fastapi.testclient import TestClient

    return TestClient(mod.app)


def _wait_done(client, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get("/vinted/connect/status", params={"token": TOKEN}).json()["job"]
        if job.get("status") in ("ok", "error"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_connect_page_has_no_proxy_gate_and_honest_hint(env):
    mod, agent, sent, db = env
    with _client(mod) as c:
        r = c.get("/vinted/connect", params={"token": TOKEN})
    assert r.status_code == 200
    assert "Немає проксі" not in r.text and "residential" not in r.text
    assert "до 24 год" in r.text and "на диск не зберігається" not in r.text


def test_login_ok_end_to_end(env):
    mod, agent, sent, db = env
    agent.set_login("ok", delay=0.6)
    agent.set("GET", "/v1/login/status/c111", 200, {"stage": "typing"})
    with _client(mod) as c:
        r = c.post("/vinted/connect/login", data=FORM)
        assert r.status_code == 200 and "Підключення" in r.text
        assert "збережено зашифровано" not in r.text
        job = _wait_done(c)
    assert job["status"] == "ok" and job["code"] == "ok" and job["title"] == "✅ Готово"
    acc = va.get_account("c111", "vinted.fr", db)
    assert acc.status == va.LOGGED_IN
    assert not va.has_credentials(CHAT, "vinted.fr", db_path=db)
    assert PW.encode() not in Path(db).read_bytes()
    assert [s.status for s in sessions_db.list_sessions(CHAT, "vinted", db)] == ["active"]
    assert sent and sent[0][0] == CHAT and sent[0][1].startswith("✅")


def test_stage_text_reaches_status_endpoint(env):
    mod, agent, sent, db = env
    agent.set_login("ok", delay=1.5)
    agent.set("GET", "/v1/login/status/c111", 200, {"stage": "typing"})
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        seen = set()
        end = time.time() + 10
        while time.time() < end:
            job = c.get("/vinted/connect/status", params={"token": TOKEN}).json()["job"]
            seen.add(job.get("stage"))
            if job.get("status") != "running":
                break
            time.sleep(0.1)
    assert "Вводжу email і пароль…" in seen


@pytest.mark.parametrize(
    "code,status,title",
    [
        ("login_timeout", va.NEEDS_HUMAN, "Потрібне підтвердження"),
        ("bad_credentials", va.ERROR, "Невірний email або пароль"),
        ("profile_busy", va.AWAITING_LOGIN, "Mac зайнятий"),
        ("login_error", va.ERROR, "Не вдалось"),
    ],
)
def test_error_codes_show_title_next_step_and_notify(env, code, status, title):
    mod, agent, sent, db = env
    agent.set_login(code)
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        job = _wait_done(c)
    assert job["status"] == "error" and job["title"] == title and job["next_step"]
    assert va.get_account("c111", "vinted.fr", db).status == status
    assert sent[0][1].startswith("❌") and job["next_step"] in sent[0][1]


def test_needs_human_next_step_mentions_retry_button(env):
    mod, agent, sent, db = env
    agent.set_login("login_timeout")
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        job = _wait_done(c)
    assert "Повторити вхід на Mac" in job["next_step"]
    assert va.has_credentials(CHAT, "vinted.fr", db_path=db)


def test_blocked_notifies_operator_once(env):
    mod, agent, sent, db = env
    agent.set_login("blocked")
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        _wait_done(c)
    assert [cid for cid, _ in sent] == [CHAT, OWNER]
    assert "vinted.fr" in sent[1][1] and "a@b.c" not in sent[1][1]


def test_agent_down_gives_awaiting_login_fast(env):
    mod, agent, sent, db = env
    agent.stop()
    t = time.time()
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        job = _wait_done(c)
    assert time.time() - t < 8
    assert job["code"] == "agent_unreachable"
    assert va.get_account("c111", "vinted.fr", db).status == va.AWAITING_LOGIN


@pytest.mark.parametrize(
    "patch,status_code",
    [({"domain": "xx"}, 400), ({"password": ""}, 422), ({"email": " "}, 400),
     ({"token": "bad"}, 400)],
)
def test_validation(env, patch, status_code):
    mod, agent, sent, db = env
    with _client(mod) as c:
        r = c.post("/vinted/connect/login", data={**FORM, **patch})
    assert r.status_code == status_code
    assert agent.count("/v1/login") == 0
    assert va.list_accounts(CHAT, db) == []


def test_password_never_leaks(env, caplog):
    mod, agent, sent, db = env
    caplog.set_level(logging.DEBUG)
    agent.set("POST", "/v1/login", 422, {"detail": [{"input": {"password": PW}}]})
    with _client(mod) as c:
        page = c.post("/vinted/connect/login", data=FORM).text
        job = _wait_done(c)
        status_json = c.get("/vinted/connect/status", params={"token": TOKEN}).text
    blob = page + status_json + repr(job) + caplog.text + repr(sent)
    assert PW not in blob
    assert PW.encode() not in Path(db).read_bytes()


def test_second_submit_while_running_shows_waiting_page(env):
    mod, agent, sent, db = env
    agent.set_login("ok", delay=1.0)
    with _client(mod) as c:
        c.post("/vinted/connect/login", data=FORM)
        r = c.post("/vinted/connect/login", data=FORM)
        assert "Підключення" in r.text
        _wait_done(c)
    assert agent.count("/v1/login") == 1
