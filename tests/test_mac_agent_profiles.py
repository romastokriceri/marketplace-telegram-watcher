"""A1: profile naming/validation. Pure logic: no Playwright, no real Vinted."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from checkout import mac_agent
from checkout.mac_agent import (
    _check_target,
    _profile_for,
    domain_from_item_url,
    host_from_item_url,
    normalize_domain,
    profile_key,
    profile_name,
    valid_account_id,
)


def test_profile_name_is_acct_account_domain():
    assert profile_name("test1", "vinted.fr") == "acct-test1-vinted.fr"
    assert profile_key("c123456", "vinted.co.uk") == "c123456-vinted.co.uk"


@pytest.mark.parametrize("bad", ["", "a b", "../x", "a/b", "x" * 41, "é", "a.b"])
def test_account_id_validation_rejects(bad):
    assert not valid_account_id(bad)
    with pytest.raises(ValueError):
        profile_name(bad, "vinted.fr")


@pytest.mark.parametrize("good", ["test1", "c1", "A_b-9", "x" * 40])
def test_account_id_validation_accepts(good):
    assert valid_account_id(good)


def test_normalize_domain():
    assert normalize_domain("vinted.fr") == "vinted.fr"
    assert normalize_domain(" WWW.Vinted.DE ") == "vinted.de"
    assert normalize_domain("vinted.co.uk") == "vinted.co.uk"
    for bad in ("example.com", "vinted", "vinted.f", "https://vinted.fr", "vinted.fr/x", "", None, 5):
        assert normalize_domain(bad) is None


def test_profile_for_uses_root_override_and_has_no_symlink_dependency(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path))
    path = _profile_for("test1", "vinted.fr")
    assert path == tmp_path / "acct-test1-vinted.fr"
    assert path.parent == tmp_path


@pytest.mark.skipif(
    os.name == "nt",
    reason="On Windows the default root is data/vinted_agent_profiles; "
    "see test_win_agent_proxy.py::test_windows_defaults_and_chromium_kwargs",
)
def test_profile_for_default_root(monkeypatch):
    monkeypatch.delenv("MAC_VINTED_PROFILE_DIR", raising=False)
    path = _profile_for("test1", "vinted.fr")
    assert path.parts[-4:] == ("Library", "Application Support", "marketplace-vinted", "acct-test1-vinted.fr")


def test_host_vs_domain_code():
    url = "https://www.vinted.fr/items/123-test"
    assert host_from_item_url(url) == "vinted.fr"
    assert domain_from_item_url(url) == "fr"
    assert host_from_item_url("https://www.vinted.co.uk/items/1-x") == "vinted.co.uk"
    assert host_from_item_url("http://www.vinted.fr/items/1-x") is None
    assert host_from_item_url("https://example.test/items/1-x") is None


def test_check_target():
    assert _check_target("test1", None, "vinted.fr") is None
    assert _check_target("test1", "www.vinted.fr", "vinted.fr") is None
    assert _check_target("bad id", None, "vinted.fr")[0] == "bad_account"
    assert _check_target("test1", "nonsense", "vinted.fr")[0] == "bad_domain"
    assert _check_target("test1", "vinted.de", "vinted.fr")[0] == "invalid_item_url"


# ---- HTTP surface (TestClient never reaches Playwright on these paths) -------------

SECRET = {"X-Mac-Agent-Secret": "s3cret-for-tests"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SECRET", "s3cret-for-tests")
    monkeypatch.delenv("MAC_AGENT_ALLOW_STORAGE_STATE", raising=False)
    return TestClient(mac_agent.app)


def test_prepare_requires_account_id(client):
    r = client.post(
        "/v1/prepare",
        headers=SECRET,
        json={"request_id": "req-12345678", "item_url": "https://www.vinted.fr/items/123-test-item"},
    )
    assert r.status_code == 422


def test_prepare_rejects_bad_account_and_domain_mismatch_without_touching_chrome(client):
    base = {"request_id": "req-12345678", "item_url": "https://www.vinted.fr/items/123-test-item"}
    r = client.post("/v1/prepare", headers=SECRET, json={**base, "account_id": "../evil"})
    assert r.json()["code"] == "bad_account"
    r = client.post("/v1/prepare", headers=SECRET, json={**base, "account_id": "test1", "domain": "vinted.de"})
    assert r.json()["code"] == "invalid_item_url"


def test_prepare_requires_secret(client):
    r = client.post(
        "/v1/prepare",
        json={"request_id": "req-12345678", "item_url": "https://www.vinted.fr/items/1-x-yyyyy", "account_id": "test1"},
    )
    assert r.status_code == 401


def test_validate_is_disabled_by_default(client):
    r = client.post(
        "/v1/validate",
        headers=SECRET,
        json={"domain": "vinted.fr", "storage_state": {"cookies": [{"name": "a", "value": "b"}]}},
    )
    body = r.json()
    assert body["ok"] is False and body["code"] == "disabled"
    assert body["storage_state"] is None


def test_login_validates_before_launching(client):
    r = client.post(
        "/v1/login",
        headers=SECRET,
        json={"account_id": "bad id", "domain": "vinted.fr", "email": "a@b.c", "password": "x"},
    )
    assert r.json()["code"] == "bad_account"
    r = client.post(
        "/v1/login",
        headers=SECRET,
        json={"account_id": "test1", "domain": "evil.com", "email": "a@b.c", "password": "x"},
    )
    assert r.json()["code"] == "bad_domain"
