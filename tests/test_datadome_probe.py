"""Focused tests for the no-purchase local Vinted probe."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _probe_module():
    path = Path(__file__).resolve().parents[1] / "tools" / "datadome_probe.py"
    spec = importlib.util.spec_from_file_location("datadome_probe", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_does_not_require_agent_configuration(monkeypatch):
    probe = _probe_module()
    monkeypatch.delenv("CHECKOUT_MODE", raising=False)
    monkeypatch.delenv("MAC_CHECKOUT_URL", raising=False)
    monkeypatch.delenv("MAC_AGENT_SECRET", raising=False)

    assert probe._validate_environment() == []


def test_probe_rejects_another_checkout_mode(monkeypatch):
    probe = _probe_module()
    monkeypatch.setenv("CHECKOUT_MODE", "server_playwright")

    assert probe._validate_environment() == [
        "CHECKOUT_MODE must be local_playwright when set"
    ]
