"""cleanup_user.py стирає й нові таблиці (B7): паролі, акаунти, доставку, архів сесій."""
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cleanup_user  # noqa: E402
import purchase_intents as pi  # noqa: E402
import sessions_db  # noqa: E402
import test_account_db as tdb  # noqa: E402
import vinted_accounts_db as va  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT, OTHER = 111, 222


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    accounts = str(tmp_path / "accounts.db")
    prefs = str(tmp_path / "prefs.db")
    intents = str(tmp_path / "intents.db")
    sessions_db.init_db(accounts)
    va.init_db(accounts)
    for chat in (CHAT, OTHER):
        sessions_db.record_consent(chat, "vinted", accounts)
        va.ensure_account(chat, "vinted.fr", db_path=accounts)
        sessions_db.save_blob(chat, "vinted", "fr", {"cookies": []}, KEY, consented_at=1.0, db_path=accounts)
        va.apply_agent_code(f"c{chat}", "vinted.fr", "ok", db_path=accounts)  # архівує blob
        va.put_credentials(chat, "vinted.fr", "a@b.c", "plain-pw-XYZ", KEY, db_path=accounts)  # пароль для повтору
        tdb.save(chat, KEY, domain="vinted.fr", email="t@x.y", password="tp", db_path=accounts)
    with sqlite3.connect(prefs) as c:
        c.execute("CREATE TABLE checkout_prefs (chat_id INTEGER, domain TEXT, blob_enc TEXT, updated_at REAL)")
        c.executemany("INSERT INTO checkout_prefs VALUES (?,?,?,?)", [(CHAT, "fr", "enc", 1), (OTHER, "fr", "enc", 1)])
    for chat in (CHAT, OTHER):
        iid = pi.create_offered(platform="vinted", item_id=str(chat), title="", price=1, currency="EUR",
                                url="u", posted_chat_id=-1, db_path=intents)
        pi.mark_awaiting_confirm(iid, chat, intents)
    conf = SimpleNamespace(
        access_db_path=str(tmp_path / "none1.db"), db_path=str(tmp_path / "none2.db"),
        accounts_db_path=accounts, snipes_db_path=str(tmp_path / "none3.db"),
        purchase_intents_db_path=intents, checkout_prefs_db_path=prefs)
    monkeypatch.setattr(cleanup_user, "load_config", lambda: conf)
    return conf


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["cleanup_user.py", *args])
    cleanup_user.main()


def count(path, table, col, chat):
    with sqlite3.connect(path) as c:
        return c.execute(f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (chat,)).fetchone()[0]


TABLES = [("accounts_db_path", "vinted_accounts", "chat_id"), ("accounts_db_path", "pending_credentials", "chat_id"),
          ("accounts_db_path", "user_sessions", "chat_id"), ("accounts_db_path", "user_sessions_archive", "chat_id"),
          ("accounts_db_path", "test_account", "chat_id"), ("checkout_prefs_db_path", "checkout_prefs", "chat_id"),
          ("purchase_intents_db_path", "purchase_intents", "requester_chat_id")]


def test_dry_run_changes_nothing(cfg, monkeypatch, capsys):
    run(monkeypatch, str(CHAT), "--dry-run")
    for path_key, table, col in TABLES:
        assert count(getattr(cfg, path_key), table, col, CHAT) >= 1, table
    out = capsys.readouterr().out
    assert "<encrypted>" in out and "plain-pw-XYZ" not in out


def test_yes_wipes_user_everywhere_and_keeps_others(cfg, monkeypatch):
    run(monkeypatch, str(CHAT), "--yes")
    for path_key, table, col in TABLES:
        assert count(getattr(cfg, path_key), table, col, CHAT) == 0, table
        assert count(getattr(cfg, path_key), table, col, OTHER) >= 1, table
    assert list(Path(cfg.accounts_db_path).parent.glob("accounts.db.bak-*"))


def test_deleted_secrets_are_not_left_in_the_file(cfg, monkeypatch):
    with sqlite3.connect(cfg.accounts_db_path) as c:
        token = c.execute("SELECT password_enc FROM pending_credentials WHERE chat_id=?", (CHAT,)).fetchone()[0]
    run(monkeypatch, str(CHAT), "--yes")
    assert token.encode() not in Path(cfg.accounts_db_path).read_bytes()
