"""B7: видалення Vinted-акаунта: підтвердження, профіль Mac, відсутність залишків у БД."""
import asyncio
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("telegram")

import sessions_db  # noqa: E402
import test_account_db as tdb  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_accounts_ui as ui  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT, OTHER, OWNER = 111, 222, 999
FR, DE = "vinted.fr", "vinted.de"
PW = "plain-pw-XYZ-123"


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kw):
        self.sent.append(kw)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "accounts.db")
    sessions_db.init_db(db)
    va.init_db(db)
    cfg = SimpleNamespace(accounts_db_path=db, accounts_encryption_key=KEY, owner_chat_id=OWNER,
                          checkout_prefs_db_path=str(tmp_path / "prefs.db"))
    agent = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    agent.set("POST", "/v1/profile/delete", 200, {"ok": True})
    calls = []
    fake_prefs = SimpleNamespace(clear_prefs=lambda chat, dom, path: calls.append((chat, dom, path)))
    monkeypatch.setitem(sys.modules, "checkout_prefs", fake_prefs)
    yield SimpleNamespace(cfg=cfg, agent=agent, db=db, prefs_calls=calls, bot=FakeBot())
    agent.stop()


def populate(e, chat=CHAT, hosts=(FR, DE)):
    sessions_db.record_consent(chat, "vinted", e.db)
    for host in hosts:
        va.ensure_account(chat, host, db_path=e.db)
        va.put_credentials(chat, host, "a@b.c", PW, KEY, db_path=e.db)
        va.apply_agent_code(f"c{chat}", host, "ok", db_path=e.db)
        va.put_credentials(chat, host, "a@b.c", PW, KEY, db_path=e.db)  # знову: пароль для повтору


def rows_for(e, chat=CHAT):
    out = {}
    with sqlite3.connect(e.db) as c:
        for table in ("vinted_accounts", "pending_credentials", "user_sessions", "user_sessions_archive"):
            try:
                out[table] = c.execute(f"SELECT COUNT(*) FROM {table} WHERE chat_id=?", (chat,)).fetchone()[0]
            except sqlite3.OperationalError:
                out[table] = 0
    return out


def remove(e, **kw):
    return asyncio.run(ui.remove_accounts(e.bot, CHAT, e.cfg, **kw))


# ---- підтвердження ----

def test_prompt_names_mac_profile_and_has_yes_no(env):
    text, kb = ui.removal_prompt(CHAT, env.db, "fr")
    assert "профіль Chrome на Mac" in text and "Vinted (fr)" in text
    data = [b.callback_data for r in kb.inline_keyboard for b in r]
    assert data == ["account:unlink:do:fr", "account:vinted:consent_no"]
    assert [b.callback_data for r in ui.removal_prompt(CHAT, env.db, None)[1].inline_keyboard for b in r][0] == "account:unlink:do:all"
    assert ui.removal_prompt(CHAT, env.db, None, reset=True)[1].inline_keyboard[0][0].callback_data == "account:vinted:reset_do"


def test_delete_button_in_rows_except_while_logging_in(env):
    va.ensure_account(CHAT, FR, db_path=env.db)
    va.set_status("c111", FR, va.ERROR, db_path=env.db)
    assert "account:unlink:vinted:fr" in [b.callback_data for r in ui.account_rows(CHAT, env.db) for b in r]
    va.set_status("c111", FR, va.LOGGING_IN, db_path=env.db)
    assert "account:unlink:vinted:fr" not in [b.callback_data for r in ui.account_rows(CHAT, env.db) for b in r]


# ---- повне видалення ----

def test_remove_all_leaves_no_rows_and_calls_mac_per_account(env):
    populate(env)
    populate(env, chat=OTHER, hosts=(FR,))
    # стара blob-сесія в третьому регіоні й архівний рядок
    sessions_db.save_blob(CHAT, "vinted", "uk", {"cookies": []}, KEY, consented_at=1.0, db_path=env.db)
    sessions_db.save_blob(CHAT, "vinted", "fr", {"cookies": [{"v": "OLD"}]}, KEY, consented_at=1.0, db_path=env.db)
    va.apply_agent_code("c111", FR, "ok", db_path=env.db)  # архівує старий blob fr
    assert rows_for(env)["user_sessions_archive"] == 1

    result = remove(env)
    assert rows_for(env) == {"vinted_accounts": 0, "pending_credentials": 0, "user_sessions": 0,
                             "user_sessions_archive": 0}
    assert rows_for(env, OTHER)["vinted_accounts"] == 1 and rows_for(env, OTHER)["pending_credentials"] == 1
    sent = [b for m, p, b in env.agent.seen if p == "/v1/profile/delete"]
    assert sorted((b["account_id"], b["domain"]) for b in sent) == [("c111", DE), ("c111", FR)]
    assert result.mac_profiles_deleted == 2 and not result.mac_failed
    assert ui.removal_summary(result) == "Профіль Chrome на Mac видалено."
    assert {d for _, d, _ in env.prefs_calls} >= {"fr", "de", "uk"}
    assert env.bot.sent == []  # усе вдалось: оператора не турбуємо


