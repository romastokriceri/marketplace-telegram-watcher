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
    assert summary["items_filtered_today"]["kleinanzeigen"] == 1
    assert summary["items_ai_filtered"]["ebay"] == 1
