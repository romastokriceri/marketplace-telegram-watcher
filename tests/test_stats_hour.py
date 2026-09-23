import sqlite3

import stats


def test_avg_rpm_and_auctions_in_summary(tmp_path):
    db = str(tmp_path / "stats.db")
    stats.init_stats_db(db)
    for _ in range(30):
        stats.record_request("ebay", db)
        stats.record_request("vinted", db)
    for _ in range(5):
        stats.record_item_posted("ebay", db, detail="AUCTION")
    for _ in range(10):
        stats.record_item_posted("ebay", db, detail="FIXED_PRICE")
    stats.record_item_posted("vinted", db)

    summary = stats.daily_summary(db_path=db, rate_window_minutes=60.0)
    assert summary["requests_last_hour"]["ebay"] == 30
    assert summary["avg_rpm_hour"]["ebay"] == 0.5  # 30 / 60
    assert summary["ebay_auctions_posted"] == 5
    assert summary["ebay_auctions_hour"] == 5
    assert summary["ebay_auctions_today"] == 5
    assert summary["items_posted_hour"]["ebay"] == 15
    assert summary["items_posted_hour"]["vinted"] == 1
    assert summary["items_posted_today"]["ebay"] == 15
    assert summary["items_posted_today"]["vinted"] == 1
    assert summary["items_today"]["vinted"] == 1
    assert summary["items_filtered_today"]["kleinanzeigen"] == 0
    assert summary["hide_kleinanzeigen"] is True
    assert "kleinanzeigen" not in summary["display_platforms"]


def test_filtered_today_per_platform(tmp_path):
    db = str(tmp_path / "stats.db")
    stats.init_stats_db(db)
    stats.record_item_filtered("vinted", "seller", db)
    stats.record_item_filtered("vinted", "text", db)
    stats.record_item_filtered("ebay", "ai", db)
    stats.record_item_filtered("kleinanzeigen", "photo", db)

    summary = stats.daily_summary(db_path=db)
    assert summary["items_filtered_today"]["vinted"] == 2
    assert summary["items_filtered_today"]["ebay"] == 1
    # приховано від власниці
    assert summary["items_filtered_today"]["kleinanzeigen"] == 0
    assert summary["items_ai_filtered"]["ebay"] == 1

    raw = stats.daily_summary(db_path=db, hide_kleinanzeigen=False)
    assert raw["items_filtered_today"]["kleinanzeigen"] == 1


def test_today_uses_dedupe_when_events_undercount(tmp_path):
    stats_db = str(tmp_path / "stats.db")
    dedupe_db = str(tmp_path / "dedupe.db")
    stats.init_stats_db(stats_db)
    with sqlite3.connect(dedupe_db) as conn:
        conn.execute(
            """
            CREATE TABLE posted_items (
                platform TEXT NOT NULL,
                item_id TEXT NOT NULL,
                posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (platform, item_id)
            )
            """
        )
        for i in range(50):
            conn.execute(
                "INSERT INTO posted_items (platform, item_id) VALUES (?, ?)",
                ("vinted", f"v{i}"),
            )
        conn.commit()

    # лише 10 подій у stats — раніше виглядало як «недолік»
    for _ in range(10):
        stats.record_item_posted("vinted", stats_db)

    summary = stats.daily_summary(
        db_path=stats_db, dedupe_db_path=dedupe_db, hide_kleinanzeigen=True
    )
    assert summary["items_posted_today"]["vinted"] == 10
    assert summary["items_dedupe_today"]["vinted"] == 50
    assert summary["items_today"]["vinted"] == 50
