from __future__ import annotations

import checkout_metrics


def test_checkout_summary_aggregates_safe_stage_timings(tmp_path):
    db_path = str(tmp_path / "checkout_metrics.db")
    checkout_metrics.record_attempt(
        trace_id="trace-1",
        code="checkout_ready",
        ok=True,
        elapsed_ms=2_000,
        timings=[{"name": "item_navigation", "duration_ms": 1_500, "outcome": "ok"}],
        db_path=db_path,
    )
    checkout_metrics.record_attempt(
        trace_id="trace-2",
        code="datadome_challenge",
        ok=False,
        elapsed_ms=3_000,
        timings=[{"name": "item_navigation", "duration_ms": 2_500, "outcome": "ok"}],
        db_path=db_path,
    )

    summary = checkout_metrics.summarize(hours=1, db_path=db_path)

    assert summary.total == 2
    assert summary.ready == 1
    assert summary.captcha == 1
    assert summary.median_ms == 2_000
    assert summary.p95_ms == 3_000
    assert summary.stages[0].name == "item_navigation"
    assert summary.stages[0].p95_ms == 2_500
