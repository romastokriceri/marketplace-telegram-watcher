"""Тонкий клієнт для XML-based eBay Trading API (GetItem / PlaceOffer / GetUser)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import httpx

logger = logging.getLogger(__name__)

TRADING_API_URL_PRODUCTION = "https://api.ebay.com/ws/api.dll"
TRADING_API_URL_SANDBOX = "https://api.sandbox.ebay.com/ws/api.dll"
TRADING_API_COMPATIBILITY_LEVEL = "1423"
NS = "urn:ebay:apis:eBLBaseComponents"

SITE_IDS_BY_MARKETPLACE = {
    "us": "0",
    "uk": "3",
    "de": "77",
    "fr": "71",
    "it": "101",
    "es": "186",
    "at": "16",
    "ch": "193",
    "pl": "212",
}
DEFAULT_SITE_ID = "77"

EBAY_HOST_BY_MARKETPLACE = {
    "de": "www.ebay.de",
    "uk": "www.ebay.co.uk",
    "us": "www.ebay.com",
    "fr": "www.ebay.fr",
    "it": "www.ebay.it",
    "es": "www.ebay.es",
    "at": "www.ebay.at",
    "ch": "www.ebay.ch",
    "pl": "www.ebay.pl",
}


class EbayTradingError(Exception):
    """Trading API повернув Ack=Failure або HTTP-помилку."""


@dataclass(frozen=True)
class ItemStatus:
    item_id: str
    title: str | None
    end_time: datetime  # UTC
    current_price: float | None
    currency: str | None
    bid_count: int
    listing_status: str  # Active / Completed / Ended …
    high_bidder_user_id: str | None = None
    minimum_to_bid: float | None = None


@dataclass(frozen=True)
class PlaceOfferResult:
    ack: str
    errors: list[str]
    high_bidder_user_id: str | None = None
    current_price: float | None = None


def resolve_site_id(marketplace: str | None) -> str:
    if not marketplace:
        return DEFAULT_SITE_ID
    site_id = SITE_IDS_BY_MARKETPLACE.get(marketplace.lower())
    if site_id is None:
        logger.warning(
            "Невідомий marketplace=%r для Trading API, використовую SiteID Німеччини (77)",
            marketplace,
        )
        return DEFAULT_SITE_ID
    return site_id


def auction_item_url(item_id: str, marketplace: str = "de") -> str:
    host = EBAY_HOST_BY_MARKETPLACE.get((marketplace or "de").lower(), "www.ebay.de")
    return f"https://{host}/itm/{item_id}"


def auction_pay_hint_url(item_id: str, marketplace: str = "de") -> str:
    """Після виграшу: сторінка лоту з Pay Now (повний Order API без buy.order недоступний)."""
    return auction_item_url(item_id, marketplace)


def bid_increment(price: float) -> float:
    """Типові кроки eBay (спрощено для EU/US)."""
    if price < 1:
        return 0.05
    if price < 5:
        return 0.20
    if price < 25:
        return 0.50
    if price < 100:
        return 1.00
    if price < 250:
        return 2.50
    if price < 500:
        return 5.00
    if price < 1000:
        return 10.00
    if price < 2500:
        return 25.00
    if price < 5000:
        return 50.00
    return 100.00


def compute_trend_bid(
    *,
    current_price: float | None,
    max_bid: float,
    bid_count: int = 0,
    minimum_to_bid: float | None = None,
) -> float | None:
    """Сума MaxBid для PlaceOffer: достатньо для тренду, не вище ліміту юзера.

    eBay proxy-bidding все одно підніме лише до потрібного рівня ≤ MaxBid.
    Якщо мінімум для ставки вже > max_bid — None (не стріляти).
    """
    if max_bid <= 0:
        return None
    floor = minimum_to_bid
    if floor is None and current_price is not None:
        # +1 крок зараз; при високій активності +2–3 кроки
        steps = 1
        if bid_count >= 10:
            steps = 3
        elif bid_count >= 4:
            steps = 2
        floor = current_price
        for _ in range(steps):
            floor = round(floor + bid_increment(floor), 2)
    if floor is None:
        return round(max_bid, 2)
    if floor > max_bid + 1e-9:
        return None
    # Ceiling = max_bid (proxy не переплатить). Не ставимо floor як MaxBid,
    # бо тоді при догоні програємо; MaxBid=ліміт юзера, eBay візьме мінімум.
    return round(max_bid, 2)


def _endpoint(environment: str) -> str:
    return TRADING_API_URL_SANDBOX if environment == "sandbox" else TRADING_API_URL_PRODUCTION


def _headers(call_name: str, iaf_token: str, site_id: str) -> dict:
    return {
        "X-EBAY-API-COMPATIBILITY-LEVEL": TRADING_API_COMPATIBILITY_LEVEL,
        "X-EBAY-API-CALL-NAME": call_name,
        "X-EBAY-API-SITEID": site_id,
        "X-EBAY-API-IAF-TOKEN": iaf_token,
        "Content-Type": "text/xml",
    }


def _parse_dt(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


def _extract_errors(root: ET.Element) -> list[str]:
    out = []
    for err in root.findall(f".//{{{NS}}}Errors"):
        msg = err.find(f"{{{NS}}}LongMessage")
        code = err.find(f"{{{NS}}}ErrorCode")
        if msg is not None and msg.text:
            out.append(f"[{code.text if code is not None else '?'}] {msg.text}")
    return out


async def get_my_ebay_user_id(
    iaf_token: str,
    environment: str = "production",
    marketplace: str = "de",
    timeout: float = 10.0,
) -> str | None:
    site_id = resolve_site_id(marketplace)
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<GetUserRequest xmlns="{NS}">
  <DetailLevel>ReturnSummary</DetailLevel>
</GetUserRequest>"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            _endpoint(environment),
            headers=_headers("GetUser", iaf_token, site_id),
            content=body.encode("utf-8"),
        )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)
    ack = root.find(f".//{{{NS}}}Ack")
    if ack is None or ack.text not in ("Success", "Warning"):
        logger.warning("GetUser failed: %s", _extract_errors(root))
        return None
    user_id = root.find(f".//{{{NS}}}User/{{{NS}}}UserID")
    return user_id.text if user_id is not None and user_id.text else None


async def get_item_status(
    item_id: str,
    iaf_token: str,
    environment: str = "production",
    marketplace: str = "de",
    timeout: float = 10.0,
) -> ItemStatus:
    site_id = resolve_site_id(marketplace)
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<GetItemRequest xmlns="{NS}">
  <ItemID>{item_id}</ItemID>
  <DetailLevel>ReturnAll</DetailLevel>
  <IncludeItemSpecifics>false</IncludeItemSpecifics>
</GetItemRequest>"""

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            _endpoint(environment),
            headers=_headers("GetItem", iaf_token, site_id),
            content=body.encode("utf-8"),
        )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)

    def find(path: str) -> ET.Element | None:
        return root.find(f".//{{{NS}}}{path}")

    ack = find("Ack")
    if ack is None or ack.text not in ("Success", "Warning"):
        raise EbayTradingError(_extract_errors(root) or "GetItem: unknown failure")

    item = find("Item")
    if item is None:
        raise EbayTradingError("GetItem: Item block missing in response")

    end_time_el = item.find(f"{{{NS}}}ListingDetails/{{{NS}}}EndTime")
    price_el = item.find(f"{{{NS}}}SellingStatus/{{{NS}}}CurrentPrice")
    bid_count_el = item.find(f"{{{NS}}}SellingStatus/{{{NS}}}BidCount")
    status_el = item.find(f"{{{NS}}}SellingStatus/{{{NS}}}ListingStatus")
    title_el = item.find(f"{{{NS}}}Title")
    high_el = item.find(f"{{{NS}}}SellingStatus/{{{NS}}}HighBidder/{{{NS}}}UserID")
    min_bid_el = item.find(f"{{{NS}}}SellingStatus/{{{NS}}}MinimumToBid")

    if end_time_el is None or end_time_el.text is None:
        raise EbayTradingError("GetItem: EndTime missing — is this really an auction?")

    return ItemStatus(
        item_id=item_id,
        title=title_el.text if title_el is not None else None,
        end_time=_parse_dt(end_time_el.text),
        current_price=float(price_el.text) if price_el is not None and price_el.text else None,
        currency=price_el.get("currencyID") if price_el is not None else None,
        bid_count=int(bid_count_el.text) if bid_count_el is not None and bid_count_el.text else 0,
        listing_status=status_el.text if status_el is not None else "Unknown",
        high_bidder_user_id=high_el.text if high_el is not None else None,
        minimum_to_bid=(
            float(min_bid_el.text) if min_bid_el is not None and min_bid_el.text else None
        ),
    )


