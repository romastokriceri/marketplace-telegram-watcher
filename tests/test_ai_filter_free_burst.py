"""Free morning burst → paid-only після 429 на :free."""

from ai_filter import (
    AiFilter,
    DEFAULT_MODELS,
    PAID_RATE_LIMIT_COOLDOWN_SECONDS,
    _is_free_model,
)


def test_default_models_free_then_cheap_paid():
    assert _is_free_model(DEFAULT_MODELS[0])
    paid = [m for m in DEFAULT_MODELS if not _is_free_model(m)]
    assert paid[0] == "qwen/qwen3.7-flash"
    assert "google/gemini-2.5-flash-lite" in paid


def test_free_429_demotes_entire_free_pool(monkeypatch):
    import time

    monkeypatch.setenv("DAY_START_HOUR", "8")
    monkeypatch.setenv("TIMEZONE", "UTC")
    af = AiFilter(api_key="k", models=list(DEFAULT_MODELS), enabled=True)
    cd = af._on_rate_limited("google/gemma-4-31b-it:free")
    assert cd >= 3600.0
    now = time.monotonic()
    for m in af.models:
        if _is_free_model(m):
            assert af._cooldown_until[m] > now
        else:
            assert m not in af._cooldown_until
    ready = af._ordered_models()
    assert ready[0] == "qwen/qwen3.7-flash"
    assert not _is_free_model(ready[0])


def test_paid_429_short_cooldown_and_rotates():
    af = AiFilter(api_key="k", models=list(DEFAULT_MODELS), enabled=True)
    limited = "qwen/qwen3.7-flash"
    cd = af._on_rate_limited(limited)
    assert cd == 15.0
    assert cd == PAID_RATE_LIMIT_COOLDOWN_SECONDS
    assert "google/gemma-4-31b-it:free" not in af._cooldown_until
    assert "google/gemini-2.5-flash-lite" not in af._cooldown_until
    # ротація зсунута — наступний запит починає з наступної після limited
    ordered = af._ordered_models()
    assert ordered[0] != limited
    assert ordered[0] == "google/gemini-2.5-flash-lite"
