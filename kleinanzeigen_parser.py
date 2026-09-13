import asyncio
import logging
import re
import time
from typing import List
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

import kleinanzeigen_extractors as ka_extractors
from base import Item, Parser

logger = logging.getLogger(__name__)

BASE_URL = "https://www.kleinanzeigen.de"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

CATEGORY_BAD = re.compile(
    r"wg-zimmer|gewerbeimmobilien|garagen|stellpl[aä]tze|"
    r"h[aä]user\s*zum\s*(kauf|mieten)|grundst[uü]cke|ferienwohnung",
    re.IGNORECASE,
)

PETS_KEYWORDS = re.compile(
    r"haustiere?\s*(erlaubt|willkommen|ok|nach\s*absprache)|"
    r"pets?\s*(allowed|welcome|ok)|"
    r"tiere?\s*(erlaubt|willkommen|ok|nach\s*absprache)|"
    r"tierfreundlich",
    re.IGNORECASE,
)
PETS_FORBIDDEN = re.compile(
    r"keine?\s*haustiere?|no\s*pets?|tiere?\s*(nicht\s*erlaubt|verboten)",
    re.IGNORECASE,
)

PETS_ALLOWED = "✅ Дозволено"
PETS_FORBIDDEN_LABEL = "❌ Заборонено"
PETS_UNKNOWN = "❓ Не вказано"

# 09.09.2026: повернуто з попередньої версії парсера. Ознаки того, що сайт
# віддав сторінку антибот-захисту/капчі, а не результати пошуку. У такому
# випадку HTTP-статус часто все одно 200, тому по коду відповіді це не
# відрізнити — треба дивитись у вміст сторінки. Без цієї перевірки лог
# показував лише "found 0 ads" без жодної підказки, блокування це чи
# застарілі селектори.
_BLOCK_MARKERS = (
    "captcha",
    "datadome",
    "access denied",
    "zugriff verweigert",
    "ungewöhnlicher datenverkehr",
    "bot-erkennung",
    "please verify you are a human",
    "geo.captcha-delivery.com",
)


