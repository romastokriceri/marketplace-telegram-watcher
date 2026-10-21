"""Paid-only AI filter defaults + 429 rotation."""

from ai_filter import (
    AiFilter,
    DEFAULT_MODELS,
    PAID_RATE_LIMIT_COOLDOWN_SECONDS,
    _is_free_model,
)


def test_default_models_are_paid_only():
    assert DEFAULT_MODELS[0] == "gemini/gemini-3.1-flash-lite"
    assert all(not _is_free_model(m) for m in DEFAULT_MODELS)
    assert "openrouter/google/gemini-3.1-flash-lite" in DEFAULT_MODELS


def test_free_429_still_demotes_if_user_adds_free(monkeypatch):
    import time

    monkeypatch.setenv("DAY_START_HOUR", "8")
    monkeypatch.setenv("TIMEZONE", "UTC")
    models = [
        "google/gemma-4-31b-it:free",
        "gemini/gemini-3.1-flash-lite",
        "openrouter/google/gemini-3.1-flash-lite",
    ]
    af = AiFilter(api_key="k", models=models, enabled=True)
    cd = af._on_rate_limited("google/gemma-4-31b-it:free")
    assert cd >= 3600.0
    now = time.monotonic()
    assert af._cooldown_until["google/gemma-4-31b-it:free"] > now
    assert "gemini/gemini-3.1-flash-lite" not in af._cooldown_until
    assert af._ordered_models()[0] == "gemini/gemini-3.1-flash-lite"


def test_paid_429_short_cooldown_and_rotates():
    af = AiFilter(api_key="k", models=list(DEFAULT_MODELS), enabled=True)
    limited = "gemini/gemini-3.1-flash-lite"
    cd = af._on_rate_limited(limited)
    assert cd == 15.0
    assert cd == PAID_RATE_LIMIT_COOLDOWN_SECONDS
    assert "openrouter/google/gemini-3.1-flash-lite" not in af._cooldown_until
    ordered = af._ordered_models()
    assert ordered[0] != limited
    assert ordered[0] == "openrouter/google/gemini-3.1-flash-lite"