def test_remove_single_region_keeps_the_other(env):
    populate(env)
    result = remove(env, short="fr")
    assert va.get_account("c111", FR, env.db) is None and va.get_account("c111", DE, env.db) is not None
    assert not va.has_credentials(CHAT, FR, db_path=env.db) and va.has_credentials(CHAT, DE, db_path=env.db)
    assert [s.domain for s in sessions_db.list_sessions(CHAT, "vinted", env.db)] == ["de"]
    assert [(c, d) for c, d, _ in env.prefs_calls] == [(CHAT, "fr")]
    assert result.accounts == (("fr", "deleted"),)


def test_password_and_blob_are_physically_overwritten(env):
    populate(env, hosts=(FR,))
    sessions_db.save_blob(CHAT, "vinted", "fr", {"cookies": [{"v": "OLD"}]}, KEY, consented_at=1.0, db_path=env.db)
    va.apply_agent_code("c111", FR, "ok", db_path=env.db)
    with sqlite3.connect(env.db) as c:
        tokens = [r[0] for r in c.execute("SELECT password_enc FROM pending_credentials")]
        tokens += [r[0] for r in c.execute("SELECT blob_enc FROM user_sessions_archive")]
    assert tokens
    remove(env)
    raw = Path(env.db).read_bytes()
    assert all(t.encode() not in raw for t in tokens)


@pytest.mark.parametrize("route", [(503, {"ok": False}, 0), (200, {"ok": False, "code": "profile_not_found"}, 0),
                                   (404, {"detail": "nope"}, 0)])
def test_mac_failure_still_wipes_server_and_notifies_operator(env, route):
    populate(env, hosts=(FR,))
    env.agent.routes[("POST", "/v1/profile/delete")] = route
    result = remove(env)
    assert rows_for(env) == {"vinted_accounts": 0, "pending_credentials": 0, "user_sessions": 0,
                             "user_sessions_archive": 0}
    assert len(result.mac_failed) == 1 and "не вдалось" in ui.removal_summary(result)
    msg = env.bot.sent[0]
    assert msg["chat_id"] == OWNER and "acct-c111-vinted.fr" in msg["text"] and "rm -rf" in msg["text"]


def test_mac_down_is_reported_not_raised(env):
    populate(env, hosts=(FR,))
    env.agent.stop()
    result = remove(env)
    assert result.mac_failed and va.get_account("c111", FR, env.db) is None


def test_owner_is_not_double_notified_about_own_removal(env):
    sessions_db.record_consent(OWNER, "vinted", env.db)
    va.ensure_account(OWNER, FR, db_path=env.db)
    env.agent.set("POST", "/v1/profile/delete", 503, {})
    asyncio.run(ui.remove_accounts(env.bot, OWNER, env.cfg))
    assert env.bot.sent == []


def test_can_skip_mac_profile(env):
    populate(env, hosts=(FR,))
    result = remove(env, delete_mac_profile=False)
    assert env.agent.count("/v1/profile/delete") == 0 and not result.mac_failed


def test_remove_with_nothing_to_remove(env):
    result = remove(env)
    assert result.accounts == () and ui.removal_summary(result) == "Профілів на Mac не було."


# ---- тестовий акаунт не зачіпає клієнтські дані ----

def test_delete_test_account_keeps_client_password(env):
    populate(env, hosts=(FR,))
    va.ensure_account(CHAT, FR, account_id="test1", db_path=env.db)
    va.delete_account(CHAT, FR, account_id="test1", db_path=env.db)
    assert va.get_account("c111", FR, env.db) is not None
    assert va.has_credentials(CHAT, FR, db_path=env.db)
    assert [s.domain for s in sessions_db.list_sessions(CHAT, "vinted", env.db)] == ["fr"]


def test_client_removal_does_not_touch_test_account(env):
    populate(env, hosts=(FR,))
    va.ensure_account(CHAT, FR, account_id="test1", db_path=env.db)
    remove(env)
    assert va.get_account("test1", FR, env.db) is not None


# ---- сторінка тестового акаунта: видалення ----

def test_test_account_ui_delete_wipes_rows_and_profile(env):
    pytest.importorskip("fastapi")
    pytest.importorskip("multipart")
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from fastapi.testclient import TestClient

    import test_account_ui

    tdb.save(CHAT, KEY, domain=FR, email="t@x.y", password=PW, db_path=env.db)
    va.ensure_account(CHAT, FR, account_id="test1", db_path=env.db)
    va.ensure_account(CHAT, FR, db_path=env.db)
    va.put_credentials(CHAT, FR, "a@b.c", "client-pw", KEY, db_path=env.db)
    app = FastAPI()
    cfg = SimpleNamespace(accounts_db_path=env.db, accounts_encryption_key=KEY, oauth_state_secret="s")
    test_account_ui.register(
        app, page=lambda title, body, status=200: HTMLResponse(body, status),
        verify_token=lambda token, secret: CHAT if token == "ok" else None,
        config=cfg, domain_hosts={"fr": FR})
    r = TestClient(app).post("/vinted/test-account/delete", data={"token": "ok"})
    assert r.status_code == 200 and "Профіль Chrome на Mac видалено" in r.text
    assert tdb.get_meta(CHAT, KEY, env.db) is None
    assert va.get_account("test1", FR, env.db) is None
    assert va.get_account("c111", FR, env.db) is not None and va.has_credentials(CHAT, FR, db_path=env.db)
    body = [b for m, p, b in env.agent.seen if p == "/v1/profile/delete"][0]
    assert body == {"account_id": "test1", "domain": FR}