def _slugify(keywords: list[str]) -> str:
    text = " ".join(keywords).strip().lower()
    text = re.sub(r"[^a-z0-9äöüß\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    return text or "suche"


def build_search_url(keywords: list[str], price_min: float | None, price_max: float | None) -> str:
    slug = _slugify(keywords)
    lo = "" if price_min is None else str(int(price_min))
    hi = "" if price_max is None else str(int(price_max))
    if price_min is not None or price_max is not None:
        return f"{BASE_URL}/s-{slug}/preis:{lo}:{hi}/k0"
    return f"{BASE_URL}/s-{slug}/k0"


def _normalize_url(raw_url: str) -> str:
    """Приймає посилання як є (з усіма фільтрами користувача), лише
    перевіряє, що це дійсно kleinanzeigen.de."""
    parsed = urlparse(raw_url)
    if "kleinanzeigen.de" not in parsed.netloc:
        raise ValueError(f"Not a kleinanzeigen.de URL: {raw_url}")
    return raw_url


def _resolve_item_url(href: str) -> str | None:
    """Будує абсолютне посилання на конкретне оголошення й ВІДКИДАЄ його,
    якщо результат не є сторінкою оголошення (а не головною/каталогом) —
    саме звідси раніше бралась кнопка на головну сторінку замість товару."""
    if not href or href.strip() in ("", "#", "/"):
        return None

    url = urljoin(BASE_URL, href)
    parsed = urlparse(url)

    if "kleinanzeigen.de" not in parsed.netloc:
        return None
    if "/s-anzeige/" not in parsed.path:
        # це не сторінка конкретного оголошення (могло дозбиратись до
        # головної/категорії) — краще пропустити item, ніж постити биту кнопку
        return None
    return url


def _detect_pets(text: str) -> str:
    if PETS_FORBIDDEN.search(text):
        return PETS_FORBIDDEN_LABEL
    if PETS_KEYWORDS.search(text):
        return PETS_ALLOWED
    return PETS_UNKNOWN


class KleinanzeigenParser(Parser):
    def __init__(self, retries: int = 3):
        self.retries = retries

    async def fetch(
        self,
        keywords: list[str] | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        url: str | None = None,
    ) -> List[Item]:
        """Якщо переданий готовий url (з усіма фільтрами користувача) —
        використовуємо його напряму. Інакше — стара поведінка на основі
        keywords/price для сумісності зі старими watches."""
        if url:
            search_url = _normalize_url(url)
        else:
            search_url = build_search_url(keywords or [], price_min, price_max)
        return await asyncio.to_thread(self._fetch_sync, search_url)

    def _fetch_sync(self, url: str) -> List[Item]:
        html = self._fetch_page(url)
        if not html:
            logger.warning("Kleinanzeigen: no HTML received for %s (see errors above)", url)
            return []
        return self._parse_listings(html, url)

    def _fetch_page(self, url: str) -> str | None:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as client:
            for attempt in range(1, self.retries + 1):
                try:
                    response = client.get(url)
                except httpx.RequestError as exc:
                    logger.error("Kleinanzeigen request error for %s: %s", url, exc)
                    time.sleep(8)
                    continue

                if response.status_code == 200:
                    return response.text

                if response.status_code == 429:
                    wait = 60 * attempt
                    logger.warning("Kleinanzeigen rate limit, waiting %ss", wait)
                    time.sleep(wait)
                    continue

                if response.status_code in (403, 503):
                    wait = 15 * attempt
                    logger.warning(
                        "Kleinanzeigen blocked (%s), retry in %ss", response.status_code, wait
                    )
                    time.sleep(wait)
                    continue

                logger.error("Kleinanzeigen unexpected status %s for %s", response.status_code, url)

        return None

    def _parse_listings(self, html: str, url: str = "") -> List[Item]:
        soup = BeautifulSoup(html, "html.parser")
        items: List[Item] = []
        skipped_bad_url = 0

        # 09.09.2026: перевіряємо на антибот/капчу ДО спроби парсити —
        # status 200 не гарантує, що це справжня сторінка результатів.
        lowered = html.lower()
        hit = next((marker for marker in _BLOCK_MARKERS if marker in lowered), None)
        if hit:
            logger.error(
                "Kleinanzeigen: response for %s looks like an anti-bot/captcha page "
                "(matched marker: %r). Selectors will not find real ads here - "
                "this is almost certainly why you see 0 ads. Page title: %r",
                url, hit, (soup.title.get_text(strip=True) if soup.title else None),
            )

        elements = soup.select("article.aditem, li.aditem")
        if not elements:
            elements = soup.select("[data-adid]")

        if not elements and not hit:
            # 09.09.2026: якщо елементів немає і жоден block-marker не
            # спрацював, це або застарілі селектори, або справді 0
            # результатів — без цього логу різницю було неможливо побачити.
            logger.warning(
                "Kleinanzeigen: 0 matching elements for %s. Page title: %r. "
                "First 300 chars of body: %s",
                url,
                (soup.title.get_text(strip=True) if soup.title else None),
                soup.get_text(" ", strip=True)[:300],
            )

        for el in elements:
            try:
                nested = el.select_one("[data-adid]")
                ad_id = el.get("data-adid") or el.get("data-id") or (nested.get("data-adid") if nested else "")
                if not ad_id:
                    continue

                title_el = el.select_one(".ellipsis, .aditem-main--middle--headline, h2 a")
                title = title_el.get_text(strip=True) if title_el else "-"

                # 10.09.2026: ціна тепер видобувається через
                # kleinanzeigen_extractors.extract_price(), а не
                # захардкодженим тут селектором — так нічна self-healing
                # діагностика (approve_pending_ka_extractor) може підмінити
                # PRICE_SELECTOR "наживо", без деплою нового парсера.
                price = ka_extractors.extract_price(str(el))

                link_el = el.select_one("a[href*='/s-anzeige/']")
                if not link_el:
                    continue
                href = link_el.get("href", "")

                item_url = _resolve_item_url(href)
                if item_url is None:
                    skipped_bad_url += 1
                    continue

                img_el = el.select_one("img")
                image_url = ""
                if img_el:
                    image_url = img_el.get("src") or img_el.get("data-src") or ""

                items.append(
                    Item(
                        platform="kleinanzeigen",
                        item_id=str(ad_id),
                        title=title,
                        price=price,
                        currency="EUR",
                        url=item_url,
                        image_url=image_url,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Kleinanzeigen: skip item due to parsing error: %s", exc)

        if skipped_bad_url:
            logger.warning(
                "Kleinanzeigen: skipped %s items with unresolved/home-page link", skipped_bad_url
            )
        logger.info("Kleinanzeigen: found %s ads", len(items))
        return items

    async def fetch_detail(self, item: Item) -> Item:
        """Заходить на сторінку оголошення й доповнює item категорією
        (is_apartment) та статусом тварин (pets_allowed). Викликається
        планувальником лише для НОВИХ (ще не бачених) оголошень."""
        html = await asyncio.to_thread(self._fetch_page_detail, item.url)
        if not html:
            item.is_apartment = True   # немає даних — не блокуємо консервативно
            item.pets_allowed = PETS_UNKNOWN
            item.description = ""
            return item

        soup = BeautifulSoup(html, "html.parser")

        crumb = soup.select_one(".breadcrump-list, [data-testid='breadcrumb']")
        crumb_text = crumb.get_text(" ", strip=True) if crumb else ""
        item.is_apartment = not CATEGORY_BAD.search(crumb_text)

        full_text = soup.get_text(" ", strip=True)
        item.pets_allowed = _detect_pets(full_text)
        item.description = ka_extractors.extract_description(soup)

        from seller_filters import extract_ka_member_since

        since = extract_ka_member_since(full_text)
        if since:
            meta = dict(getattr(item, "seller_meta", None) or {})
            meta.update(since)
            item.seller_meta = meta

        return item

    def _fetch_page_detail(self, url: str) -> str | None:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20) as client:
            for attempt in range(1, 3):
                try:
                    response = client.get(url)
                except httpx.RequestError as exc:
                    logger.warning("Kleinanzeigen detail request error for %s: %s", url, exc)
                    time.sleep(5)
                    continue
                if response.status_code == 200:
                    return response.text
                if response.status_code in (403, 429, 503):
                    time.sleep(10 * attempt)
                    continue
                logger.warning("Kleinanzeigen detail unexpected status %s for %s", response.status_code, url)
        return None

    async def fetch_raw_cards(
        self,
        keywords: list[str] | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        url: str | None = None,
    ) -> List[str]:
        """Повертає сирий HTML (str(el)) кожної картки оголошення зі
        сторінки пошуку — потрібно нічній self-healing діагностиці, щоб
        зібрати fail-семпли для diagnose_price_selector() без дублювання
        логіки походу на сайт/визначення антибот-блокування."""
        search_url = _normalize_url(url) if url else build_search_url(keywords or [], price_min, price_max)
        return await asyncio.to_thread(self._fetch_raw_cards_sync, search_url)

    def _fetch_raw_cards_sync(self, url: str) -> List[str]:
        html = self._fetch_page(url)
        if not html:
            return []
        soup = BeautifulSoup(html, "html.parser")
        elements = soup.select("article.aditem, li.aditem") or soup.select("[data-adid]")
        return [str(el) for el in elements]

    async def fetch_detail_html(self, url: str) -> str | None:
        """Публічна обгортка над _fetch_page_detail — потрібна нічній
        діагностиці, щоб дістати сирий HTML сторінки оголошення для
        diagnose_description_selector(), не дублюючи retry/backoff логіку."""
        return await asyncio.to_thread(self._fetch_page_detail, url)
