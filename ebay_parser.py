import logging
import re
import time
from typing import List

import httpx

from base import Item, Parser

logger = logging.getLogger(__name__)

# eBay CDN кодує розмір зображення прямо в URL (напр. /s-l500.jpg —
# 500px по довшій стороні). Browse API у item_summary/search віддає
# урізаний пресет; підміняємо число на максимально доступний (1600px)
# без зайвого HTTP-запиту.
_EBAY_SIZE_RE = re.compile(r"/s-l\d+\.")
_EBAY_LARGE_SIZE = "/s-l1600."
# Browse API itemId часто "v1|267790049515|0" — Trading/PlaceOffer і Telegram
# callback потребують legacy numeric id.


def normalize_ebay_item_id(raw: str | None) -> str | None:
    """v1|123456789012|0 → 123456789012; вже цифри — як є; URL /itm/… — теж."""
    if not raw:
        return None
    text = str(raw).strip()
    if text.isdigit() and 9 <= len(text) <= 15:
        return text
    if "|" in text:
        for part in text.split("|"):
            if part.isdigit() and 9 <= len(part) <= 15:
                return part
    m = re.search(r"/itm/(?:[^/?]+/)?(\d{9,15})", text)
    return m.group(1) if m else None


def _money_amount(raw: object) -> tuple[float | None, str]:
    if not isinstance(raw, dict):
        return None, ""
    try:
        return float(raw.get("value", 0)), str(raw.get("currency") or "")
    except (TypeError, ValueError):
        return None, ""


def _parse_ebay_end_ts(raw: object) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def suggest_auction_max_bids(
    *,
    current_price: float | None,
    minimum_to_bid: float | None,
    currency: str = "EUR",
) -> list[float]:
    """Кілька розумних макс.лімітів з урахуванням кроку ставки."""
    from ebay_trading import bid_increment

    floor = minimum_to_bid
    if floor is None and current_price is not None:
        floor = round(current_price + bid_increment(current_price), 2)
    if floor is None or floor <= 0:
        return []
    step = bid_increment(floor)
    candidates = [
        round(floor, 2),
        round(floor + step, 2),
        round(floor + 2 * step, 2),
        round(floor + 5 * step, 2),
    ]
    # «круглі» суми трохи вище мінімуму
    for nice in (10, 20, 25, 50, 75, 100, 150, 200, 250, 500, 1000):
        if nice >= floor:
            candidates.append(float(nice))
            break
    out: list[float] = []
    seen: set[float] = set()
    for v in candidates:
        if v < floor - 1e-9:
            continue
        key = round(v, 2)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= 4:
            break
    return out


def _upsize_ebay_image(url: str) -> str:
    if not url:
        return url
    return _EBAY_SIZE_RE.sub(_EBAY_LARGE_SIZE, url)


