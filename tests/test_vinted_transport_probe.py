from vinted_parser import classify_vinted_transport


def test_classify_api_ok():
    mode, needs, summary = classify_vinted_transport(
        api_json_ok=True,
        api_item_count=12,
        html_status=200,
        html_has_itembox_marker=True,
        html_item_count=12,
    )
    assert mode == "api"
    assert needs is False
    assert "JSON API OK" in summary


def test_classify_html_fallback_no_auto_rewrite():
    mode, needs, summary = classify_vinted_transport(
        api_json_ok=False,
        api_item_count=0,
        html_status=200,
        html_has_itembox_marker=True,
        html_item_count=40,
    )
    assert mode == "html_fallback"
    assert needs is False
    assert "HTML catalog OK" in summary
    assert "автофікс" in summary.lower() or "rewrite" in summary.lower()


def test_classify_markup_drift_needs_human():
    mode, needs, summary = classify_vinted_transport(
        api_json_ok=False,
        api_item_count=0,
        html_status=200,
        html_has_itembox_marker=True,
        html_item_count=0,
    )
    assert mode == "markup_drift"
    assert needs is True
    assert "data-testid" in summary


def test_classify_broken_needs_human():
    mode, needs, summary = classify_vinted_transport(
        api_json_ok=False,
        api_item_count=0,
        html_status=403,
        html_has_itembox_marker=False,
        html_item_count=0,
    )
    assert mode == "broken"
    assert needs is True


def test_classify_bootstrap_blocked():
    mode, needs, summary = classify_vinted_transport(
        api_json_ok=False,
        api_item_count=0,
        html_status=0,
        html_has_itembox_marker=False,
        html_item_count=0,
        domain="fr",
        bootstrap_ok=False,
    )
    assert mode == "blocked"
    assert needs is True
    assert "proxy" in summary.lower() or "Datadome" in summary