async def place_bid(
    item_id: str,
    max_bid: float,
    currency: str,
    iaf_token: str,
    environment: str = "production",
    marketplace: str = "de",
    timeout: float = 8.0,
) -> PlaceOfferResult:
    """PlaceOffer Action=Bid — eBay proxy-ставка до max_bid."""
    site_id = resolve_site_id(marketplace)
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<PlaceOfferRequest xmlns="{NS}">
  <ItemID>{item_id}</ItemID>
  <Offer>
    <Action>Bid</Action>
    <MaxBid currencyID="{currency}">{max_bid:.2f}</MaxBid>
    <Quantity>1</Quantity>
  </Offer>
</PlaceOfferRequest>"""

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            _endpoint(environment),
            headers=_headers("PlaceOffer", iaf_token, site_id),
            content=body.encode("utf-8"),
        )
    resp.raise_for_status()
    root = ET.fromstring(resp.text)

    ack_el = root.find(f".//{{{NS}}}Ack")
    ack = ack_el.text if ack_el is not None else "Failure"
    errors = _extract_errors(root)
    if ack == "Failure":
        raise EbayTradingError("; ".join(errors) or "PlaceOffer: unknown failure")

    high = root.find(f".//{{{NS}}}HighBidder/{{{NS}}}UserID")
    price = root.find(f".//{{{NS}}}CurrentPrice")
    return PlaceOfferResult(
        ack=ack,
        errors=errors,
        high_bidder_user_id=high.text if high is not None else None,
        current_price=float(price.text) if price is not None and price.text else None,
    )
