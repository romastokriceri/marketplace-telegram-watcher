"""Unit/sandbox-shaped tests for Trading API + sniper fire path.

Real eBay sandbox is flaky (test listings, auction timings). These tests mock
HTTP against the sandbox URL and exercise XML parse / SiteID / PlaceOffer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
import respx
from httpx import Response

from ebay_trading import (
    EbayTradingError,
    NS,
    TRADING_API_URL_SANDBOX,
    get_item_status,
    place_bid,
    resolve_site_id,
)


def _getitem_xml(
    *,
    ack: str = "Success",
    end: str = "2026-09-12T18:30:00.000Z",
    price: str = "42.50",
    currency: str = "EUR",
    status: str = "Active",
    title: str = "Test Auction",
    bids: str = "3",
) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<GetItemResponse xmlns="{NS}">
  <Ack>{ack}</Ack>
  <Item>
    <Title>{title}</Title>
    <ListingDetails><EndTime>{end}</EndTime></ListingDetails>
    <SellingStatus>
      <CurrentPrice currencyID="{currency}">{price}</CurrentPrice>
      <BidCount>{bids}</BidCount>
      <ListingStatus>{status}</ListingStatus>
    </SellingStatus>
  </Item>
</GetItemResponse>"""


def _placeoffer_xml(ack: str = "Success", err: str | None = None) -> str:
    errors = ""
    if err:
        errors = f"""
  <Errors>
    <ErrorCode>123</ErrorCode>
    <LongMessage>{err}</LongMessage>
  </Errors>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PlaceOfferResponse xmlns="{NS}">
  <Ack>{ack}</Ack>{errors}
</PlaceOfferResponse>"""


def test_resolve_site_id():
    assert resolve_site_id("de") == "77"
    assert resolve_site_id("uk") == "3"
    assert resolve_site_id("us") == "0"
    assert resolve_site_id(None) == "77"
    assert resolve_site_id("unknown-xx") == "77"


@pytest.mark.asyncio
@respx.mock
async def test_get_item_status_sandbox_success():
    route = respx.post(TRADING_API_URL_SANDBOX).mock(
        return_value=Response(200, text=_getitem_xml())
    )
    status = await get_item_status(
        "123456789012",
        iaf_token="tok",
        environment="sandbox",
        marketplace="de",
    )
    assert route.called
    assert status.listing_status == "Active"
    assert status.current_price == 42.50
    assert status.currency == "EUR"
    assert status.bid_count == 3
    assert status.end_time == datetime(2026, 9, 12, 18, 30, tzinfo=timezone.utc)
    req = route.calls.last.request
    assert req.headers["X-EBAY-API-CALL-NAME"] == "GetItem"
    assert req.headers["X-EBAY-API-SITEID"] == "77"
    assert req.headers["X-EBAY-API-IAF-TOKEN"] == "tok"


@pytest.mark.asyncio
@respx.mock
async def test_get_item_status_uses_uk_site_id():
    respx.post(TRADING_API_URL_SANDBOX).mock(
        return_value=Response(200, text=_getitem_xml())
    )
    await get_item_status("1", "tok", environment="sandbox", marketplace="uk")
    assert respx.calls.last.request.headers["X-EBAY-API-SITEID"] == "3"


@pytest.mark.asyncio
@respx.mock
async def test_get_item_status_failure_raises():
    respx.post(TRADING_API_URL_SANDBOX).mock(
        return_value=Response(
            200,
            text=_getitem_xml(ack="Failure").replace(
                "</GetItemResponse>",
                "<Errors><ErrorCode>1</ErrorCode>"
                "<LongMessage>bad</LongMessage></Errors></GetItemResponse>",
            ),
        )
    )
    with pytest.raises(EbayTradingError):
        await get_item_status("1", "tok", environment="sandbox")


