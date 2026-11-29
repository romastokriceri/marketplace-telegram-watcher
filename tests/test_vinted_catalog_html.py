"""SSR ItemBox HTML parsing (API /catalog/items 404 fallback)."""

from vinted_parser import VintedParser

SAMPLE = """
<div data-testid="product-item-id-10009769326">
  <img src="https://images1.vinted.net/t/01/310x430/a.webp"
       alt="Nike sneakers, Marke: Nike, Zustand: Sehr gut, Größe: 38.5, 14.00 €, 15.40 €"
       data-testid="product-item-id-10009769326--image--img"/>
  <a href="/items/10009769326-nike-sneakers?referrer=catalog"
     data-testid="product-item-id-10009769326--overlay-link"
     title="Nike sneakers, Marke: Nike, Zustand: Sehr gut, Größe: 38.5, 14.00 €, 15.40 €"></a>
  <p data-testid="product-item-id-10009769326--price-text">14,00 €</p>
</div>
<div data-testid="product-item-id-10009769326--summary">duplicate nested</div>
<div data-testid="product-item-id-999">
  <a href="/items/999-other" data-testid="product-item-id-999--overlay-link"
     title="Other shoes, Marke: Adidas, 20.50 €"></a>
  <p data-testid="product-item-id-999--price-text">20,50 €</p>
</div>
"""


def test_parse_catalog_html_itembox():
    items = VintedParser.parse_catalog_html(SAMPLE, host="vinted.de", domain="de")
    assert len(items) == 2
    first = items[0]
    assert first["id"] == "10009769326"
    assert first["title"] == "Nike sneakers"
    assert first["url"] == "https://www.vinted.de/items/10009769326-nike-sneakers"
    assert first["price"]["amount"] == "14.00"
    assert first["price"]["currency_code"] == "EUR"
    assert "images1.vinted.net" in first["photo"]["url"]
    assert items[1]["title"] == "Other shoes"
    assert items[1]["price"]["amount"] == "20.50"


def test_parse_uk_price_with_pound_prefix():
    assert VintedParser._parse_price_amount("£14.00") == 14.0
    assert VintedParser._parse_price_amount("£ 12.50") == 12.5
    assert VintedParser._parse_price_amount("14.00 €") == 14.0
    label = "Nike Air, Brand: Nike, Size: 8, £25.00, £27.50"
    assert VintedParser._title_from_itembox_label(label) == "Nike Air"
    items = VintedParser.parse_catalog_html(
        """
        <div data-testid="product-item-id-42">
          <a href="/items/42-nike" data-testid="product-item-id-42--overlay-link"
             title="Nike Air, Brand: Nike, £25.00, £27.50"></a>
          <p data-testid="product-item-id-42--price-text">£25.00</p>
        </div>
        """,
        host="vinted.co.uk",
        domain="uk",
    )
    assert items[0]["price"]["amount"] == "25.00"
    assert items[0]["price"]["currency_code"] == "GBP"
    assert items[0]["title"] == "Nike Air"



def test_html_fallback_after_api_404(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    monkeypatch.setenv("VINTED_PLAYWRIGHT_CATALOG", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int, text: str = "", ctype: str = "text/html"):
            self.status_code = code
            self.text = text
            self.headers = {"Content-Type": ctype}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            raise ValueError("not json")

    class FakeSession:
        def __init__(self, *a, **k):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            hits.append(url)
            if url.rstrip("/").endswith("vinted.de"):
                return Resp(200, "<html>ok</html>")
            if "/api/" in url:
                return Resp(404, "<div>missing</div>", "application/json")
            if "/catalog" in url:
                return Resp(200, SAMPLE, "text/html")
            return Resp(500, "nope")

        def close(self):
            pass

    import vinted_parser

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession)
    p = VintedParser.__new__(VintedParser)
    p.session_ttl_seconds = 900
    p._sessions = {}
    p._bootstrapped_at = {"de": 0}
    p._blocked_until = {}
    p._block_streak = {}
    p._block_logged_until = {}
    p._domain_locks = {}
    p._last_catalog_html = {}
    p._session_proxy = {}
    monkeypatch.setattr(
        VintedParser, "_bootstrap_session", lambda self, domain, force=False: True
    )

    out = p._fetch_raw_sync(
        {"search_text": "nike", "per_page": 20, "order": "newest_first"}, "de"
    )
    assert len(out) == 2
    assert out[0]["id"] == "10009769326"
    assert any("/api/v2/catalog/items" in u for u in hits)
    assert any("/catalog?" in u for u in hits)
    assert p._blocked_until.get("de", 0) == 0
    assert out[0].get("_source") == "html_itembox"


