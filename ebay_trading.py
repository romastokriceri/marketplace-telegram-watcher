"""
Тонкий клієнт для XML-based eBay Trading API.

Використовується сніпером (ebay_sniper.py) і командою /snipe в telegram_bot.py
для двох викликів:
    - GetItemStatus  — дізнатись item_end_time / поточну ціну лота
    - PlaceOffer     — власне зробити ставку (Action=Bid, Offer.MaxBid=...)

Авторизація — через X-EBAY-API-IAF-TOKEN (OAuth user access token, той самий,
що зберігається в accounts_db для платформи "ebay"), а не через застарілий
eBayAuthToken у тілі запиту.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import httpx

logger = logging.getLogger(__name__)

TRADING_API_URL_PRODUCTION = "https://api.ebay.com/ws/api.dll"
TRADING_API_URL_SANDBOX = "https://api.sandbox.ebay.com/ws/api.dll"

# Актуальна версія Trading API станом на впровадження — за потреби підняти,
# звірившись з https://developer.ebay.com/api-docs/user-guides/static/trading-user-guide/version.html
TRADING_API_COMPATIBILITY_LEVEL = "1423"

NS = "urn:ebay:apis:eBLBaseComponents"

# Ті самі короткі коди маркетплейсу, що й у ebay_parser.MARKETPLACE_IDS
# (de/uk/fr/us/...), перетворені на числовий Trading API SiteID. Без цього
# GetItemStatus/PlaceOffer завжди йшли на SiteID Німеччини (77), незалежно
# від того, на якому реальному маркетплейсі виставлений лот — офіційні
# значення звірені з developer.ebay.com/DevZone/XML/docs/Reference/ebay/types/SiteCodeType.html
SITE_IDS_BY_MARKETPLACE = {
    "us": "0",
    "uk": "3",
    "de": "77",
    "fr": "71",
    "it": "101",
    "es": "186",
    "at": "16",
    "ch": "193",
}
DEFAULT_SITE_ID = "77"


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
    listing_status: str  # напр. "Active", "Completed"


@dataclass(frozen=True)
class PlaceOfferResult:
    ack: str  # "Success" | "Warning" | "Failure"
    errors: list[str]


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
    # eBay віддає ISO8601 з "Z" — datetime.fromisoformat не любить "Z" до 3.11
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


async def get_item_status(
    item_id: str,
    iaf_token: str,
    environment: str = "production",
    marketplace: str = "de",
    timeout: float = 10.0,
) -> ItemStatus:
    """GetItemStatus — легкий виклик, щоб дізнатись час завершення й поточну ціну.
    Не потребує прав продавця; працює і для чужих лотів."""
    site_id = resolve_site_id(marketplace)
    body = f"""<?xml version="1.0" encoding="utf-8"?>
<GetItemRequest xmlns="{NS}">
  <ItemID>{item_id}</ItemID>
  <DetailLevel>ReturnAll</DetailLevel>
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
    """PlaceOffer з Action=Bid — eBay сам виконує проксі-ставку до max_bid.
    Короткий timeout навмисно: в момент пострілу довге очікування шкідливіше
    за помилку, яку можна retry-нути ще раз до кінця аукціону."""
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

    return PlaceOfferResult(ack=ack, errors=errors)


def _extract_errors(root: ET.Element) -> list[str]:
    out = []
    for err in root.findall(f".//{{{NS}}}Errors"):
        msg = err.find(f"{{{NS}}}LongMessage")
        code = err.find(f"{{{NS}}}ErrorCode")
        if msg is not None and msg.text:
            out.append(f"[{code.text if code is not None else '?'}] {msg.text}")
    return out