@pytest.mark.asyncio
@respx.mock
async def test_place_bid_sandbox_success():
    route = respx.post(TRADING_API_URL_SANDBOX).mock(
        return_value=Response(200, text=_placeoffer_xml("Success"))
    )
    result = await place_bid(
        item_id="123",
        max_bid=99.9,
        currency="EUR",
        iaf_token="tok",
        environment="sandbox",
        marketplace="fr",
    )
    assert result.ack == "Success"
    assert route.called
    body = route.calls.last.request.content.decode()
    assert "<Action>Bid</Action>" in body
    assert 'currencyID="EUR">99.90</MaxBid>' in body
    assert route.calls.last.request.headers["X-EBAY-API-SITEID"] == "71"


@pytest.mark.asyncio
@respx.mock
async def test_place_bid_failure_raises():
    respx.post(TRADING_API_URL_SANDBOX).mock(
        return_value=Response(200, text=_placeoffer_xml("Failure", err="too low"))
    )
    with pytest.raises(EbayTradingError, match="too low"):
        await place_bid("1", 1.0, "EUR", "tok", environment="sandbox")


@pytest.mark.asyncio
async def test_sniper_fire_marks_fired(tmp_path):
    import snipes_db
    from datetime import datetime, timezone
    from ebay_sniper import _fire_trend_bid
    from ebay_trading import ItemStatus, PlaceOfferResult
    from types import SimpleNamespace

    db = str(tmp_path / "snipes.db")
    snipes_db.init_db(db)
    sid = snipes_db.create_snipe(
        owner_chat_id=7,
        item_id="999",
        title="t",
        max_bid=10.0,
        currency="EUR",
        item_end_time="2026-09-12T20:00:00+00:00",
        fire_offset_ms=3000,
        marketplace="de",
        db_path=db,
    )
    snipe = snipes_db.get_snipe(sid, db)
    config = SimpleNamespace(
        snipes_db_path=db,
        stats_db_path=str(tmp_path / "stats.db"),
        telegram_bot_token="t",
        owner_chat_id=1,
        ebay_environment="sandbox",
    )
    status = ItemStatus(
        item_id="999",
        title="t",
        end_time=datetime(2026, 9, 12, 20, 0, tzinfo=timezone.utc),
        current_price=5.0,
        currency="EUR",
        bid_count=2,
        listing_status="Active",
    )

    with (
        patch("ebay_sniper.ensure_fresh_token", AsyncMock(return_value="tok")),
        patch("ebay_sniper.get_item_status", AsyncMock(return_value=status)),
        patch(
            "ebay_sniper.place_bid",
            AsyncMock(return_value=PlaceOfferResult(ack="Success", errors=[])),
        ),
        patch("ebay_sniper._resolve_outcome", AsyncMock()),
        patch("ebay_sniper._notify_owner_and_admin", AsyncMock()),
        patch("ebay_sniper.stats.record_snipe_outcome_async", AsyncMock()),
        patch("ebay_sniper.asyncio.sleep", AsyncMock()),
    ):
        await _fire_trend_bid(snipe, config)

    assert snipes_db.get_snipe(sid, db).status == snipes_db.STATUS_FIRED


@pytest.mark.asyncio
async def test_sniper_fire_no_token_fails(tmp_path):
    import snipes_db
    from ebay_sniper import _fire_trend_bid
    from types import SimpleNamespace

    db = str(tmp_path / "snipes.db")
    snipes_db.init_db(db)
    sid = snipes_db.create_snipe(
        owner_chat_id=7,
        item_id="999",
        title="t",
        max_bid=10.0,
        currency="EUR",
        item_end_time="2026-09-12T20:00:00+00:00",
        fire_offset_ms=3000,
        marketplace="de",
        db_path=db,
    )
    config = SimpleNamespace(
        snipes_db_path=db,
        stats_db_path=str(tmp_path / "stats.db"),
        telegram_bot_token="t",
        owner_chat_id=1,
        ebay_environment="sandbox",
    )
    with (
        patch("ebay_sniper.ensure_fresh_token", AsyncMock(return_value=None)),
        patch("ebay_sniper._notify_owner_and_admin", AsyncMock()),
        patch("ebay_sniper.stats.record_snipe_outcome_async", AsyncMock()),
    ):
        await _fire_trend_bid(snipes_db.get_snipe(sid, db), config)
    assert snipes_db.get_snipe(sid, db).status == snipes_db.STATUS_FAILED
