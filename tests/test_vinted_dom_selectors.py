"""Tests for Vinted catalog/item seller DOM selectors & nightly self-healing."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from config import Config
import nightly_extractors
from seller_filters import should_skip_seller
import test_smoke
import vinted_dom_selectors as dom_sel
from vinted_parser import VintedParser


LIVE_LIKE_CATALOG_HTML = """
<div data-testid="grid-item">
  <div class="NoC3Da_new-item-box__container" data-testid="product-item-id-11009101131">
    <img src="https://images1.vinted.net/t/01/a.webp"
         data-testid="product-item-id-11009101131--image--img" alt="Nike Regenjacke" />
    <a href="/items/11009101131-nike-regenjacke?referrer=catalog"
       data-testid="product-item-id-11009101131--overlay-link"
       title="Nike Regenjacke, Marke: Nike, 10.00 €"></a>
    <p data-testid="product-item-id-11009101131--price-text">10,00 €</p>
  </div>
</div>
"""

LIVE_LIKE_ITEM_HTML = """
<html><body>
  <a href="/member/186039190">Zum Verkäufer</a>
  <div class="details-list--details">
    <div><span>Hochgeladen</span><span>vor 2 Min.</span></div>
  </div>
  <a class="web_ui__Cell__cell web_ui__Cell__default web_ui__Cell__link" href="/member/118793711">
    <span class="web_ui__Text__bold" data-testid="profile-username">marcenke</span>
    <div class="web_ui__Rating__rating web_ui__Rating__small" role="group"
         aria-label="Mitglied mit 4.6 von 5 Sternen bewertet">
      <div class="web_ui__Rating__star web_ui__Rating__full"></div>
      <div class="web_ui__Rating__label">
        <span class="web_ui__Text__caption">21</span>
      </div>
    </div>
  </a>
</body></html>
"""


def test_live_like_vinted_de_catalog_and_item_dom_selectors():
    cat_rows = {r.field: r for r in dom_sel.verify_catalog_html_selectors(LIVE_LIKE_CATALOG_HTML)}
    assert cat_rows["catalog_card"].ok is True
    assert cat_rows["catalog_card"].sample_value == 1
    assert cat_rows["catalog_link"].ok is True
    assert cat_rows["catalog_price"].sample_value == "10,00 €"
    assert cat_rows["catalog_image"].ok is True

    item_rows = {r.field: r for r in dom_sel.verify_item_seller_html_selectors(LIVE_LIKE_ITEM_HTML)}
    assert item_rows["item_seller_link"].ok is True
    assert item_rows["item_seller_username"].sample_value == "marcenke"
    assert item_rows["item_seller_rating"].sample_value == 4.6
    assert item_rows["item_seller_feedback_count"].sample_value == 21

    patch = VintedParser._enrichment_from_item_html(LIVE_LIKE_ITEM_HTML)
    user = patch["user"]
    # Must pick the real seller (118793711), NOT the earlier promo /member/186039190 link!
    assert user["id"] == 118793711
    assert user["login"] == "marcenke"
    assert user["rating"] == 4.6
    assert user["feedback_count"] == 21
    assert should_skip_seller("vinted", user) is False


def test_scammer_on_item_page_caught_without_extra_requests():
    scam_html = """
    <a class="web_ui__Cell__cell" href="/member/9990001">
      <span data-testid="profile-username">xjk9281a</span>
      <div class="web_ui__Rating__rating" role="group"
           aria-label="Mitglied mit 1.5 von 5 Sternen bewertet">
        <div class="web_ui__Rating__label"><span>1</span></div>
      </div>
    </a>
    """
    patch = VintedParser._enrichment_from_item_html(scam_html)
    assert should_skip_seller("vinted", patch["user"]) is True


def test_nightly_vinted_seller_dom_self_healing_and_approve(monkeypatch, tmp_path):
    monkeypatch.setenv("VINTED_DOM_SELECTORS_PATH", str(tmp_path / "dom_selectors.json"))
    # Isolate in-memory selector state
    monkeypatch.setitem(
        dom_sel.SELLER_SELECTORS,
        "item_seller_rating",
        ["[data-testid='broken-old-rating']"],
    )
    dom_sel.PENDING_VINTED_DOM_SELECTORS.clear()

    changed_html = """
    <a href="/member/777111">
      <span data-testid="profile-username">good_seller</span>
      <div data-testid="v2-seller-stars" aria-label="Mitglied mit 4.8 von 5 Sternen bewertet">
        <div class="web_ui__Rating__label"><span>15</span></div>
      </div>
    </a>
    """

    alerts: list[str] = []

    async def fake_send_alert(token, chat_id, text):
        alerts.append(text)
        return True

    monkeypatch.setattr(nightly_extractors, "send_alert", fake_send_alert)
    cfg = test_smoke.make_config(tmp_path)
    parser = VintedParser.__new__(VintedParser)

    res = asyncio.run(
        nightly_extractors.run_vinted_dom_seller_diagnostics(
            cfg,
            parser,
            item_htmls=[changed_html, changed_html],
            admin_chat_ids=["111"],
        )
    )
    assert res["item_seller_rating"] is False
    assert len(alerts) == 1
    assert "/approve_extractor " in alerts[0]

    pending_id = alerts[0].split("/approve_extractor ", 1)[1].strip()
    approved = dom_sel.approve_pending_dom_selector(pending_id)
    assert approved is not None
    assert "v2-seller-stars" in dom_sel.SELLER_SELECTORS["item_seller_rating"][0]

    # Now extraction immediately works with the approved selector & persisted file exists
    extracted = dom_sel.extract_item_seller_dom(changed_html)
    assert extracted["rating"] == 4.8
    assert (tmp_path / "dom_selectors.json").exists()
