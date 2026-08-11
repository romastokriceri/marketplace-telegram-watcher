import asyncio
import logging
import time
from typing import List

import requests

from base import Item, Parser


logger = logging.getLogger(__name__)


class VintedParser(Parser):
    HOME_URL = "https://www.vinted.de/"
    API_URL = "https://www.vinted.de/api/v2/catalog/items"

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://www.vinted.de/",
    }
    BOOTSTRAP_HEADERS = {
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        )
    }

    def __init__(
        self,
        session_ttl_minutes: int = 15,
    ):
        self.session_ttl_seconds = max(session_ttl_minutes, 1) * 60
        self.session = requests.Session()
        self.session.headers.update(self.DEFAULT_HEADERS)
        self._bootstrapped_at = 0.0
        self._bootstrap_session(force=True)

    def _bootstrap_session(self, force: bool = False) -> bool:
        now = time.monotonic()
        if not force and now - self._bootstrapped_at < self.session_ttl_seconds:
            return True

        try:
            response = self.session.get(
                self.HOME_URL,
                headers=self.BOOTSTRAP_HEADERS,
                timeout=20,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Vinted session bootstrap failed: %s", exc)
            return False

        self._bootstrapped_at = now
        return True

    def _params(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
    ) -> dict[str, str | int | float]:
        params: dict[str, str | int | float] = {
            "per_page": 20,
            "order": "newest_first",
        }
        if keywords:
            params["search_text"] = " ".join(keywords)
        if price_min is not None:
            params["price_from"] = price_min
        if price_max is not None:
            params["price_to"] = price_max
        if catalog_ids:
            params["catalog_ids"] = catalog_ids
        return params

    async def fetch(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
    ) -> List[Item]:
        params = self._params(keywords, price_min, price_max, catalog_ids)
        return await asyncio.to_thread(self._fetch_sync, params)

    def _fetch_sync(self, params: dict[str, str | int | float]) -> List[Item]:
        if not self._bootstrap_session():
            return []

        response = self.session.get(self.API_URL, params=params, timeout=20)
        if response.status_code in (401, 403):
            logger.warning(
                "Vinted API returned %s; refreshing session once",
                response.status_code,
            )
            if not self._bootstrap_session(force=True):
                return []
            response = self.session.get(self.API_URL, params=params, timeout=20)

        if response.status_code in (401, 403):
            logger.error(
                "Vinted API still returned %s after bootstrap retry; skipping cycle",
                response.status_code,
            )
            return []

        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Vinted API request failed: %s", exc)
            return []

        return self._parse_items(response.json())

    def _parse_items(self, data: dict) -> List[Item]:
        items: List[Item] = []
        for raw in data.get("items", []):
            item = self._parse_item(raw)
            if item is not None:
                items.append(item)
        return items

    def _parse_item(self, raw: dict) -> Item | None:
        price_raw = raw.get("price")
        if isinstance(price_raw, dict):
            amount = price_raw.get("amount", 0)
            currency = price_raw.get("currency_code", "")
        else:
            amount = price_raw or 0
            currency = raw.get("currency", "")

        try:
            price = float(amount)
        except (TypeError, ValueError):
            price = 0.0

        item_id = str(raw.get("id", ""))
        url = raw.get("url", "")
        image_url = ""
        photo = raw.get("photo")
        if isinstance(photo, dict):
            image_url = photo.get("url", "")
        elif raw.get("photos") and isinstance(raw["photos"][0], dict):
            image_url = raw["photos"][0].get("url", "")

        if not item_id or not url:
            return None

        return Item(
            platform="vinted",
            item_id=item_id,
            title=raw.get("title", ""),
            price=price,
            currency=currency,
            url=url,
            image_url=image_url,
        )

    async def aclose(self) -> None:
        self.session.close()