def test_extract_embedded_catalog_items():
    html = """
    <html><script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"catalog":{"items":[
      {"id": 1, "title": "A", "url": "/items/1", "price": {"amount": "1.00", "currency_code": "EUR"},
       "user": {"id": 9, "feedback_count": 3}, "created_at_ts": 1700000000}
    ]}}}}
    </script></html>
    """
    items = VintedParser.extract_embedded_catalog_items(html)
    assert len(items) == 1
    assert items[0]["id"] == 1
    assert items[0]["user"]["feedback_count"] == 3


def test_parse_relative_listed_age():
    from vinted_parser import parse_relative_listed_age
    import time

    now = 1_700_000_000.0
    ts = parse_relative_listed_age("vor 3 Min.", now=now)
    assert ts == now - 180
    ts = parse_relative_listed_age("il y a 2 h", now=now)
    assert ts == now - 7200
    ts = parse_relative_listed_age("5 minutes ago", now=now)
    assert ts == now - 300
    ts = parse_relative_listed_age("Uploaded 2 min ago", now=now)
    assert ts == now - 120
    ts = parse_relative_listed_age("Hochgeladen vor 5 Min", now=now)
    assert ts == now - 300


def test_uploaded_from_item_details_html():
    import time

    from vinted_parser import VintedParser

    html = """
    <div class="details-list--details">
      <div><div><span>Brand</span><div><span>My Little Pony</span></div></div></div>
      <div><div><span>Condition</span><div><span>Very good</span></div></div></div>
      <div><div><span>Material</span><div><span>Cardboard</span></div></div></div>
      <div><div><span>Uploaded</span><div><span>2 min ago</span></div></div></div>
    </div>
    """
    patch = VintedParser._enrichment_from_item_html(html)
    assert "created_at_ts" in patch
    assert abs(patch["created_at_ts"] - (time.time() - 120)) < 5

    # Modern Vinted DE without "vor": Hochgeladen | 2 Min. and Hochgeladen | wenigen Sek.
    html_de_live = """
    <div data-testid="item-attributes-upload_date">
      <span>Hochgeladen</span><span>2 Min.</span>
    </div>
    """
    patch_de = VintedParser._enrichment_from_item_html(html_de_live)
    assert "created_at_ts" in patch_de
    assert abs(patch_de["created_at_ts"] - (time.time() - 120)) < 5

    html_de_few_sec = """
    <div data-testid="item-attributes-upload_date">
      <span>Hochgeladen</span><span>wenigen Sek.</span>
    </div>
    """
    patch_sec = VintedParser._enrichment_from_item_html(html_de_few_sec)
    assert "created_at_ts" in patch_sec
    assert abs(patch_sec["created_at_ts"] - time.time()) < 15


def test_is_api_shaped_raw():
    from vinted_parser import is_api_shaped_raw

    assert is_api_shaped_raw({"id": 1, "_source": "html_itembox", "title": "x"}) is False
    assert is_api_shaped_raw({"id": 1, "_source": "api", "title": "x"}) is True
    assert is_api_shaped_raw({"id": 1, "user": {"id": 2}, "title": "x"}) is True
    assert is_api_shaped_raw({"id": 1, "created_at_ts": 1, "title": "x"}) is True


