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
