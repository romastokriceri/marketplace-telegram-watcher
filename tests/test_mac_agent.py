from checkout.mac_agent import domain_from_item_url


def test_domain_from_item_url_accepts_supported_item_urls():
    assert domain_from_item_url("https://www.vinted.de/items/123-test") == "de"
    assert domain_from_item_url("https://www.vinted.co.uk/items/123-test") == "uk"


def test_domain_from_item_url_rejects_non_item_urls_and_unknown_hosts():
    assert domain_from_item_url("https://www.vinted.de/catalog") is None
    assert domain_from_item_url("http://www.vinted.de/items/123-test") is None
    assert domain_from_item_url("https://example.test/items/123-test") is None
