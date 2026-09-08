import time
from typing import List

import httpx

from base import Item, Parser


class EbayParser(Parser):
    TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
    SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
    TOKEN_TTL_SECONDS = 2 * 60 * 60

    # Коротні коди домену (ті самі, що використовує VintedParser і watch
    # params, напр. domain=de) -> офіційний eBay marketplace ID для заголовка
    # X-EBAY-C-MARKETPLACE-ID. Без цього заголовка Browse API мовчки шукає
    # лише на EBAY_US, незалежно від того, який marketplace просив юзер.
    MARKETPLACE_IDS = {
        "de": "EBAY_DE",
        "us": "EBAY_US",
        "gb": "EBAY_GB",
        "fr": "EBAY_FR",
        "it": "EBAY_IT",
        "es": "EBAY_ES",
        "at": "EBAY_AT",
        "ch": "EBAY_CH",
    }

    def __init__(self, client_id: str, client_secret: str, marketplace: str = "de"):
        self.app_id = client_id
        self.app_secret = client_secret
        self.marketplace_id = self.MARKETPLACE_IDS.get(marketplace.lower(), "EBAY_DE")
        self._access_token: str | None = None
        self._token_expires_at = 0.0

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        now = time.monotonic()
        if self._access_token and now < self._token_expires_at:
            return self._access_token

        response = await client.post(
            self.TOKEN_URL,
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

    async def fetch(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        category_ids: str | None = None,
    ) -> List[Item]:
        params = {
            "q": " ".join(keywords),
            "limit": "20",
            # Без цього eBay сортує за "Best Match" (релевантність), а не за
            # часом публікації — свіжі лоти могли не потрапляти в перші 20
            # результатів, доки не наберуть активність. newlyListed = найновіші
            # спершу, саме те, що треба для watcher-а нових оголошень.
            "sort": "newlyListed",
        }
        filters: list[str] = ["buyingOptions:{FIXED_PRICE|AUCTION}"]
        # Без цього filter eBay за замовчуванням повертає лише Buy It Now
        # (FIXED_PRICE) лоти — чисті аукціони мовчки випадали з видачі.
        if price_min is not None or price_max is not None:
            lower = "" if price_min is None else str(price_min)
            upper = "" if price_max is None else str(price_max)
            filters.append(f"price:[{lower}..{upper}]")
        if filters:
            params["filter"] = ",".join(filters)
        if category_ids:
            params["category_ids"] = category_ids

        async with httpx.AsyncClient(timeout=20) as client:
            token = await self._get_access_token(client)
            response = await client.get(
                self.SEARCH_URL,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-EBAY-C-MARKETPLACE-ID": self.marketplace_id,
                },
            )
            response.raise_for_status()
            data = response.json()

        raw_items = data.get("itemSummaries", [])
        items: List[Item] = []
        for raw in raw_items:
            price_raw = raw.get("price", {})
            try:
                price = float(price_raw.get("value", 0))
            except (TypeError, ValueError):
                price = 0.0

            item_id = raw.get("itemId", "")
            title = raw.get("title", "")
            url = raw.get("itemWebUrl", "")
            image = raw.get("image") or {}
            image_url = image.get("imageUrl", "")
            currency = price_raw.get("currency", "")

            if not item_id or not url:
                continue
            items.append(
                Item(
                    platform="ebay",
                    item_id=str(item_id),
                    title=title,
                    price=price,
                    currency=currency,
                    url=url,
                    image_url=image_url,
                )
            )
        return items
