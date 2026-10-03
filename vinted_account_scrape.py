"""Підтягування адреси/оплати з Vinted-акаунта (Playwright + session).

Використовується в «Оплата і доставка»: якщо на акаунті вже є дані —
заповнюємо prefs у боті; порожні поля лишаємо для ручного вводу.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, fields

import checkout_prefs
import sessions_db

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
    "es": "vinted.es",
    "it": "vinted.it",
    "pl": "vinted.pl",
}

SETTINGS_PATHS = (
    "/settings/shipping",
    "/settings/postage",
    "/settings/payments",
    "/settings/payment",
    "/settings",
)

API_PATHS = (
    "/api/v2/user_addresses",
    "/api/v2/addresses",
    "/api/v2/payment_cards",
    "/api/v2/user_payment_methods",
)


@dataclass
class ScrapedAccountPrefs:
    recipient_name: str = ""
    address_line: str = ""
    postal_code: str = ""
    city: str = ""
    phone: str = ""
    payment_last4: str = ""
    delivery_method: str = ""
    carrier_hint: str = ""
    pickup_point_id: str = ""
    pickup_point_hint: str = ""
    source_note: str = ""

    def as_upsert_kwargs(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for f in fields(self):
            if f.name == "source_note":
                continue
            val = str(getattr(self, f.name) or "").strip()
            if val:
                out[f.name] = val
        return out

    def filled_count(self) -> int:
        return len(self.as_upsert_kwargs())


@dataclass
class ScrapeAccountResult:
    ok: bool
    domain: str
    message: str
    scraped: ScrapedAccountPrefs | None = None


def parse_account_html(html: str) -> ScrapedAccountPrefs:
    """Евристичний розбір HTML налаштувань / checkout (без крихких nth-child)."""
    scraped = ScrapedAccountPrefs()
    if not html:
        return scraped

    # Картка: лише явні маски ****9629 / Visa … 9629 (не плутати з PLZ 33800)
    m = re.search(
        r"(?:\*{2,4}|•{2,4}|x{2,4})\s*([0-9]{4})\b",
        html,
        re.I,
    )
    if not m:
        m = re.search(
            r"(?:visa|mastercard|mastercard|amex|card)[^0-9<\n]{0,24}(\d{4})\b",
            html,
            re.I,
        )
    if m:
        scraped.payment_last4 = m.group(1)

    # Телефон
    m = re.search(r"(\+\d[\d\s\-()]{7,18}\d)", html)
    if m:
        scraped.phone = re.sub(r"\s+", " ", m.group(1)).strip()

    # Поштовий індекс (FR 5 цифр, DE 5, UK mixed — беремо поширені)
    m = re.search(
        r"\b((?:[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})|\d{4,5})\b",
        html,
    )
    # краще шукати біля city patterns нижче

    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        soup = None

    if soup is not None:
        # input values (edit forms)
        def _val(*names: str) -> str:
            for name in names:
                el = soup.find("input", attrs={"name": re.compile(name, re.I)})
                if el and el.get("value"):
                    return str(el["value"]).strip()
                el = soup.find("input", attrs={"autocomplete": re.compile(name, re.I)})
                if el and el.get("value"):
                    return str(el["value"]).strip()
                el = soup.find("input", attrs={"data-testid": re.compile(name, re.I)})
                if el and el.get("value"):
                    return str(el["value"]).strip()
            return ""

        scraped.recipient_name = scraped.recipient_name or _val(
            r"name|full.?name|recipient"
        )
        scraped.address_line = scraped.address_line or _val(
            r"address|street|line1|line_1"
        )
        scraped.postal_code = scraped.postal_code or _val(
            r"postal|zip|postcode|postal-code"
        )
        scraped.city = scraped.city or _val(r"city|town|locality|address-level2")
        scraped.phone = scraped.phone or _val(r"phone|tel")
        scraped.pickup_point_id = scraped.pickup_point_id or _val(
            r"pickup.?point.?id|parcel.?shop.?id|delivery.?point.?id|point.?id"
        )

        text = soup.get_text("\n", strip=True)
    else:
        text = re.sub(r"<[^>]+>", "\n", html)

    # Pickup / home hints
    low = text.casefold()
    if "pickup" in low or "point relais" in low or "abhol" in low:
        if not scraped.delivery_method:
            scraped.delivery_method = checkout_prefs.DELIVERY_PICKUP
    if "home delivery" in low or "livraison à domicile" in low:
        if not scraped.delivery_method:
            scraped.delivery_method = checkout_prefs.DELIVERY_HOME

    # Блок адреси: рядки з містом+індексом
    for line in text.splitlines():
        line = line.strip()
        if not line or len(line) > 120:
            continue
        m_pc = re.search(
            r"\b(\d{5})\s+([A-Za-zÀ-ÿ\-']{2,}(?:\s+[A-Za-zÀ-ÿ\-']+)*)\b",
            line,
        )
        if m_pc and not scraped.postal_code:
            scraped.postal_code = m_pc.group(1)
            scraped.city = scraped.city or m_pc.group(2).strip()
        # назва пункту (часто CAPS + адреса)
        if (
            not scraped.pickup_point_hint
            and scraped.delivery_method == checkout_prefs.DELIVERY_PICKUP
            and re.search(r"relay|chronopost|colissimo|mondial|locker|point", line, re.I)
        ):
            scraped.pickup_point_hint = line[:120]
            if not scraped.carrier_hint:
                for c in ("Chronopost", "Colissimo", "Mondial Relay", "DHL", "UPS"):
                    if c.casefold() in line.casefold():
                        scraped.carrier_hint = c
                        break

    return scraped


def merge_api_payload(scraped: ScrapedAccountPrefs, payload: object) -> ScrapedAccountPrefs:
    """Витягує поля з JSON API user_addresses / payment_cards."""
    if not isinstance(payload, (dict, list)):
        return scraped

    nodes: list[dict] = []
    if isinstance(payload, list):
        nodes = [x for x in payload if isinstance(x, dict)]
    else:
        for key in ("user_addresses", "addresses", "payment_cards", "cards", "items"):
            val = payload.get(key)
            if isinstance(val, list):
                nodes.extend(x for x in val if isinstance(x, dict))
        if not nodes and any(k in payload for k in ("city", "postal_code", "line1")):
            nodes = [payload]

    for node in nodes:
        name = (
            node.get("name")
            or node.get("full_name")
            or " ".join(
                str(x)
                for x in (node.get("first_name"), node.get("last_name"))
                if x
            ).strip()
        )
        if name and not scraped.recipient_name:
            scraped.recipient_name = str(name).strip()
        line = (
            node.get("line1")
            or node.get("address_line1")
            or node.get("street")
            or node.get("address")
        )
        if line and not scraped.address_line:
            scraped.address_line = str(line).strip()
        pc = node.get("postal_code") or node.get("zip") or node.get("postcode")
        if pc and not scraped.postal_code:
            scraped.postal_code = str(pc).strip()
        city = node.get("city") or node.get("town")
        if city and not scraped.city:
            scraped.city = str(city).strip()
        phone = node.get("phone_number") or node.get("phone")
        if phone and not scraped.phone:
            scraped.phone = str(phone).strip()
        point = (
            node.get("pickup_point_id")
            or node.get("parcelshop_id")
            or node.get("parcel_shop_id")
            or node.get("delivery_point_id")
            or node.get("point_id")
        )
        if point and not scraped.pickup_point_id:
            scraped.pickup_point_id = str(point).strip()
        last4 = (
            node.get("last4")
            or node.get("last_four")
            or node.get("card_last4")
            or node.get("number_last_4")
        )
        if last4 and not scraped.payment_last4:
            digits = "".join(c for c in str(last4) if c.isdigit())
            if len(digits) >= 4:
                scraped.payment_last4 = digits[-4:]
        brand = node.get("brand") or node.get("card_brand")
        # ignore brand for now
        _ = brand
    return scraped


async def scrape_account_prefs(
    chat_id: int,
    domain: str,
    encryption_key: str,
    db_path: str,
    *,
    headless: bool = True,
) -> ScrapeAccountResult:
    """Відкриває settings сесією клієнта і збирає адресу/картку."""
    domain = (domain or "").strip().lower()
    host = DOMAIN_HOSTS.get(domain)
    if not host:
        return ScrapeAccountResult(False, domain, f"Невідомий регіон «{domain}».")

    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if s.status == sessions_db.STATUS_ACTIVE and s.domain == domain
    ]
    if not sessions:
        return ScrapeAccountResult(
            False, domain, f"Немає активної Vinted-сесії для {domain.upper()}."
        )

    storage_state = sessions_db.load_blob(
        chat_id, sessions_db.PLATFORM_VINTED, domain, encryption_key, db_path
    )
    if storage_state is None:
        return ScrapeAccountResult(False, domain, "Не вдалось розшифрувати сесію.")

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return ScrapeAccountResult(
            False, domain, "playwright не встановлений на сервері."
        )

    from vinted_actor import _resolve_actor_proxy, _write_storage_state, _page_looks_like_captcha

    proxy_url = _resolve_actor_proxy()
    proxy_conf = None
    if proxy_url:
        from vinted_proxy_pool import playwright_proxy_config

        proxy_conf = playwright_proxy_config(proxy_url)

    tmp = _write_storage_state(storage_state)
    scraped = ScrapedAccountPrefs()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(
                    storage_state=str(tmp), proxy=proxy_conf
                )
                page = await context.new_page()
                page.set_default_timeout(20_000)

                # 1) API через браузерний контекст (cookies вже є)
                for path in API_PATHS:
                    try:
                        resp = await page.request.get(
                            f"https://www.{host}{path}",
                            headers={
                                "Accept": "application/json",
                                "X-Requested-With": "XMLHttpRequest",
                            },
                        )
                        if resp.ok:
                            try:
                                data = await resp.json()
                            except Exception:
                                continue
                            scraped = merge_api_payload(scraped, data)
                            scraped.source_note = (scraped.source_note + f" api:{path}").strip()
                    except Exception:
                        logger.debug("account scrape API miss %s", path, exc_info=True)

                # 2) HTML settings pages
                for path in SETTINGS_PATHS:
                    try:
                        await page.goto(
                            f"https://www.{host}{path}",
                            wait_until="domcontentloaded",
                            timeout=45_000,
                        )
                        if await _page_looks_like_captcha(page):
                            return ScrapeAccountResult(
                                False,
                                domain,
                                "Datadome під час читання налаштувань. "
                                "Потрібен живий residential/Mac.",
                            )
                        try:
                            from vinted_session_capture import _dismiss_gate_modals

                            await _dismiss_gate_modals(page, domain)
                        except Exception:
                            pass
                        html = await page.content()
                        page_scraped = parse_account_html(html)
                        # merge non-empty
                        for f in fields(page_scraped):
                            if f.name == "source_note":
                                continue
                            val = getattr(page_scraped, f.name)
                            if val and not getattr(scraped, f.name):
                                setattr(scraped, f.name, val)
                        scraped.source_note = (
                            scraped.source_note + f" html:{path}"
                        ).strip()
                        if scraped.filled_count() >= 3:
                            break
                    except Exception:
                        logger.debug("settings page miss %s", path, exc_info=True)

                if scraped.filled_count() == 0:
                    return ScrapeAccountResult(
                        True,
                        domain,
                        "На акаунті не знайдено збережених полів "
                        "(або інша розмітка). Заповніть вручну в боті.",
                        scraped,
                    )
                return ScrapeAccountResult(
                    True,
                    domain,
                    f"Підтягнуто {scraped.filled_count()} пол(я/ів) з Vinted.",
                    scraped,
                )
            finally:
                await browser.close()
    except Exception as exc:
        logger.exception("scrape_account_prefs failed domain=%s", domain)
        return ScrapeAccountResult(False, domain, f"Помилка Playwright: {exc}")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def apply_scrape_to_prefs(
    chat_id: int,
    domain: str,
    encryption_key: str,
    scraped: ScrapedAccountPrefs,
    *,
    db_path: str,
    overwrite: bool = True,
) -> checkout_prefs.CheckoutPrefs:
    """Записує знайдені поля в checkout_prefs.

    overwrite=True: дані з акаунта перезаписують бот (актуальний стан Vinted).
    """
    kwargs = scraped.as_upsert_kwargs()
    if not overwrite:
        current = checkout_prefs.get_prefs(chat_id, domain, encryption_key, db_path)
        if current is not None:
            for key in list(kwargs.keys()):
                if str(getattr(current, key, "") or "").strip():
                    kwargs.pop(key, None)
    if not kwargs:
        return checkout_prefs.get_prefs(
            chat_id, domain, encryption_key, db_path
        ) or checkout_prefs.CheckoutPrefs(chat_id=chat_id, domain=domain)
    return checkout_prefs.upsert_prefs(
        chat_id, domain, encryption_key, db_path=db_path, **kwargs
    )