def test_item_html_extracts_deep_nested_user_and_flight_and_dom():
    import json

    deep_html = """
    <html><script>
    {"item":{"id":111,"created_at_ts":1795000000,"price":{"amount":"10.00"},"user":{
      "id":777,"login":"deep_seller","feedback_count":1,"feedback_reputation":0.98,
      "photo":{"id":1,"thumbnails":[{"width":50},{"width":100}]},
      "verification":{"email":{"valid":true}}
    }}}
    </script></html>
    """
    patch = VintedParser._enrichment_from_item_html(deep_html)
    assert patch["created_at_ts"] == 1795000000.0
    assert patch["user"]["id"] == 777
    assert patch["user"]["feedback_count"] == 1
    assert patch["user"]["feedback_reputation"] == 0.98

    # Next.js Flight payload with escaped JSON
    flight_inner = json.dumps(
        {
            "item": {
                "id": 222,
                "created_at_ts": 1795000100,
                "user": {
                    "id": 888,
                    "login": "flight_seller",
                    "feedback_count": 5,
                    "feedback_reputation": 0.96,
                    "created_at": "2022-01-10T10:00:00Z",
                },
            }
        }
    )
    flight_html = f"<script>self.__next_f.push([1,{json.dumps(flight_inner)}])</script>"
    patch2 = VintedParser._enrichment_from_item_html(flight_html)
    assert patch2["user"]["id"] == 888
    assert patch2["user"]["feedback_count"] == 5
    assert "created_at" in patch2["user"]

    # DOM fallback when embedded JSON is absent
    dom_html = """
    <a href="/member/999-scam_acc">scam_acc</a>
    <div data-testid="seller-rating" aria-label="1.5 out of 5">1.5/5 (2 reviews)</div>
    """
    patch3 = VintedParser._enrichment_from_item_html(dom_html)
    assert patch3["user"]["id"] == 999
    assert patch3["user"]["login"] == "scam_acc"
    assert patch3["user"]["rating"] == 1.5
    assert patch3["user"]["feedback_count"] == 2


def test_fetch_detail_uses_seller_cache_and_member_age_fallback(monkeypatch, tmp_path):
    import asyncio
    import time
    from base import Item

    monkeypatch.setenv("VINTED_SELLER_CACHE_DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("VINTED_USER_LOOKUP_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("VINTED_REQUIRE_ACCOUNT_AGE", "1")
    monkeypatch.setenv("VINTED_MEMBER_HTML_LOOKUP", "1")
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int, text: str = "", json_data=None):
            self.status_code = code
            self.text = text
            self._json = json_data
            self.headers = {"Content-Type": "application/json" if json_data else "text/html"}

        def json(self):
            return self._json

    class FakeSession:
        headers = {}
        cookies = {}

        def get(self, url, **kwargs):
            hits.append(url)
            if "/api/v2/items/" in url:
                return Resp(404, "not found")
            if "/items/101" in url:
                return Resp(
                    200,
                    '<html><script>{"item":{"id":101,"created_at_ts":1795000000,"price":{"amount":"5"},'
                    '"user":{"id":555,"login":"young_scammer","feedback_count":10,"feedback_reputation":1.0}}}</script></html>',
                )
            if "/api/v2/users/555" in url:
                return Resp(404, "not found")
            if "/member/555" in url:
                return Resp(200, "<html><body><div>Mitglied seit Oktober 2026</div></body></html>")
            return Resp(404, "")

    p = VintedParser.__new__(VintedParser)
    p._sessions = {"de": FakeSession()}
    p._bootstrapped_at = {"de": time.monotonic()}
    p._blocked_until = {}
    p._block_streak = {}
    p._block_logged_until = {}
    p._domain_locks = {}
    p._session_proxy = {}
    monkeypatch.setattr(VintedParser, "_bootstrap_session", lambda self, d, force=False: True)

    item1 = Item(
        platform="vinted",
        item_id="101",
        title="MLP",
        price=5.0,
        currency="EUR",
        url="https://www.vinted.de/items/101-mlp",
        image_url="",
        seller_meta={"id": 555, "login": "young_scammer"},  # partial meta!
    )
    enriched1 = asyncio.run(p.fetch_detail(item1))
    assert enriched1.seller_meta["feedback_count"] == 10
    assert enriched1.seller_meta["account_created_ts"] > 1_750_000_000
    assert any("/member/555" in u for u in hits)

    # Second listing from the SAME seller (already has published_at_ts + user.id): 0 HTTP calls!
    hits.clear()
    item2 = Item(
        platform="vinted",
        item_id="102",
        title="MLP 2",
        price=6.0,
        currency="EUR",
        url="https://www.vinted.de/items/102-mlp",
        image_url="",
        published_at_ts=time.time() - 10,
        seller_meta={"id": 555},
    )
    enriched2 = asyncio.run(p.fetch_detail(item2))
    assert hits == []
    assert enriched2.seller_meta["feedback_count"] == 10
    assert "account_created_ts" in enriched2.seller_meta
