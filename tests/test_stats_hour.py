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
    assert summary["items_posted_hour"]["ebay"] == 15
    assert summary["items_posted_hour"]["vinted"] == 1
