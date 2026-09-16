from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import silence_watchdog as sw
from health_probe import ProbeResult, format_probe_block


def _cfg(**kwargs):
    base = dict(
        timezone="Europe/Berlin",
        day_start_hour=8,
        night_start_hour=22,
        stats_db_path=":memory:",
        db_path=":memory:",
        oauth_callback_port=8443,
        oauth_callback_base_url="https://oauth.example",
        telegram_bot_token="tok",
        owner_chat_id=111,
        owner_client_chat_id=None,
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_baseline_uses_day_start_not_yesterday_post():
    # 10:00 Berlin = 08:00 UTC (CEST +2 in Sep) — use fixed offset via aware dt
    # We pass timezone Europe/Berlin; construct now as 10:00 local via UTC.
    # Simpler: monkeypatch silence via explicit last_posted yesterday.
    config = _cfg()
    now = datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc)  # mid-day-ish UTC
    last = datetime(2026, 9, 15, 18, 0, tzinfo=timezone.utc)
    started = datetime(2026, 9, 16, 6, 0, tzinfo=timezone.utc)
    baseline = sw.silence_baseline(
        config, now_utc=now, last_posted=last, process_started=started
    )
    # day_start local 08:00 Berlin on 2026-09-16 = 06:00 UTC (CEST)
    assert baseline >= started
    # last yesterday must NOT keep silence counting overnight
    assert baseline > last


def test_silence_minutes_below_threshold_early_morning():
    config = _cfg()
    # 30 хв після baseline: last_posted і process_started = той самий момент
    started = datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc)
    now = started + timedelta(minutes=30)
    # last_posted свіжий — baseline = last (= started), quiet ≈ 30
    mins = sw.silence_minutes(
        config,
        now_utc=now,
        last_posted=started,
        process_started=started - timedelta(hours=2),
    )
    assert 25 <= mins <= 35


def test_baseline_prefers_newer_post():
    config = _cfg()
    now = datetime(2026, 9, 16, 14, 0, tzinfo=timezone.utc)
    started = datetime(2026, 9, 16, 6, 0, tzinfo=timezone.utc)
    last = datetime(2026, 9, 16, 13, 0, tzinfo=timezone.utc)
    baseline = sw.silence_baseline(
        config, now_utc=now, last_posted=last, process_started=started
    )
    assert baseline == last
    assert sw.silence_minutes(
        config, now_utc=now, last_posted=last, process_started=started
    ) == pytest.approx(60.0)



@pytest.mark.asyncio
async def test_check_skips_when_fresh(monkeypatch):
    sw.reset_alert_cooldown_for_tests()
    config = _cfg()
    monkeypatch.setenv("SILENCE_ALERT_ENABLED", "1")
    monkeypatch.setenv("SILENCE_ALERT_MINUTES", "60")
    now = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)
    last = now.replace(minute=0)  # 0 min silence from last; baseline=last

    monkeypatch.setattr(sw.stats, "last_item_posted_at", lambda *_a, **_k: last)
    monkeypatch.setattr(
        sw,
        "silence_minutes",
        lambda *a, **k: 10.0,
    )
    monkeypatch.setattr(sw, "_is_night", lambda *a, **k: False)

    sent = []

    async def fake_send(*a, **k):
        sent.append(a)
        return True

    monkeypatch.setattr(sw, "send_alert", fake_send)
    text = await sw.check_posting_silence(config)
    assert text is None
    assert sent == []


@pytest.mark.asyncio
async def test_check_alerts_and_includes_probes(monkeypatch):
    sw.reset_alert_cooldown_for_tests()
    config = _cfg()
    monkeypatch.setenv("SILENCE_ALERT_ENABLED", "1")
    monkeypatch.setenv("SILENCE_ALERT_MINUTES", "60")
    monkeypatch.setenv("SILENCE_ALERT_COOLDOWN_MINUTES", "1")

    monkeypatch.setattr(sw.stats, "last_item_posted_at", lambda *_a, **_k: None)
    monkeypatch.setattr(sw, "silence_minutes", lambda *a, **k: 95.0)
    monkeypatch.setattr(sw, "_is_night", lambda *a, **k: False)

    probes = [
        ProbeResult("OAuth local", True, "HTTP 200"),
        ProbeResult("eBay API", False, "TCP fail", "Firewall outbound"),
    ]

    async def fake_probes(**kwargs):
        return probes

    monkeypatch.setattr(sw, "run_endpoint_probes", fake_probes)
    sent = []

    async def fake_send(token, chat_id, text):
        sent.append((chat_id, text))
        return True

    monkeypatch.setattr(sw, "send_alert", fake_send)
    text = await sw.check_posting_silence(config)
    assert text and "ЕКСТРЕННО" in text
    assert "eBay API" in text
    assert "Firewall outbound" in text
    assert sent and sent[0][0] == "111"


def test_format_probe_block():
    block = format_probe_block(
        [ProbeResult("A", True, "ok"), ProbeResult("B", False, "no", "fix me")]
    )
    assert "✅ A: ok" in block
    assert "❌ B: no" in block
    assert "fix me" in block