class EbayParser(Parser):
    # Той самий підхід, що і в ebay_oauth.py: production/sandbox мають РІЗНІ
    # хости API. Раніше тут були захардкожені production-хости, через що
    # пошук завжди йшов у прод незалежно від EBAY_ENVIRONMENT у .env.
    API_HOSTS = {
        "production": "api.ebay.com",
        "sandbox": "api.sandbox.ebay.com",
    }
    DEFAULT_ENVIRONMENT = "production"

    TOKEN_TTL_SECONDS = 2 * 60 * 60

    # короткі коди з telegram_bot.EBAY_HOST_TO_MARKET -> офіційний eBay marketplace id
    MARKETPLACE_IDS = {
        "de": "EBAY_DE",
        "uk": "EBAY_GB",
        "fr": "EBAY_FR",
        "us": "EBAY_US",
        "es": "EBAY_ES",
        "it": "EBAY_IT",
        "pl": "EBAY_PL",
    }
    DEFAULT_MARKETPLACE_ID = "EBAY_US"

    # для fallback-побудови прямого посилання на товар, якщо itemWebUrl
    # від API виявився невалідним (без /itm/{id} у шляху)
    MARKETPLACE_WEB_DOMAINS = {
        "EBAY_DE": "www.ebay.de",
        "EBAY_GB": "www.ebay.co.uk",
        "EBAY_FR": "www.ebay.fr",
        "EBAY_US": "www.ebay.com",
        "EBAY_ES": "www.ebay.es",
        "EBAY_IT": "www.ebay.it",
        "EBAY_PL": "www.ebay.pl",
    }

    # 10.09.2026: без явного sort Browse API повертає Best Match — той самий
    # топ-20/50 по релевантності майже не змінюється між циклами поллінгу,
    # тож Dedupe відкидає майже все як "вже бачене" і нових оголошень
    # практично не з'являється (звідси "4 в годину" замість очікуваних
    # десятків). newlyListed сортує за часом виставлення лоту — саме це
    # потрібно для watcher'а нових оголошень, а не для одноразового пошуку.
    DEFAULT_SORT = "newlyListed"
    DEFAULT_LIMIT = "50"

    def __init__(self, app_id: str, app_secret: str, environment: str | None = None):
        self.app_id = app_id
        self.app_secret = app_secret
        self.environment = environment or self.DEFAULT_ENVIRONMENT
        if self.environment not in self.API_HOSTS:
            logger.warning(
                "Невідомий EBAY_ENVIRONMENT=%r, використовую %r",
                self.environment,
                self.DEFAULT_ENVIRONMENT,
            )
            self.environment = self.DEFAULT_ENVIRONMENT
        self._access_token: str | None = None
        self._token_expires_at = 0.0

    @property
    def _api_host(self) -> str:
        return self.API_HOSTS[self.environment]

    @property
    def token_url(self) -> str:
        return f"https://{self._api_host}/identity/v1/oauth2/token"

    @property
    def search_url(self) -> str:
        return f"https://{self._api_host}/buy/browse/v1/item_summary/search"

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at:
            return self._access_token

        response = await client.post(
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
            auth=(self.app_id, self.app_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        response.raise_for_status()
        payload = response.json()
        self._access_token = payload["access_token"]
        expires_in = int(payload.get("expires_in", self.TOKEN_TTL_SECONDS))
        self._token_expires_at = now + min(expires_in, self.TOKEN_TTL_SECONDS) - 60
        return self._access_token

    def _resolve_item_url(self, item_id: str, item_web_url: str, marketplace_id: str) -> str | None:
        """Перевіряє, що itemWebUrl від API дійсно веде на конкретний товар
        (містить /itm/ і сам item_id у шляху). Якщо ні — будує пряме
        посилання самостійно з item_id. Якщо і це неможливо — повертає None,
        і item пропускається, а не постується з биттю кнопкою."""
        if item_web_url and "/itm/" in item_web_url:
            return item_web_url

        if item_web_url:
            logger.warning(
                "eBay itemWebUrl looks invalid for item_id=%s marketplace=%s: %r — building fallback",
                item_id,
                marketplace_id,
                item_web_url,
            )

        if not item_id:
            return None

        # item_id з Browse API часто у форматі "v1|123456789|0" — для URL
        # достатньо legacy numeric id.
        legacy_id = normalize_ebay_item_id(item_id)
        if not legacy_id:
            return None

        domain = self.MARKETPLACE_WEB_DOMAINS.get(marketplace_id, "www.ebay.com")
        return f"https://{domain}/itm/{legacy_id}"

    @staticmethod
    def _resolve_listing_type(raw: dict) -> str:
        """buyingOptions від Browse API — список, напр. ["AUCTION"],
        ["FIXED_PRICE"], або ["AUCTION", "FIXED_PRICE"] (лот з Buy It Now
        поряд з аукціоном — CLASSIFIED_AD теж технічно можливий, але для
        DE/UK/FR/US не зустрічається). Якщо AUCTION присутній у списку
        взагалі — вважаємо лот аукціоном: саме ставки на нього потребують
        окремої, швидшої уваги власника (див. scheduler._post_destination),
        незалежно від того, чи є там ще й Buy It Now."""
        buying_options = raw.get("buyingOptions") or []
        return "AUCTION" if "AUCTION" in buying_options else "FIXED_PRICE"

    async def fetch(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        category_ids: str | None = None,
        marketplace: str | None = None,
    ) -> List[Item]:
        params = {
            "q": " ".join(keywords),
            "limit": self.DEFAULT_LIMIT,
            "sort": self.DEFAULT_SORT,
        }
        filters: list[str] = []
        if price_min is not None or price_max is not None:
            lower = "" if price_min is None else str(price_min)
            upper = "" if price_max is None else str(price_max)
            filters.append(f"price:[{lower}..{upper}]")
        if filters:
            params["filter"] = ",".join(filters)
        if category_ids:
            params["category_ids"] = category_ids

        marketplace_id = self.MARKETPLACE_IDS.get(
            (marketplace or "").lower(), self.DEFAULT_MARKETPLACE_ID
        )

        async with httpx.AsyncClient(timeout=20) as client:
            token = await self._get_access_token(client)
            response = await client.get(
                self.search_url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-EBAY-C-MARKETPLACE-ID": marketplace_id,
                },
            )
            if response.status_code == 401:
                logger.error("eBay search 401 body: %s", response.text)
                # токен міг бути валідним по формі, але без прав на цей продукт —
                # скидаємо кеш, щоб наступний цикл не товк той самий токен
                self._access_token = None
                self._token_expires_at = 0.0

            if response.status_code == 429:
                logger.warning(
                    "eBay search 429 (денна квота вичерпана) для q=%r; "
                    "пропускаю цикл. Reset=%s Remaining=%s",
                    params["q"],
                    response.headers.get("X-RateLimit-Reset"),
                    response.headers.get("X-RateLimit-Remaining"),
                )
                return []

            response.raise_for_status()
            data = response.json()

        raw_items = data.get("itemSummaries", [])
        logger.info(
            "eBay search q=%r marketplace=%s sort=%s -> %d itemSummaries, total=%s",
            params["q"],
            marketplace_id,
            params["sort"],
            len(raw_items),
            data.get("total"),
        )
        items: List[Item] = []
        skipped_bad_url = 0
        auction_count = 0
        for raw in raw_items:
            listing_type = self._resolve_listing_type(raw)
            if listing_type == "AUCTION":
                auction_count += 1
                bid_price, bid_cur = _money_amount(raw.get("currentBidPrice"))
                list_price, list_cur = _money_amount(raw.get("price"))
                price = bid_price if bid_price is not None else (list_price or 0.0)
                currency = bid_cur or list_cur or ""
                bin_price, _bin_cur = _money_amount(raw.get("buyItNowPrice"))
                try:
                    bid_count = int(raw.get("bidCount") or 0)
                except (TypeError, ValueError):
                    bid_count = 0
                from ebay_trading import bid_increment

                if price > 0:
                    if bid_count <= 0:
                        minimum_to_bid = round(price, 2)
                    else:
                        minimum_to_bid = round(price + bid_increment(price), 2)
                else:
                    minimum_to_bid = None
                auction_end_ts = _parse_ebay_end_ts(raw.get("itemEndDate"))
            else:
                price_raw = raw.get("price", {})
                try:
                    price = float(price_raw.get("value", 0))
                except (TypeError, ValueError):
                    price = 0.0
                currency = str(price_raw.get("currency") or "")
                bin_price = None
                bid_count = None
                minimum_to_bid = None
                auction_end_ts = None

            raw_id = raw.get("legacyItemId") or raw.get("itemId", "")
            item_id = normalize_ebay_item_id(raw_id) or ""
            title = raw.get("title", "")
            image = raw.get("image") or {}
            image_url = _upsize_ebay_image(image.get("imageUrl", ""))

            if not item_id:
                continue

            url = self._resolve_item_url(
                str(raw.get("itemId") or item_id),
                raw.get("itemWebUrl", ""),
                marketplace_id,
            )
            if not url:
                skipped_bad_url += 1
                continue

            items.append(
                Item(
                    platform="ebay",
                    item_id=item_id,
                    title=title,
                    price=price,
                    currency=currency,
                    url=url,
                    image_url=image_url,
                    listing_type=listing_type,
                    bid_count=bid_count,
                    buy_it_now_price=bin_price,
                    minimum_to_bid=minimum_to_bid,
                    auction_end_ts=auction_end_ts,
                )
            )

        if skipped_bad_url:
            logger.warning("eBay: skipped %s items with unresolvable item url", skipped_bad_url)
        if auction_count:
            logger.info("eBay: %d/%d items in this batch are AUCTION listings", auction_count, len(items))

        return items
