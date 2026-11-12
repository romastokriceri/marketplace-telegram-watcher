import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sessions_db  # noqa: E402
import vinted_account_ctl as ctl  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
PW = "plain-pw-XYZ-123"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "accounts.db")
    sessions_db.init_db(db)
    va.init_db(db)
    agent = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    cfg = SimpleNamespace(accounts_db_path=db, accounts_encryption_key=KEY)
    yield cfg, agent, db
    agent.stop()


def call(cfg, *argv):
    lines = []
    code = ctl.main(list(argv), config=cfg, out=lines.append)
    return code, "\n".join(lines)


def test_usage_and_unknown_command(env):
    cfg, _, _ = env
    assert call(cfg)[0] == 2
    assert call(cfg, "boom")[0] == 2


def test_status_empty_and_rows_without_secrets(env):
    cfg, _, db = env
    assert call(cfg, "status") == (0, "Акаунтів немає.")
    va.ensure_account(111, "vinted.fr", db_path=db)
    va.put_credentials(111, "vinted.fr", "a@b.c", PW, KEY, db_path=db)
    code, out = call(cfg, "status")
    assert code == 0 and "c111" in out and "awaiting_login" in out and "так" in out
    assert PW not in out and "a@b.c" not in out
    assert "c111" in call(cfg, "status", "111", "fr")[1]
    assert call(cfg, "status", "111", "de") == (0, "Акаунтів немає.")
    assert call(cfg, "status", "abc")[0] == 2


def test_retry_uses_pending_password(env):
    cfg, agent, db = env
    va.ensure_account(111, "vinted.fr", db_path=db)
    va.put_credentials(111, "vinted.fr", "a@b.c", PW, KEY, db_path=db)
    agent.set_login("ok")
    code, out = call(cfg, "retry", "111", "fr")
    assert code == 0 and "logged_in" in out and PW not in out
    assert va.get_account("c111", "vinted.fr", db).status == va.LOGGED_IN


def test_retry_without_password_and_bad_args(env):
    cfg, agent, db = env
    va.ensure_account(111, "vinted.fr", db_path=db)
    code, out = call(cfg, "retry", "111", "vinted.fr")
    assert code == 1 and "Немає збереженого пароля" in out
    assert call(cfg, "retry", "111")[0] == 2
    assert call(cfg, "retry", "111", "xx")[0] == 2
    assert call(cfg, "retry", "abc", "fr")[0] == 2


def test_check_command(env):
    cfg, agent, db = env
    va.ensure_account(111, "vinted.fr", db_path=db)
    va.apply_agent_code("c111", "vinted.fr", "ok", db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": True})
    code, out = call(cfg, "check", "111", "fr")
    assert code == 0 and "сесія активна" in out
    agent.set("POST", "/v1/session/check", 200, {"ok": False, "code": "login_required"})
    code, out = call(cfg, "check", "111", "fr")
    assert code == 1 and "awaiting_login" in out
    assert call(cfg, "check", "111", "de")[1].startswith("не ok: акаунт не знайдено")


def _seed_legacy(db):
    sessions_db.record_consent(111, "vinted", db)
    sessions_db.save_blob(111, "vinted", "fr", {"cookies": []}, KEY, consented_at=1.0, db_path=db)
    sessions_db.save_blob(111, "vinted", "de", {"cookies": []}, KEY, consented_at=1.0, db_path=db)
    sessions_db.set_session_status(111, "vinted", "de", sessions_db.STATUS_INVALID, db_path=db)
    sessions_db.save_blob(222, "vinted", "uk", {"cookies": []}, KEY, consented_at=1.0, db_path=db)


def test_deactivate_legacy_is_dry_run_by_default(env):
    cfg, agent, db = env
    _seed_legacy(db)
    code, out = call(cfg, "deactivate-legacy")
    assert code == 0 and "лише перегляд" in out and "Знайдено 3" in out
    assert all(s.status != sessions_db.STATUS_REVOKED
               for chat in (111, 222) for s in sessions_db.list_sessions(chat, "vinted", db))


def test_deactivate_legacy_marks_revoked_and_never_deletes(env):
    cfg, agent, db = env
    _seed_legacy(db)
    with sqlite3.connect(db) as c:
        before = c.execute("SELECT chat_id, domain, blob_enc FROM user_sessions ORDER BY 1,2").fetchall()
    code, out = call(cfg, "deactivate-legacy", "--yes")
    assert code == 0 and "Позначено revoked: 3" in out
    with sqlite3.connect(db) as c:
        rows = c.execute("SELECT chat_id, domain, blob_enc, status FROM user_sessions ORDER BY 1,2").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == before  # рядки й blob на місці
    assert {r[3] for r in rows} == {"revoked"}
    assert not sessions_db.has_active_session(111, "vinted", db)
    assert call(cfg, "deactivate-legacy", "--yes")[1] == "Старих сесій із blob не знайдено."


def test_deactivate_legacy_chat_filter_and_skips_mac_rows(env):
    cfg, agent, db = env
    _seed_legacy(db)
    va.ensure_account(333, "vinted.fr", db_path=db)
    va.apply_agent_code("c333", "vinted.fr", "ok", db_path=db)  # Mac-акаунт: blob порожній
    call(cfg, "deactivate-legacy", "111", "--yes")
    assert [s.status for s in sessions_db.list_sessions(222, "vinted", db)] == ["active"]
    assert [s.status for s in sessions_db.list_sessions(333, "vinted", db)] == ["active"]
    assert call(cfg, "deactivate-legacy", "abc")[0] == 2


def test_deactivate_legacy_rejects_extra_arguments_and_changes_nothing(env):
    cfg, agent, db = env
    _seed_legacy(db)
    # так виглядає коментар zsh, вставлений разом із командою
    code, out = call(cfg, "deactivate-legacy", "111", "--yes", "#", "позначити", "revoked")
    assert code == 2 and "Зайві аргументи" in out
    assert all(s.status != sessions_db.STATUS_REVOKED
               for chat in (111, 222) for s in sessions_db.list_sessions(chat, "vinted", db))
