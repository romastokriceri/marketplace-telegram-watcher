import json

from cryptography.fernet import Fernet

import sessions_db


def _key() -> str:
    return Fernet.generate_key().decode()


def _state(host: str = ".vinted.de") -> dict:
    return {
        "cookies": [
            {"name": "access_token_web", "value": "secret-cookie", "domain": host}
        ],
        "origins": [],
    }


def test_infer_es_it_domains():
    assert sessions_db.infer_vinted_domain(_state(".vinted.es")) == "es"
    assert sessions_db.infer_vinted_domain(_state(".vinted.it")) == "it"
    assert sessions_db.infer_vinted_domain(_state(".vinted.pl")) == "pl"


def test_consent_then_import_roundtrip(tmp_path):
    db = str(tmp_path / "accounts.db")
    key = _key()
    sessions_db.init_db(db)
    sessions_db.record_consent(7, "vinted", db)

    awaiting = sessions_db.list_sessions(7, "vinted", db)
    assert len(awaiting) == 1
    assert awaiting[0].status == sessions_db.STATUS_AWAITING_IMPORT
    assert awaiting[0].domain == sessions_db.DOMAIN_PENDING

    session_file = tmp_path / "vinted_session.json"
    session_file.write_text(json.dumps(_state()), encoding="utf-8")

    domain = sessions_db.import_storage_state_file(
        7, key, path=session_file, db_path=db
    )
    assert domain == "de"

    metas = sessions_db.list_sessions(7, "vinted", db)
    assert len(metas) == 1
    assert metas[0].status == sessions_db.STATUS_ACTIVE
    assert metas[0].domain == "de"
    assert sessions_db.has_active_session(7, "vinted", db)

    loaded = sessions_db.load_blob(7, "vinted", "de", key, db)
    assert loaded["cookies"][0]["value"] == "secret-cookie"


def test_import_without_consent_fails(tmp_path):
    db = str(tmp_path / "accounts.db")
    sessions_db.init_db(db)
    session_file = tmp_path / "vinted_session.json"
    session_file.write_text(json.dumps(_state()), encoding="utf-8")
    try:
        sessions_db.import_storage_state_file(
            7, _key(), path=session_file, db_path=db
        )
        assert False, "expected SessionImportError"
    except sessions_db.SessionImportError as exc:
        assert "згоду" in str(exc)


def test_list_sessions_does_not_expose_blob(tmp_path):
    db = str(tmp_path / "accounts.db")
    key = _key()
    sessions_db.init_db(db)
    sessions_db.record_consent(1, "vinted", db)
    sessions_db.save_blob(
        1, "vinted", "de", _state(), key, consented_at=1.0, db_path=db
    )
    meta = sessions_db.list_sessions(1, "vinted", db)[0]
    assert not hasattr(meta, "blob_enc")
    assert "secret-cookie" not in repr(meta)


def test_multi_domain_vinted_sessions(tmp_path):
    """uk + fr + us одночасно в одного chat_id."""
    db = str(tmp_path / "accounts.db")
    key = _key()
    sessions_db.init_db(db)
    sessions_db.record_consent(7, "vinted", db)
    sessions_db.save_blob(
        7, "vinted", "uk", _state(".vinted.co.uk"), key, consented_at=1.0, db_path=db
    )
    # друга згода після вже активного регіону — раніше блокувалась
    sessions_db.record_consent(7, "vinted", db)
    sessions_db.save_blob(
        7, "vinted", "fr", _state(".vinted.fr"), key, consented_at=1.0, db_path=db
    )
    sessions_db.record_consent(7, "vinted", db)
    sessions_db.save_blob(
        7, "vinted", "us", _state(".vinted.com"), key, consented_at=1.0, db_path=db
    )
    metas = sessions_db.list_sessions(7, "vinted", db)
    active = [m for m in metas if m.status == sessions_db.STATUS_ACTIVE]
    assert {m.domain for m in active} == {"uk", "fr", "us"}
    sessions_db.delete_domain(7, "vinted", "fr", db)
    left = {
        m.domain
        for m in sessions_db.list_sessions(7, "vinted", db)
        if m.status == sessions_db.STATUS_ACTIVE
    }
    assert left == {"uk", "us"}


def test_unlink_wipes_rows(tmp_path):
    db = str(tmp_path / "accounts.db")
    key = _key()
    sessions_db.init_db(db)
    sessions_db.record_consent(1, "vinted", db)
    sessions_db.save_blob(
        1, "vinted", "fr", _state(".vinted.fr"), key, consented_at=1.0, db_path=db
    )
    sessions_db.delete_platform(1, "vinted", db)
    assert sessions_db.list_sessions(1, "vinted", db) == []
    assert sessions_db.load_blob(1, "vinted", "fr", key, db) is None


def test_set_session_status_validated(tmp_path):
    db = str(tmp_path / "accounts.db")
    key = _key()
    sessions_db.init_db(db)
    sessions_db.record_consent(1, "vinted", db)
    sessions_db.save_blob(
        1, "vinted", "de", _state(), key, consented_at=1.0, db_path=db
    )
    sessions_db.set_session_status(
        1, "vinted", "de", sessions_db.STATUS_ACTIVE, touch_validated=True, db_path=db
    )
    meta = sessions_db.list_sessions(1, "vinted", db)[0]
    assert meta.last_validated_at is not None
    sessions_db.set_session_status(
        1, "vinted", "de", sessions_db.STATUS_INVALID, db_path=db
    )
    assert sessions_db.list_sessions(1, "vinted", db)[0].status == sessions_db.STATUS_INVALID
