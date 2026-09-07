import asyncio
import logging
import time
from typing import List

import requests

from base import Item, Parser
from vinted_extractors import extract_field


logger = logging.getLogger(__name__)


class VintedParser(Parser):
    DOMAIN_HOSTS = {
        "de": "vinted.de",
        "fr": "vinted.fr",
        "uk": "vinted.co.uk",
        "us": "vinted.com",
    }
    DEFAULT_DOMAIN = "de"
    DEFAULT_429_COOLDOWN_SECONDS = 30.0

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
        self._sessions: dict[str, requests.Session] = {}
        self._bootstrapped_at: dict[str, float] = {}
        # per-домен "не бий цей хост до цього моменту" — виставляється при
        # 429, щоб усі watches, що діляться цим VintedParser і цим доменом,
        # переставали слати запити на час rate-limit, а не кожен окремо
        # ловив свій власний 429 на наступному ж тику.
        self._blocked_until: dict[str, float] = {}
        # прогріваємо дефолтний регіон одразу, як і раніше; інші — лениво при першому запиті
        self._bootstrap_session(self.DEFAULT_DOMAIN, force=True)

    def _host_for(self, domain: str) -> str:
        return self.DOMAIN_HOSTS.get(domain, self.DOMAIN_HOSTS[self.DEFAULT_DOMAIN])

    def _get_session(self, domain: str) -> requests.Session:
        session = self._sessions.get(domain)
        if session is None:
            session = requests.Session()
            session.headers.update(self.DEFAULT_HEADERS)
            self._sessions[domain] = session
        return session

    def _bootstrap_session(self, domain: str, force: bool = False) -> bool:
        now = time.monotonic()
        last = self._bootstrapped_at.get(domain, 0.0)
        if not force and now - last < self.session_ttl_seconds:
            return True

        session = self._get_session(domain)
        host = self._host_for(domain)
        try:
            response = session.get(
                f"https://www.{host}/",
                headers=self.BOOTSTRAP_HEADERS,
                timeout=20,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            logger.error("Vinted session bootstrap failed for %s: %s", host, exc)
            return False

        self._bootstrapped_at[domain] = now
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
        domain: str = DEFAULT_DOMAIN,
    ) -> List[Item]:
        params = self._params(keywords, price_min, price_max, catalog_ids)
        raw_items = await self.fetch_raw(
            keywords=keywords,
            price_min=price_min,
            price_max=price_max,
            catalog_ids=catalog_ids,
            domain=domain,
        )
        return self._parse_items({"items": raw_items})

    async def fetch_raw(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
        domain: str = DEFAULT_DOMAIN,
    ) -> list[dict]:
        params = self._params(keywords, price_min, price_max, catalog_ids)
        return await asyncio.to_thread(self._fetch_raw_sync, params, domain)

    def _fetch_raw_sync(
        self, params: dict[str, str | int | float], domain: str
    ) -> list[dict]:
        blocked_until = self._blocked_until.get(domain, 0.0)
        if time.monotonic() < blocked_until:
            logger.info(
                "Vinted %s still in 429 cooldown for %.1fs more, skipping poll",
                domain,
                blocked_until - time.monotonic(),
            )
            return []

        if not self._bootstrap_session(domain):
            return []

        session = self._get_session(domain)
        api_url = f"https://www.{self._host_for(domain)}/api/v2/catalog/items"

        response = session.get(api_url, params=params, timeout=20)

        if response.status_code == 429:
            self._apply_429_cooldown(domain, response)
            return []

        if response.status_code in (401, 403):
            logger.warning(
                "Vinted API returned %s; refreshing session once",
                response.status_code,
            )
            if not self._bootstrap_session(domain, force=True):
                return []
            response = session.get(api_url, params=params, timeout=20)

        if response.status_code == 429:
            self._apply_429_cooldown(domain, response)
            return []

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

        data = response.json()
        items = data.get("items", [])
        return items if isinstance(items, list) else []

    def _apply_429_cooldown(self, domain: str, response: requests.Response) -> None:
        wait = self.DEFAULT_429_COOLDOWN_SECONDS
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                wait = max(float(retry_after), 1.0)
            except ValueError:
                pass
        self._blocked_until[domain] = time.monotonic() + wait
        logger.warning(
            "Vinted API 429 for %s; cooling down for %.1fs (Retry-After=%r)",
            domain,
            wait,
            retry_after,
        )

    def _parse_items(self, data: dict) -> List[Item]:
        items: List[Item] = []
        for raw in data.get("items", []):
            item = self._parse_item(raw)
            if item is not None:
                items.append(item)
        return items

    @staticmethod
    def _best_photo_url(photo: dict) -> str:
        """Vinted віддає у 'photo' і середній 'url' (напр. f800 preset), і
        'full_size_url' — оригінал без обрізки розміру. Пріоритет — оригінал."""
        return photo.get("full_size_url") or photo.get("url", "")

    def _parse_item(self, raw: dict) -> Item | None:
        price_raw = extract_field(raw, "price")
        price_container = raw.get("price")
        currency = (
            price_container.get("currency_code", "")
            if isinstance(price_container, dict)
            else raw.get("currency", "")
        )
        if isinstance(price_raw, dict):
            amount = price_raw.get("amount", 0)
        else:
            amount = price_raw or 0

        try:
            price = float(amount)
        except (TypeError, ValueError):
            price = 0.0

        item_id = str(raw.get("id", ""))
        url = raw.get("url", "")
        image_url = extract_field(raw, "photo") or ""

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
        for session in self._sessions.values():
            session.close()