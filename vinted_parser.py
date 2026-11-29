import asyncio
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import List
from urllib.parse import urlencode

# curl_cffi імітує TLS/JA3 Chrome — звичайний urllib3/requests ловить 403
# на bootstrap ще до cookies. Fallback на requests, якщо пакет не поставлений.
try:
    from curl_cffi import requests as _curl_requests

    _CURL_CFFI = True
except ImportError:  # pragma: no cover
    _curl_requests = None
    _CURL_CFFI = False

import requests
from bs4 import BeautifulSoup
from requests.exceptions import RequestException

from base import Item, Parser
from seller_filters import (
    extract_vinted_member_since,
    has_complete_vinted_seller_meta,
    parse_account_created_ts,
    parse_feedback_count,
    parse_seller_rating,
    should_skip_seller,
    _truthy_default_on,
)
from vinted_dom_selectors import extract_item_seller_dom
from vinted_extractors import extract_field
from vinted_seller_cache import VintedSellerCache


logger = logging.getLogger(__name__)

# Збагачення HTML-шляху (коли /api/v2/catalog/items → 404):
# 1) Embedded JSON у SSR (/catalog) — __NEXT_DATA__ / "items":[…] з user/created_at
# 2) ItemBox DOM — id/title/price/photo (+ relative time, якщо є в розмітці)
# 3) Деталка лоту (VINTED_HTML_ENRICH=1) — /api/v2/items/{id}/details або
#    HTML /items/{id} (JSON-LD / script created_at_ts) лише для нових лотів
# 4) Playwright catalog — той самий HTML, інколи бачить ItemBox на DC IP
#
# FIELD_STRATEGIES AI чинить лише JSON-шляхи; на html_itembox-псевдо-items
# нічна діагностика їх скіпає (див. is_api_shaped_raw).


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def is_api_shaped_raw(raw: dict) -> bool:
    """True якщо raw схожий на catalog API (не голий ItemBox stub)."""
    if not isinstance(raw, dict):
        return False
    src = str(raw.get("_source") or "")
    if src.startswith("html_itembox"):
        return False
    if src in {"api", "html_embedded"}:
        return True
    if isinstance(raw.get("user"), dict):
        return True
    if raw.get("created_at_ts") is not None or raw.get("created_at"):
        return True
    photo = raw.get("photo")
    if isinstance(photo, dict) and isinstance(photo.get("high_resolution"), dict):
        return True
    return False


def parse_relative_listed_age(
    text: str, *, now: float | None = None, allow_bare: bool = False
) -> float | None:
    """«vor 3 Min» / «Hochgeladen 2 Min.» / «Uploaded 2 min ago» / «il y a 2 h» → unix ts."""
    if not text:
        return None
    raw = " ".join(str(text).split())
    # Часто в UI: "Uploaded 2 min ago" / "Hochgeladen 2 Min." — зрізаємо префікс
    low_full = raw.lower()
    had_upload_prefix = False
    for prefix in (
        "uploaded",
        "hochgeladen",
        "mis en ligne",
        "mise en ligne",
        "publicado",
        "subido",
        "caricato",
        "dodano",
        "wystawiono",
        "ajouté",
    ):
        if low_full.startswith(prefix):
            raw = raw[len(prefix) :].lstrip(" :·|-")
            had_upload_prefix = True
            break
    low = raw.lower()
    if (allow_bare or had_upload_prefix) and re.search(
        r"\b(just\s+now|gerade\s+eben|soeben|jetzt|à\s+l'instant|ahora\s+mismo|adesso|przed\s+chwilą)\b",
        low,
    ):
        return time.time() if now is None else now
    if re.search(
        r"\b(?:vor\s+)?(?:wenigen|einigen|a\s+few|few|quelques|unos|pochi|kilka)\s+"
        r"(?:sek\.?|sekunden?|sec\.?|seconds?|secondes?|segundos?|secondi?|sekund)\b",
        low,
    ):
        return (time.time() if now is None else now) - 5.0

    patterns = [
        # DE: vor 3 Min / vor 2 Std / vor 1 Tag
        (r"vor\s+(\d+)\s*(sekunden?|sek\.?|minuten?|mins?|min\.?|stunden?|std\.?|tage?n?)\b", "de"),
        # FR: il y a 3 min / 2 h / 1 jour
        (r"il\s+y\s+a\s+(\d+)\s*(secondes?|sec\.?|minutes?|mins?|min\.?|heures?|h|jours?|j)\b", "fr"),
        # ES: hace 3 min / hace 2 h
        (r"hace\s+(\d+)\s*(segundos?|sec\.?|minutos?|mins?|min\.?|horas?|h|días?|dias?)\b", "es"),
        # IT: 3 min fa / 2 ore fa
        (r"(\d+)\s*(secondi?|sec\.?|minuti?|mins?|min\.?|ore?|h|giorni?)\s+fa\b", "it"),
        # PL: 3 min temu / 2 godz. temu
        (r"(\d+)\s*(sekund[y]?|sek\.?|minut[y]?|min\.?|godz\.?|h|dni)\s+temu\b", "pl"),
        # EN: 3 minutes ago / 2 hours ago / 2 min ago
        (r"(\d+)\s*(seconds?|secs?|sec\.?|minutes?|mins?|min\.?|hours?|hrs?|h|days?)\s+ago\b", "en"),
        # UK short: 3m ago / 2h ago
        (r"(\d+)\s*([smhd])\s*ago\b", "en_short"),
    ]
    if allow_bare or had_upload_prefix:
        # Сучасний Vinted DOM: "Hochgeladen 2 Min." / "Uploaded 5 min" без "vor"/"ago"
        patterns.append(
            (
                r"(\d+)\s*(sekunden?|sek\.?|seconds?|secs?|sec\.?|secondes?|secondi?|segundos?|sekund[y]?|"
                r"minuten?|mins?|min\.?|minutes?|minuti?|minutos?|minuty?|minut|"
                r"stunden?|std\.?|hours?|hrs?|heures?|horas?|ore?|godz\.?|"
                r"tage?n?|days?|jours?|días?|dias?|giorni?|dni|h|m|d|s)\b",
                "bare",
            )
        )
    for pat, _kind in patterns:
        m = re.search(pat, low, re.I)
        if not m:
            continue
        n = int(m.group(1))
        unit = m.group(2).lower().rstrip(".")
        if unit in {
            "s",
            "sec",
            "secs",
            "sek",
            "sekunde",
            "sekunden",
            "sekund",
            "sekundy",
            "second",
            "seconds",
            "seconde",
            "secondes",
            "secondi",
            "segundo",
            "segundos",
        }:
            delta = n
        elif unit in {
            "m",
            "min",
            "mins",
            "minute",
            "minutes",
            "minuten",
            "minuto",
            "minutos",
            "minuti",
            "minuto",
            "minuty",
            "minut",
        }:
            delta = n * 60
        elif unit in {
            "h",
            "std",
            "stunde",
            "stunden",
            "hour",
            "hours",
            "hrs",
            "heure",
            "heures",
            "hora",
            "horas",
            "ora",
            "ore",
            "godz",
        }:
            delta = n * 3600
        elif unit in {
            "d",
            "j",
            "tag",
            "tage",
            "tagen",
            "day",
            "days",
            "jour",
            "jours",
            "día",
            "dias",
            "días",
            "giorno",
            "giorni",
            "dni",
        }:
            delta = n * 86400
        else:
            continue
        base = time.time() if now is None else now
        return base - delta
    return None


@dataclass(frozen=True)
class VintedTransportProbe:
    """Нічна перевірка: JSON API vs SSR HTML (не плутати з FIELD_STRATEGIES)."""

    domain: str
    api_status: int
    api_json_ok: bool
    api_item_count: int
    html_status: int
    html_has_itembox_marker: bool
    html_item_count: int
    mode: str  # api | html_fallback | markup_drift | broken
    needs_human: bool
    summary: str


def classify_vinted_transport(
    *,
    api_json_ok: bool,
    api_item_count: int,
    html_status: int,
    html_has_itembox_marker: bool,
    html_item_count: int,
    domain: str = "de",
    bootstrap_ok: bool = True,
) -> tuple[str, bool, str]:
    """Чиста класифікація для тестів і нічного алерта.

    Автоперепис ендпоінта/парсера тут НЕ робимо — лише сигнал адміну.
    JSON-path drift лишається на нічному diagnose_field + /approve_extractor.
    """
    if not bootstrap_ok:
        return (
            "blocked",
            True,
            f"Vinted {domain}: session bootstrap failed (Datadome/cooldown/IP). "
            "Постав VINTED_HTTP_PROXY (residential) або перевір curl_cffi/IP; "
            "FIELD_STRATEGIES (/approve_extractor) і checkout-селектори тут не допоможуть.",
        )
    if api_json_ok and api_item_count > 0:
        return (
            "api",
            False,
            f"Vinted {domain}: JSON API OK ({api_item_count} items). HTML fallback не потрібен.",
        )
    if api_json_ok and api_item_count == 0 and html_item_count == 0:
        # валідна порожня видача по ключовому слову — не бити на сполох
        return (
            "api",
            False,
            f"Vinted {domain}: JSON API відповідає, 0 items (порожній пошук або фільтри).",
        )
    if html_item_count > 0:
        return (
            "html_fallback",
            False,
            f"Vinted {domain}: JSON API мертвий/не-JSON, HTML catalog OK "
            f"({html_item_count} ItemBox). Полінг іде через SSR fallback — "
            "автофікс ендпоінта не застосовується; якщо треба seller_meta з API — "
            "ручний/агентний rewrite.",
        )
    if html_status == 200 and html_has_itembox_marker and html_item_count == 0:
        return (
            "markup_drift",
            True,
            f"Vinted {domain}: HTML 200 і є маркери ItemBox, але парсер витягнув 0. "
            "Змінилась розмітка data-testid — потрібен ручний/агентний rewrite HTML-парсера "
            "(нічний FIELD_STRATEGIES AI тут не допоможе).",
        )
    if html_status == 200 and not html_has_itembox_marker:
        return (
            "markup_drift",
            True,
            f"Vinted {domain}: HTML catalog 200 без product-item-id — "
            "SSR/селектори змінилися або це challenge-сторінка. Потрібен агент/людина.",
        )
    return (
        "broken",
        True,
        f"Vinted {domain}: ні JSON API, ні HTML catalog не дали лотів "
        f"(html_status={html_status}). Ймовірно Datadome/IP або повний даун — "
        "перевір proxy/curl_cffi; автоrewrite не спрацює.",
    )


def _latency_log_enabled() -> bool:
    return os.getenv("VINTED_LATENCY_LOG", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _use_curl_cffi() -> bool:
    if not _CURL_CFFI:
        return False
    return os.getenv("VINTED_USE_CURL_CFFI", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _impersonate() -> str | None:
    if not _use_curl_cffi():
        return None
    raw = os.getenv("VINTED_CURL_IMPERSONATE", "chrome131").strip()
    return raw or "chrome131"


def _playwright_catalog_enabled() -> bool:
    return os.getenv("VINTED_PLAYWRIGHT_CATALOG", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _api_catalog_enabled() -> bool:
    """VINTED_API_CATALOG=0 — одразу HTML/Playwright (коли JSON API стабільно 401/404)."""
    return os.getenv("VINTED_API_CATALOG", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _impersonate_fallbacks() -> list[str]:
    primary = _impersonate() or "chrome131"
    extras = ["chrome136", "chrome133", "chrome131", "chrome124"]
    out: list[str] = []
    for name in [primary, *extras]:
        if name and name not in out:
            out.append(name)
    return out


class VintedParser(Parser):
    DOMAIN_HOSTS = {
        "de": "vinted.de",
        "fr": "vinted.fr",
        "uk": "vinted.co.uk",
        "us": "vinted.com",
        "es": "vinted.es",
        "it": "vinted.it",
        "pl": "vinted.pl",
    }
    ACCEPT_LANGUAGE = {
        "de": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "fr": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
        "uk": "en-GB,en;q=0.9",
        "us": "en-US,en;q=0.9",
        "es": "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7",
        "it": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
        "pl": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    DEFAULT_DOMAIN = "de"
    DEFAULT_429_COOLDOWN_SECONDS = 30.0
    # Datadome/IP ban: короткий cooldown лише множить 403 у Better Stack.
    DEFAULT_403_COOLDOWN_SECONDS = 300.0
    MAX_403_COOLDOWN_SECONDS = 1800.0
    # Soft-block HTML (0 ItemBox) — коротший стеля: інакше Mac уже 🟢,
    # а fr/uk ще «сплять» 15–30 хв і пости не йдуть.
    MAX_SOFT_BLOCK_COOLDOWN_SECONDS = 300.0
    # Було 60с → 30с: з живим residential ще коротше (див. _soft_cooldown_cap).
    DEFAULT_SOFT_BLOCK_COOLDOWN_SECONDS = 30.0
    # Anti-bot / session dead: не «справжній» missing route.
    BLOCK_HTTP_STATUSES = frozenset({401, 403, 404, 407, 451, 503})
    # 09.2026: /api/v2/catalog/items часто віддає 404 HTML, тоді як
    # SSR /catalog?… з ItemBox ще працює — не гасимо домен одразу.
    API_FALLBACK_STATUSES = frozenset({401, 403, 404})
    ITEM_BOX_TESTID_RE = re.compile(r"^product-item-id-(\d+)$")
    PRICE_IN_TEXT_RE = re.compile(
        r"(?:(?P<pre_cur>€|EUR|£|GBP|\$|USD)\s*(?P<pre_amt>\d+(?:[.,]\d+)?)"
        r"|(?P<post_amt>\d+(?:[.,]\d+)?)\s*(?:€|EUR|£|GBP|\$|USD))",
        re.IGNORECASE,
    )
    BARE_PRICE_RE = re.compile(r"(?<![A-Za-z0-9])(\d+[.,]\d{2})(?![A-Za-z0-9])")
    DOMAIN_CURRENCY = {
        "de": "EUR",
        "fr": "EUR",
        "uk": "GBP",
        "us": "USD",
    }

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "Referer": "https://www.vinted.de/",
        "X-Requested-With": "XMLHttpRequest",
    }
    BOOTSTRAP_HEADERS = {
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8"
        ),
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }

    def __init__(
        self,
        session_ttl_minutes: int = 15,
    ):
        self.session_ttl_seconds = max(session_ttl_minutes, 1) * 60
        self._sessions: dict[str, object] = {}
        self._bootstrapped_at: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}
        self._block_streak: dict[str, int] = {}
        self._block_logged_until: dict[str, float] = {}
        # Після довгого 403/429 cooldown — scheduler зробить seed dedupe
        # (не постити backlog «старих» лотів з першої сторінки).
        self._reseed_pending: dict[str, bool] = {}
        self._session_proxy: dict[str, str | None] = {}
        self._domain_locks: dict[str, threading.Lock] = {}
        self._last_catalog_html: dict[str, str] = {}
        self._cooldown_cleared_at: dict[str, float] = {}
        # Мінімальна довжина cooldown, після якої потрібен reseed (сек).
        self.reseed_after_cooldown_seconds = float(
            os.getenv("VINTED_RESEED_AFTER_COOLDOWN_SECONDS", "120")
        )
        if _use_curl_cffi():
            logger.info(
                "Vinted HTTP: curl_cffi impersonate=%s",
                _impersonate(),
            )
        else:
            logger.warning(
                "Vinted HTTP: stdlib requests (no curl_cffi) — "
                "TLS fingerprint часто ловить 403; "
                "venv\\Scripts\\python.exe -m pip install curl_cffi"
            )
        try:
            self._bootstrap_session(self.DEFAULT_DOMAIN, force=True)
        except Exception as exc:
            # Нічний diagnostics / старт не повинні падати на 402 проксі.
            logger.warning("Vinted initial bootstrap soft-fail: %s", exc)

    def _host_for(self, domain: str) -> str:
        return self.DOMAIN_HOSTS.get(domain, self.DOMAIN_HOSTS[self.DEFAULT_DOMAIN])

    def _lock_for(self, domain: str) -> threading.Lock:
        lock = self._domain_locks.get(domain)
        if lock is None:
            lock = threading.Lock()
            self._domain_locks[domain] = lock
        return lock

    @staticmethod
    def _http_status(response) -> int:
        raw = getattr(response, "status_code", 0)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def _is_cooling(self, domain: str) -> bool:
        until = (getattr(self, "_blocked_until", None) or {}).get(domain, 0.0)
        now = time.monotonic()
        if now >= until:
            return False
        # Mac/preferred ожив — не тримати домен у 15–30 хв карантин
        if self._try_clear_cooldown_for_preferred(domain):
            return False
        return True

    def _try_clear_cooldown_for_preferred(self, domain: str) -> bool:
        """Якщо preferred (Mac) знову живий — зняти domain cooldown."""
        try:
            from vinted_proxy_pool import get_pool

            if not get_pool().revive_preferred():
                return False
        except Exception:
            return False
        if not hasattr(self, "_cooldown_cleared_at"):
            self._cooldown_cleared_at = {}
        last = self._cooldown_cleared_at.get(domain, 0.0)
        now = time.monotonic()
        if now - last < 45.0:
            return False
        remaining = self._blocked_until.get(domain, 0.0) - now
        self._blocked_until.pop(domain, None)
        self._clear_block_streak(domain)
        self._cooldown_cleared_at[domain] = now
        # сесія могла бути на мертвому pool-IP — наступний poll візьме Mac
        self._drop_session(domain)
        logger.info(
            "Vinted %s cooldown cleared early (preferred proxy alive, "
            "was %.0fs left)",
            domain,
            max(0.0, remaining),
        )
        return True

    def _drop_session(self, domain: str) -> None:
        session = self._sessions.pop(domain, None)
        self._bootstrapped_at.pop(domain, None)
        if hasattr(self, "_session_proxy"):
            self._session_proxy.pop(domain, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def _current_proxy_url(self) -> str | None:
        try:
            from vinted_proxy_pool import get_pool

            return get_pool().current()
        except Exception:
            return os.getenv("VINTED_HTTP_PROXY", "").strip() or None

    def _mark_proxy_bad(self, domain: str, seconds: float = 600.0) -> None:
        proxy = (getattr(self, "_session_proxy", None) or {}).get(domain)
        try:
            from vinted_proxy_pool import get_pool

            get_pool().mark_bad(proxy, seconds=seconds)
        except Exception:
            pass

    @staticmethod
    def _playwright_proxy(proxy_url: str) -> dict:
        from urllib.parse import urlparse

        parsed = urlparse(proxy_url)
        server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
        conf: dict = {"server": server}
        if parsed.username:
            conf["username"] = parsed.username
            conf["password"] = parsed.password or ""
        return conf

    def _get_session(self, domain: str):
        session = self._sessions.get(domain)
        if session is None:
            impersonate = _impersonate()
            if impersonate and _curl_requests is not None:
                session = _curl_requests.Session(impersonate=impersonate)
            else:
                # тести патчать requests.Session
                session = requests.Session()
            proxy = self._current_proxy_url()
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
            self._session_proxy[domain] = proxy
            headers = dict(self.DEFAULT_HEADERS)
            host = self._host_for(domain)
            headers["Accept-Language"] = self.ACCEPT_LANGUAGE.get(
                domain, headers["Accept-Language"]
            )
            headers["Referer"] = f"https://www.{host}/"
            session.headers.update(headers)
            self._sessions[domain] = session
        return session

    def _session_get(self, session, url: str, **kwargs):
        impersonate = _impersonate()
        if impersonate and "impersonate" not in kwargs:
            kwargs["impersonate"] = impersonate
        try:
            return session.get(url, **kwargs)
        except TypeError:
            # FakeSession / std requests без kwargs impersonate
            kwargs.pop("impersonate", None)
            return session.get(url, **kwargs)

    @staticmethod
    def _is_proxy_connect_error(exc: BaseException) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        needles = (
            "failed to connect",
            "could not connect to server",
            "connection refused",
            "proxyerror",
            "tunnel connection failed",
            "connect tunnel failed",
            "curl: (7)",
            "curl: (56)",
            "curl: (97)",
            "connecterror",
            "response 402",
            "response 407",
            "payment required",
            "proxy authentication",
        )
        return any(n in text for n in needles)

    def _rotate_proxy_after_connect_fail(self, domain: str, exc: BaseException) -> bool:
        """Позначити поточний проксі bad і скинути сесію. True якщо є наступний."""
        text = str(exc).lower()
        # 402 від проксі-провайдера = ліміт/облікові дані — довгий cooldown.
        # Інакше коротше, щоб швидко знайти живий з пулу / Mac.
        if "402" in text or "payment required" in text:
            bad_s = 3600.0
        elif "407" in text:
            bad_s = 1800.0
        else:
            bad_s = 180.0
        logger.warning(
            "Vinted %s proxy connect failed (%s) — rotate (cooldown %.0fs)",
            domain,
            exc,
            bad_s,
        )
        self._mark_proxy_bad(domain, seconds=bad_s)
        self._drop_session(domain)
        # rotate() знову перевірить Mac і пробне наступні живі з пулу
        try:
            from vinted_proxy_pool import get_pool

            nxt = get_pool().rotate()
        except Exception:
            nxt = self._current_proxy_url()
        return bool(nxt)

    def _proxy_retry_budget(self) -> int:
        try:
            from vinted_proxy_pool import get_pool

            st = get_pool().status()
            # preferred + ready pool, але не менше 5 і не більше 15
            n = int(st.get("ready") or 0) + (1 if st.get("preferred") else 0)
            return max(5, min(15, n or 5))
        except Exception:
            return 5

    def _fetch_with_proxy_retries(
        self, domain: str, do_get
    ):
        """Кілька спроб з ротацією проксі; ніколи не кидає CurlError назовні."""
        last_exc: BaseException | None = None
        budget = self._proxy_retry_budget()
        for attempt in range(1, budget + 1):
            try:
                return do_get()
            except Exception as exc:
                last_exc = exc
                soft = self._is_proxy_connect_error(exc) or (
                    "bootstrap failed" in str(exc).lower()
                )
                if not soft:
                    raise
                if not self._rotate_proxy_after_connect_fail(domain, exc):
                    logger.warning(
                        "Vinted %s: no more proxies after connect fail: %s",
                        domain,
                        exc,
                    )
                    return None
                logger.info(
                    "Vinted %s: proxy retry %s/%s after %s",
                    domain,
                    attempt,
                    budget,
                    type(exc).__name__,
                )
        logger.warning(
            "Vinted %s: all proxy retries failed: %s", domain, last_exc
        )
        return None


    def _apply_csrf_headers(self, session, domain: str) -> None:
        """Підтягнути CSRF / anon cookies після HTML bootstrap."""
        cookies = getattr(session, "cookies", None)
        if cookies is None:
            return
        host = self._host_for(domain)
        csrf = None
        for name in ("csrf_token", "x-csrf-token", "_csrf"):
            try:
                csrf = cookies.get(name)
            except Exception:
                csrf = None
            if csrf:
                break
        if csrf:
            session.headers["X-CSRF-Token"] = str(csrf)
        session.headers["Referer"] = f"https://www.{host}/catalog"
        session.headers["Origin"] = f"https://www.{host}"

    def _has_residential_egress(self) -> bool:
        """Живий Mac або ready≥1 у пулі — можна коротші cooldown."""
        try:
            from vinted_proxy_pool import get_pool, preferred_proxy_url

            st = get_pool().status()
            if st.get("preferred_alive"):
                return True
            if int(st.get("ready") or 0) > 0:
                return True
            # Mac у .env навіть якщо зараз down — старий soft-cap для hard 403
            if preferred_proxy_url():
                return True
        except Exception:
            pass
        return False

    def _cooldown_cap_seconds(self) -> float:
        """З residential не тримати домен 15–30 хв — інакше пости «замирають»."""
        hard = self.MAX_403_COOLDOWN_SECONDS
        if self._has_residential_egress():
            return min(hard, self.MAX_SOFT_BLOCK_COOLDOWN_SECONDS)
        return hard

    def _soft_cooldown_cap(self) -> float:
        """Живий пул/Mac → soft-block макс ~20с замість хвилин."""
        if self._has_residential_egress():
            try:
                return float(
                    os.getenv("VINTED_SOFT_BLOCK_ALIVE_CAP_SECONDS", "20").strip()
                    or "20"
                )
            except ValueError:
                return 20.0
        return self.MAX_SOFT_BLOCK_COOLDOWN_SECONDS

    def _apply_block_cooldown(
        self, domain: str, status: int, *, base_seconds: float | None = None
    ) -> None:
        streak = self._block_streak.get(domain, 0) + 1
        self._block_streak[domain] = streak
        base = (
            base_seconds
            if base_seconds is not None
            else self.DEFAULT_403_COOLDOWN_SECONDS
        )
        wait = min(base * (2 ** (streak - 1)), self._cooldown_cap_seconds())
        until = time.monotonic() + wait
        self._blocked_until[domain] = until
        self._mark_proxy_bad(domain, seconds=min(wait, 1800.0))
        self._drop_session(domain)
        if wait >= getattr(self, "reseed_after_cooldown_seconds", 120.0):
            if not hasattr(self, "_reseed_pending"):
                self._reseed_pending = {}
            self._reseed_pending[domain] = True
        logger.warning(
            "Vinted %s HTTP %s circuit-break: cooldown %.0fs (streak=%s)",
            domain,
            status,
            wait,
            streak,
        )

    def _apply_soft_block_cooldown(self, domain: str, status: int = 0) -> None:
        """Порожній HTML / soft Datadome — коротший cooldown ніж 403-storm."""
        streak = self._block_streak.get(domain, 0) + 1
        self._block_streak[domain] = streak
        base = self.DEFAULT_SOFT_BLOCK_COOLDOWN_SECONDS
        wait = min(base * (2 ** (streak - 1)), self._soft_cooldown_cap())
        self._blocked_until[domain] = time.monotonic() + wait
        self._drop_session(domain)
        if wait >= getattr(self, "reseed_after_cooldown_seconds", 120.0):
            if not hasattr(self, "_reseed_pending"):
                self._reseed_pending = {}
            self._reseed_pending[domain] = True
        logger.warning(
            "Vinted %s soft-block cooldown %.0fs (streak=%s, status=%s)",
            domain,
            wait,
            streak,
            status or "?",
        )

    def _log_block_error(self, domain: str, msg: str, *args) -> None:
        """ERROR лише раз на cooldown-вікно — інакше Better Stack тоне."""
        now = time.monotonic()
        until = self._blocked_until.get(domain, 0.0)
        if now < self._block_logged_until.get(domain, 0.0):
            logger.info(msg + " (suppressed)", *args)
            return
        logger.error(msg, *args)
        # тримати mute до кінця поточного cooldown (+ невеликий запас)
        self._block_logged_until[domain] = max(until, now) + 1.0

    def _clear_block_streak(self, domain: str) -> None:
        self._block_streak.pop(domain, None)
        self._block_logged_until.pop(domain, None)

    def _bootstrap_session(self, domain: str, force: bool = False) -> bool:
        now = time.monotonic()
        # force=True лише скидає TTL успішної сесії — НЕ обходить Datadome cooldown.
        if self._is_cooling(domain):
            return False

        last = self._bootstrapped_at.get(domain, 0.0)
        if not force and now - last < self.session_ttl_seconds:
            return True

        host = self._host_for(domain)
        url = f"https://www.{host}/"
        budget = self._proxy_retry_budget()
        last_exc: BaseException | None = None

        for attempt in range(1, budget + 1):
            session = self._get_session(domain)
            try:
                response = self._session_get(
                    session,
                    url,
                    headers=self.BOOTSTRAP_HEADERS,
                    timeout=20,
                )
            except Exception as exc:
                last_exc = exc
                if self._is_proxy_connect_error(exc):
                    if not self._rotate_proxy_after_connect_fail(domain, exc):
                        break
                    logger.info(
                        "Vinted bootstrap %s proxy retry %s/%s after %s",
                        domain,
                        attempt,
                        budget,
                        type(exc).__name__,
                    )
                    continue
                if isinstance(exc, RequestException):
                    status = 0
                    resp = getattr(exc, "response", None)
                    if resp is not None:
                        status = self._http_status(resp)
                    if status not in self.BLOCK_HTTP_STATUSES and status == 0:
                        text = str(exc)
                        for code in (403, 401, 404, 407, 451, 503):
                            if str(code) in text:
                                status = code
                                break
                    self._apply_block_cooldown(
                        domain,
                        status or 403,
                        base_seconds=self.DEFAULT_403_COOLDOWN_SECONDS,
                    )
                    logger.warning(
                        "Vinted session bootstrap failed for %s: %s",
                        host,
                        exc,
                    )
                    return False
                logger.warning(
                    "Vinted session bootstrap unexpected error for %s: %s",
                    host,
                    exc,
                )
                return False

            status = self._http_status(response)
            if status in self.BLOCK_HTTP_STATUSES:
                self._apply_block_cooldown(domain, status)
                logger.warning(
                    "Vinted session bootstrap HTTP %s for %s",
                    status,
                    host,
                )
                return False

            try:
                response.raise_for_status()
            except RequestException as exc:
                self._apply_block_cooldown(
                    domain, status or 0, base_seconds=self.DEFAULT_403_COOLDOWN_SECONDS
                )
                logger.warning(
                    "Vinted session bootstrap failed for %s: %s",
                    host,
                    exc,
                )
                return False

            self._apply_csrf_headers(session, domain)
            self._bootstrapped_at[domain] = time.monotonic()
            self._clear_block_streak(domain)
            return True

        self._apply_block_cooldown(
            domain,
            0,
            base_seconds=min(120.0, self.DEFAULT_403_COOLDOWN_SECONDS),
        )
        logger.warning(
            "Vinted session bootstrap proxy exhausted for %s after %s tries: %s",
            host,
            budget,
            last_exc,
        )
        return False

    def _params(
        self,
        keywords: list[str] | str | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        catalog_ids: str | None = None,
    ) -> dict[str, str | int | float]:
        if isinstance(keywords, str):
            keywords = [k for k in keywords.split() if k.strip()]
        keywords = list(keywords or [])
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
        try:
            with self._lock_for(domain):
                return self._fetch_raw_sync_locked(params, domain)
        except Exception as exc:
            if self._is_proxy_connect_error(exc):
                logger.warning(
                    "Vinted %s fetch aborted (proxy): %s", domain, exc
                )
                return []
            # curl_cffi / мережа — не валити scheduler ERROR traceback
            mod = type(exc).__module__ or ""
            name = type(exc).__name__
            if (
                "curl_cffi" in mod
                or name in {"CurlError", "RequestsError", "ProxyError", "ConnectionError"}
                or "curl: (" in str(exc).lower()
            ):
                logger.warning("Vinted %s fetch soft-fail (%s): %s", domain, name, exc)
                return []
            raise

    def _fetch_raw_sync_locked(
        self, params: dict[str, str | int | float], domain: str
    ) -> list[dict]:
        if self._is_cooling(domain):
            blocked_until = self._blocked_until.get(domain, 0.0)
            logger.info(
                "Vinted %s still in cooldown for %.1fs more, skipping poll",
                domain,
                blocked_until - time.monotonic(),
            )
            return []

        if not self._bootstrap_session(domain):
            return []

        # Як у браузері: спочатку document /catalog (cookies), потім XHR API.
        self._warm_catalog_page(domain, params)

        if _api_catalog_enabled():
            items = self._try_catalog_apis(domain, params)
            if items is not None:
                return items
        else:
            logger.info(
                "Vinted %s: VINTED_API_CATALOG=0 — skip JSON API, HTML/Playwright",
                domain,
            )

        return self._fetch_catalog_html_locked(params, domain)

    def _api_catalog_paths(self, host: str) -> list[str]:
        """Кілька URL — Vinted інколи 404 на одному, JSON на іншому варіанті."""
        base = f"https://www.{host}"
        return [
            f"{base}/api/v2/catalog/items",
            f"{base}/api/v2/catalog/items.json",
            f"{base}/api/v2/catalog/items/",
        ]

    def _warm_catalog_page(
        self, domain: str, params: dict[str, str | int | float]
    ) -> str | None:
        """GET /catalog як document — підтягує anon/CSRF перед API XHR."""
        try:
            session = self._get_session(domain)
            host = self._host_for(domain)
            query = self._catalog_query(params)
            catalog_url = f"https://www.{host}/catalog?{urlencode(query)}"
            headers = {
                **self.BOOTSTRAP_HEADERS,
                "Referer": f"https://www.{host}/",
                "Sec-Fetch-Site": "same-origin",
                "Accept-Language": self.ACCEPT_LANGUAGE.get(
                    domain, self.DEFAULT_HEADERS["Accept-Language"]
                ),
            }
            resp = self._session_get(
                session, catalog_url, headers=headers, timeout=45, allow_redirects=True
            )
            self._apply_csrf_headers(session, domain)
            body = getattr(resp, "text", None) or ""
            # Збережемо для HTML-fallback без другого важкого GET, якщо API впаде.
            self._last_catalog_html = getattr(self, "_last_catalog_html", {})
            if self._http_status(resp) == 200 and len(body) > 1000:
                self._last_catalog_html[domain] = body
                return body
        except Exception:
            logger.debug("Vinted catalog warm-up failed (%s)", domain, exc_info=True)
        return None

    def _try_catalog_apis(
        self, domain: str, params: dict[str, str | int | float]
    ) -> list[dict] | None:
        """Пробує кілька catalog API URL. None → потрібен HTML fallback."""
        host = self._host_for(domain)
        catalog_referer = f"https://www.{host}/catalog?{urlencode(self._catalog_query(params))}"

        def _do_one(api_url: str):
            if not self._bootstrap_session(domain):
                raise RuntimeError("bootstrap failed")
            sess = self._get_session(domain)
            hdrs = {
                **self._bearer_headers(sess),
                "Accept": "application/json, text/plain, */*",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": catalog_referer,
                "Origin": f"https://www.{host}",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            }
            return self._session_get(
                sess, api_url, params=params, headers=hdrs, timeout=20
            )

        last_status = 0
        for api_url in self._api_catalog_paths(host):
            try:
                response = self._fetch_with_proxy_retries(
                    domain, lambda u=api_url: _do_one(u)
                )
            except Exception as exc:
                if self._is_proxy_connect_error(exc):
                    logger.warning("Vinted API proxy exhausted (%s): %s", domain, exc)
                    return []
                raise
            if response is None:
                logger.warning(
                    "Vinted %s: усі проксі відмовили (часто 402 від провайдера). "
                    "Перевірте дані IP і завантажте актуальний ручний пул.",
                    domain,
                )
                return []

            status = self._http_status(response)
            last_status = status
            if status == 429:
                self._apply_429_cooldown(domain, response)
                return []

            if status in (401, 403) and not self._is_cooling(domain):
                logger.warning(
                    "Vinted API returned %s on %s; refreshing session once",
                    status,
                    api_url,
                )
                if self._bootstrap_session(domain, force=True):
                    self._warm_catalog_page(domain, params)
                    try:
                        response = _do_one(api_url)
                        status = self._http_status(response)
                        last_status = status
                    except Exception:
                        continue
                    if status == 429:
                        self._apply_429_cooldown(domain, response)
                        return []

            if status in self.BLOCK_HTTP_STATUSES:
                if status not in self.API_FALLBACK_STATUSES:
                    self._apply_block_cooldown(domain, status)
                    self._log_block_error(
                        domain,
                        "Vinted API blocked with HTTP %s for %s; cooling down",
                        status,
                        domain,
                    )
                    return []
                logger.info(
                    "Vinted API HTTP %s for %s (%s) — next URL / HTML fallback",
                    status,
                    domain,
                    api_url,
                )
                continue

            try:
                response.raise_for_status()
            except RequestException as exc:
                logger.warning("Vinted API request failed (%s)", exc)
                continue

            items = self._items_from_api_response(response, domain)
            if items is not None:
                for it in items:
                    if isinstance(it, dict):
                        it.setdefault("_source", "api")
                logger.info(
                    "Vinted API OK for %s via %s (%d items)",
                    domain,
                    api_url,
                    len(items),
                )
                return items
            logger.info(
                "Vinted API body unusable for %s via %s — try next",
                domain,
                api_url,
            )

        logger.warning(
            "Vinted API all URLs failed for %s (last_status=%s) — HTML fallback",
            domain,
            last_status or "?",
        )
        return None

    @staticmethod
    def _bearer_headers(session) -> dict[str, str]:
        cookies = getattr(session, "cookies", None)
        if cookies is None:
            return {}
        try:
            token = cookies.get("access_token_web")
        except Exception:
            token = None
        if not token:
            return {}
        return {"Authorization": f"Bearer {token}"}

    def _items_from_api_response(self, response, domain: str) -> list[dict] | None:
        """Повертає list при валідному JSON; None — треба HTML fallback
        (без cooldown: 404/HTML-помилка API зараз звична)."""
        body = (getattr(response, "text", None) or "").strip()
        status = self._http_status(response)
        if not body:
            logger.warning(
                "Vinted API empty body for %s (status=%s)",
                domain,
                status or "?",
            )
            return None

        ctype = (response.headers.get("Content-Type") or "").lower()
        if "json" not in ctype and not body.startswith(("{", "[")):
            logger.warning(
                "Vinted API non-JSON for %s (status=%s, ctype=%r, head=%r)",
                domain,
                status or "?",
                ctype,
                body[:120],
            )
            return None

        try:
            data = response.json()
        except ValueError:
            logger.warning(
                "Vinted API JSON decode failed for %s (status=%s, head=%r)",
                domain,
                status or "?",
                body[:120],
            )
            return None

        self._clear_block_streak(domain)
        items = data.get("items", [])
        return items if isinstance(items, list) else []

    def _catalog_query(self, params: dict[str, str | int | float]) -> list[tuple[str, str]]:
        query: list[tuple[str, str]] = [
            ("order", str(params.get("order", "newest_first"))),
        ]
        if "search_text" in params and params["search_text"] not in (None, ""):
            query.append(("search_text", str(params["search_text"])))
        if "price_from" in params and params["price_from"] is not None:
            query.append(("price_from", str(params["price_from"])))
        if "price_to" in params and params["price_to"] is not None:
            query.append(("price_to", str(params["price_to"])))
        catalog_ids = params.get("catalog_ids")
        if catalog_ids:
            for part in str(catalog_ids).split(","):
                cid = part.strip()
                if cid:
                    query.append(("catalog[]", cid))
        return query

    def _fetch_catalog_html_locked(
        self, params: dict[str, str | int | float], domain: str
    ) -> list[dict]:
        host = self._host_for(domain)
        query = self._catalog_query(params)
        catalog_url = f"https://www.{host}/catalog?{urlencode(query)}"

        # Повторно використати warm-up HTML, якщо вже тягнули перед API.
        cached = (getattr(self, "_last_catalog_html", {}) or {}).get(domain)
        if cached:
            items = self._parse_catalog_body(
                cached, host=host, domain=domain, catalog_url=catalog_url, source="warm"
            )
            if items:
                self._clear_block_streak(domain)
                return items

        session = self._get_session(domain)
        headers = {
            **self.BOOTSTRAP_HEADERS,
            "Referer": f"https://www.{host}/",
            "Sec-Fetch-Site": "same-origin",
            "Accept-Language": self.ACCEPT_LANGUAGE.get(
                domain, self.DEFAULT_HEADERS["Accept-Language"]
            ),
        }

        try:
            response = self._session_get(
                session, catalog_url, headers=headers, timeout=60, allow_redirects=True
            )
        except RequestException as exc:
            self._apply_block_cooldown(domain, 0)
            self._log_block_error(
                domain, "Vinted HTML catalog request failed: %s", exc
            )
            return []

        status = self._http_status(response)
        if status == 429:
            self._apply_429_cooldown(domain, response)
            return []
        if status in self.BLOCK_HTTP_STATUSES or status >= 400:
            self._apply_block_cooldown(domain, status)
            self._log_block_error(
                domain,
                "Vinted HTML catalog blocked with HTTP %s for %s; cooling down",
                status,
                domain,
            )
            return []

        body = getattr(response, "text", None) or ""
        items = self._parse_catalog_body(
            body, host=host, domain=domain, catalog_url=catalog_url, source="curl"
        )
        if items:
            self._clear_block_streak(domain)
            return items

        # DC IP часто отримує «порожній» SSR (200, без ItemBox). Playwright
        # інколи бачить ту ж сторінку, що браузер — пробуємо перед cooldown.
        if _playwright_catalog_enabled():
            pw_html = self._catalog_html_via_playwright(catalog_url, domain)
            if pw_html:
                items = self._parse_catalog_body(
                    pw_html,
                    host=host,
                    domain=domain,
                    catalog_url=catalog_url,
                    source="playwright",
                )
                if items:
                    self._clear_block_streak(domain)
                    if hasattr(self, "_soft_rotate_tried"):
                        self._soft_rotate_tried.pop(domain, None)
                    return items

        marker_count = body.count("product-item-id-")
        title_m = re.search(r"<title[^>]*>([^<]+)", body, re.I)
        page_title = (title_m.group(1).strip() if title_m else "")[:80]
        low = body.lower()
        soft_block = marker_count == 0 and (
            "datadome" in low
            or "captcha" in low
            or "just a moment" in low
            or len(body) < 50_000
        )
        logger.warning(
            "Vinted HTML catalog 0 items for %s via curl "
            "(status=%s body_len=%s markers=%s title=%r url=%s). "
            "Ймовірно soft-block IP — поставте VINTED_HTTP_PROXY (residential) "
            "або VINTED_PLAYWRIGHT_CATALOG=1.",
            domain,
            status or "?",
            len(body),
            marker_count,
            page_title,
            catalog_url,
        )
        if soft_block:
            # Один раз: mark_bad поточного + новий проксі, без довгого cooldown
            if not hasattr(self, "_soft_rotate_tried"):
                self._soft_rotate_tried = {}
            if not self._soft_rotate_tried.get(domain):
                self._soft_rotate_tried[domain] = True
                self._mark_proxy_bad(domain, seconds=180.0)
                self._drop_session(domain)
                logger.info(
                    "Vinted %s soft-block: rotate proxy once before cooldown",
                    domain,
                )
                try:
                    session = self._get_session(domain)
                    response = self._session_get(
                        session,
                        catalog_url,
                        headers=headers,
                        timeout=45,
                        allow_redirects=True,
                    )
                    body2 = getattr(response, "text", None) or ""
                    items2 = self._parse_catalog_body(
                        body2,
                        host=host,
                        domain=domain,
                        catalog_url=catalog_url,
                        source="curl_rotate",
                    )
                    if items2:
                        self._clear_block_streak(domain)
                        self._soft_rotate_tried.pop(domain, None)
                        return items2
                except Exception:
                    logger.debug(
                        "Vinted %s soft-block rotate retry failed",
                        domain,
                        exc_info=True,
                    )
            self._apply_soft_block_cooldown(domain, status or 0)
            self._log_block_error(
                domain,
                "Vinted HTML catalog soft-block for %s (markers=0, len=%s); cooling down",
                domain,
                len(body),
            )
        return []

    def _parse_catalog_body(
        self,
        body: str,
        *,
        host: str,
        domain: str,
        catalog_url: str,
        source: str,
    ) -> list[dict]:
        if not (body or "").strip():
            return []

        # 1) Embedded JSON (найближче до API: user / created_at_ts)
        embedded = self.extract_embedded_catalog_items(body)
        if embedded:
            for it in embedded:
                it["_source"] = "html_embedded"
                self._normalize_html_item_urls(it, host=host)
            logger.info(
                "Vinted HTML embedded JSON for %s: %d item(s) via %s",
                domain,
                len(embedded),
                source,
            )
            return embedded

        # 2) ItemBox DOM / regex
        items = self.parse_catalog_html(body, host=host, domain=domain)
        if not items and "product-item-id-" in body:
            items = self.parse_catalog_html_regex(body, host=host, domain=domain)
            if items:
                logger.info(
                    "Vinted HTML regex parser recovered %d item(s) (%s)",
                    len(items),
                    source,
                )
        for it in items:
            it["_source"] = "html_itembox"
        if items:
            logger.info(
                "Vinted HTML catalog fallback for %s: %d item(s) via %s",
                domain,
                len(items),
                source,
            )
        return items

    @staticmethod
    def _normalize_html_item_urls(item: dict, *, host: str) -> None:
        url = item.get("url") or ""
        item_id = str(item.get("id") or "")
        if url.startswith("/"):
            item["url"] = f"https://www.{host}{url.split('?', 1)[0]}"
        elif not url and item_id:
            item["url"] = f"https://www.{host}/items/{item_id}"

    @classmethod
    def extract_embedded_catalog_items(cls, html: str) -> list[dict]:
        """Шукає масиви items у SSR (Next/JSON blobs + Flight) — багатші за ItemBox."""
        if not html or ('"items"' not in html and '\\"items\\"' not in html):
            return []
        candidates: list[dict] = []
        seen: set[str] = set()

        def _take(arr: list) -> None:
            for obj in arr:
                if not isinstance(obj, dict):
                    continue
                item_id = obj.get("id")
                if item_id is None:
                    continue
                sid = str(item_id)
                if sid in seen:
                    continue
                # мінімальна схожість на catalog item
                if not (obj.get("title") or obj.get("url") or obj.get("photo") or obj.get("price")):
                    continue
                seen.add(sid)
                candidates.append(obj)

        def _walk(node, depth: int = 0) -> None:
            if depth > 12 or node is None:
                return
            if isinstance(node, dict):
                items = node.get("items")
                if isinstance(items, list) and items and isinstance(items[0], dict):
                    if "id" in items[0]:
                        _take(items)
                for v in node.values():
                    _walk(v, depth + 1)
            elif isinstance(node, list) and depth < 4:
                for v in node[:50]:
                    _walk(v, depth + 1)

        # __NEXT_DATA__
        m = re.search(
            r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
            html,
            re.I | re.S,
        )
        if m:
            try:
                _walk(json.loads(m.group(1)))
            except (ValueError, TypeError):
                pass
        if candidates:
            return candidates

        # type="application/json" scripts
        for sm in re.finditer(
            r'<script[^>]+type=["\']application/json["\'][^>]*>(.*?)</script>',
            html,
            re.I | re.S,
        ):
            raw = (sm.group(1) or "").strip()
            if '"items"' not in raw or len(raw) < 50:
                continue
            try:
                _walk(json.loads(raw))
            except (ValueError, TypeError):
                continue
            if candidates:
                return candidates

        # Sliding raw_decode на "items":[ (у сирому HTML і в Flight-чанках)
        dec = json.JSONDecoder()
        sources = [html]
        if "__next_f" in html:
            sources.extend(cls._iter_flight_chunks(html))
        for src in sources:
            for m in re.finditer(r'"items"\s*:\s*\[', src):
                start = m.end() - 1
                chunk = src[start : start + 2_000_000]
                try:
                    arr, _ = dec.raw_decode(chunk)
                except (ValueError, TypeError):
                    continue
                if isinstance(arr, list) and arr and isinstance(arr[0], dict) and "id" in arr[0]:
                    _take(arr)
                    if len(candidates) >= 5:
                        break
            if candidates:
                break
        return candidates

    def _catalog_html_via_playwright(self, catalog_url: str, domain: str) -> str:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.warning(
                "VINTED_PLAYWRIGHT_CATALOG set but playwright not installed"
            )
            return ""

        # Короткий бюджет: раніше 60+20+4с тримало domain lock і душило пости.
        try:
            goto_ms = int(os.getenv("VINTED_PLAYWRIGHT_GOTO_MS", "15000").strip() or "15000")
        except ValueError:
            goto_ms = 15_000
        try:
            sel_ms = int(
                os.getenv("VINTED_PLAYWRIGHT_SELECTOR_MS", "8000").strip() or "8000"
            )
        except ValueError:
            sel_ms = 8_000

        locale = {
            "de": "de-DE",
            "fr": "fr-FR",
            "uk": "en-GB",
            "us": "en-US",
            "es": "es-ES",
            "it": "it-IT",
            "pl": "pl-PL",
        }.get(domain, "de-DE")
        proxy = self._current_proxy_url()
        launch_kwargs: dict = {"headless": True}
        if proxy:
            launch_kwargs["proxy"] = self._playwright_proxy(proxy)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context(
                    locale=locale,
                    user_agent=self.DEFAULT_HEADERS["User-Agent"],
                    viewport={"width": 1365, "height": 900},
                )
                page = context.new_page()
                page.goto(
                    catalog_url, wait_until="domcontentloaded", timeout=goto_ms
                )
                try:
                    page.wait_for_selector(
                        '[data-testid^="product-item-id-"]', timeout=sel_ms
                    )
                except Exception:
                    page.wait_for_timeout(800)
                html = page.content()
                context.close()
                browser.close()
            logger.info(
                "Vinted Playwright catalog: len=%s markers=%s",
                len(html or ""),
                (html or "").count("product-item-id-"),
            )
            return html or ""
        except Exception:
            logger.exception("Vinted Playwright catalog fetch failed")
            return ""

    @classmethod
    def parse_catalog_html(
        cls, html: str, host: str = "vinted.de", domain: str = "de"
    ) -> list[dict]:
        """SSR ItemBox → псевдо-JSON як у /api/v2/catalog/items."""
        soup = BeautifulSoup(html, "html.parser")
        currency = cls.DOMAIN_CURRENCY.get(domain, "EUR")
        seen: set[str] = set()
        items: list[dict] = []

        for box in soup.find_all(attrs={"data-testid": cls.ITEM_BOX_TESTID_RE}):
            testid = box.get("data-testid") or ""
            match = cls.ITEM_BOX_TESTID_RE.match(testid)
            if not match:
                continue
            item_id = match.group(1)
            if item_id in seen:
                continue
            seen.add(item_id)

            link = box.find(
                "a", attrs={"data-testid": f"product-item-id-{item_id}--overlay-link"}
            )
            if link is None:
                link = box.find("a", href=re.compile(r"/items/"))
            href = (link.get("href") if link else "") or ""
            if href.startswith("/"):
                url = f"https://www.{host}{href.split('?', 1)[0]}"
            elif href.startswith("http"):
                url = href.split("?", 1)[0]
            else:
                url = f"https://www.{host}/items/{item_id}"

            title_raw = ""
            if link is not None:
                title_raw = (link.get("title") or "").strip()
            img = box.find(
                "img",
                attrs={"data-testid": f"product-item-id-{item_id}--image--img"},
            )
            if img is None:
                img = box.find("img")
            image_url = (img.get("src") if img else "") or ""
            if not title_raw and img is not None:
                title_raw = (img.get("alt") or "").strip()
            title = cls._title_from_itembox_label(title_raw) or f"Item {item_id}"

            price_el = box.find(
                attrs={"data-testid": f"product-item-id-{item_id}--price-text"}
            )
            price_text = (
                price_el.get_text(" ", strip=True) if price_el else ""
            ) or title_raw
            amount = cls._parse_price_amount(price_text)

            # Relative time у ItemBox (не завжди є в SSR)
            created_ts = None
            for time_el in box.find_all(
                attrs={"data-testid": re.compile(rf"product-item-id-{item_id}.*(?:time|created|date)", re.I)}
            ):
                created_ts = parse_relative_listed_age(time_el.get_text(" ", strip=True))
                if created_ts:
                    break
            if created_ts is None:
                created_ts = parse_relative_listed_age(box.get_text(" ", strip=True)[:200])

            item: dict = {
                "id": item_id,
                "title": title,
                "url": url,
                "price": {"amount": f"{amount:.2f}", "currency_code": currency},
                "photo": {"url": image_url, "full_size_url": image_url},
            }
            if created_ts is not None:
                item["created_at_ts"] = created_ts
            items.append(item)
        return items

    @classmethod
    def parse_catalog_html_regex(
        cls, html: str, host: str = "vinted.de", domain: str = "de"
    ) -> list[dict]:
        """Fallback без BeautifulSoup — якщо DOM-парсер 0, а маркери в сирому HTML є."""
        currency = cls.DOMAIN_CURRENCY.get(domain, "EUR")
        ids = list(
            dict.fromkeys(re.findall(r'data-testid="product-item-id-(\d+)"', html))
        )
        items: list[dict] = []
        for item_id in ids:
            title_m = re.search(
                rf'data-testid="product-item-id-{item_id}--overlay-link"[^>]*\btitle="([^"]*)"',
                html,
            ) or re.search(
                rf'\btitle="([^"]*)"[^>]*data-testid="product-item-id-{item_id}--overlay-link"',
                html,
            )
            href_m = re.search(
                rf'data-testid="product-item-id-{item_id}--overlay-link"[^>]*\bhref="([^"]*)"',
                html,
            ) or re.search(
                rf'\bhref="([^"]*)"[^>]*data-testid="product-item-id-{item_id}--overlay-link"',
                html,
            )
            img_m = re.search(
                rf'data-testid="product-item-id-{item_id}--image--img"[^>]*\bsrc="([^"]*)"',
                html,
            ) or re.search(
                rf'\bsrc="([^"]*)"[^>]*data-testid="product-item-id-{item_id}--image--img"',
                html,
            )
            price_m = re.search(
                rf'data-testid="product-item-id-{item_id}--price-text"[^>]*>([^<]+)',
                html,
            )
            title_raw = (title_m.group(1) if title_m else "").strip()
            href = (href_m.group(1) if href_m else "").strip()
            image_url = (img_m.group(1) if img_m else "").strip()
            price_text = (price_m.group(1) if price_m else "").strip() or title_raw
            if href.startswith("/"):
                url = f"https://www.{host}{href.split('?', 1)[0]}"
            elif href.startswith("http"):
                url = href.split("?", 1)[0]
            else:
                url = f"https://www.{host}/items/{item_id}"
            items.append(
                {
                    "id": item_id,
                    "title": cls._title_from_itembox_label(title_raw) or f"Item {item_id}",
                    "url": url,
                    "price": {
                        "amount": f"{cls._parse_price_amount(price_text):.2f}",
                        "currency_code": currency,
                    },
                    "photo": {"url": image_url, "full_size_url": image_url},
                }
            )
        return items

    @classmethod
    def _title_from_itembox_label(cls, label: str) -> str:
        text = (label or "").strip()
        if not text:
            return ""
        # "Nike sneakers, Marke: Nike, Zustand: …, 14.00 €, 15.40 €"
        for sep in (
            ", Marke:",
            ", marke:",
            ", Brand:",
            ", brand:",
            ", Zustand:",
            ", Size:",
            ", Größe:",
        ):
            if sep in text:
                return text.split(sep, 1)[0].strip()
        # відрізати хвіст із ціною (£12 / 12 €)
        cut = cls.PRICE_IN_TEXT_RE.search(text)
        if cut and cut.start() > 3:
            return text[: cut.start()].rstrip(" ,")
        return text

    @classmethod
    def _parse_price_amount(cls, text: str) -> float:
        raw_text = text or ""
        match = cls.PRICE_IN_TEXT_RE.search(raw_text)
        raw = None
        if match:
            raw = match.group("pre_amt") or match.group("post_amt")
        if not raw:
            bare = cls.BARE_PRICE_RE.search(raw_text)
            if bare:
                raw = bare.group(1)
        if not raw:
            return 0.0
        raw = raw.replace(",", ".")
        try:
            return float(raw)
        except ValueError:
            return 0.0

    def _apply_429_cooldown(self, domain: str, response) -> None:
        wait = self.DEFAULT_429_COOLDOWN_SECONDS
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            try:
                wait = max(float(retry_after), 1.0)
            except ValueError:
                pass
        streak = self._block_streak.get(domain, 0) + 1
        self._block_streak[domain] = streak
        self._blocked_until[domain] = time.monotonic() + wait
        if wait >= getattr(self, "reseed_after_cooldown_seconds", 120.0):
            if not hasattr(self, "_reseed_pending"):
                self._reseed_pending = {}
            self._reseed_pending[domain] = True
        logger.warning(
            "Vinted API 429 for %s; cooling down for %.1fs (Retry-After=%r)",
            domain,
            wait,
            retry_after,
        )

    def consume_reseed_pending(self, domain: str) -> bool:
        """True один раз після довгого block, коли домен уже не в cooldown.

        Scheduler сіє dedupe поточною видачею замість спаму backlog.
        """
        if self._is_cooling(domain):
            return False
        pending = getattr(self, "_reseed_pending", None)
        if not pending:
            return False
        return bool(pending.pop(domain, False))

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

    @staticmethod
    def _coerce_ts(value) -> float | None:
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            ts = float(value)
            # ms → s
            if ts > 1e12:
                ts /= 1000.0
            return ts if ts > 0 else None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                num = float(text)
                if num > 1e12:
                    num /= 1000.0
                if num > 1e9:
                    return num
            except ValueError:
                pass
            # ISO-8601: 2024-01-15T12:34:56+00:00 / …Z
            try:
                from datetime import datetime, timezone

                normalized = text.replace("Z", "+00:00")
                dt = datetime.fromisoformat(normalized)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                return None
        return None

    @classmethod
    def _published_at_ts(cls, raw: dict) -> float | None:
        """Час виставлення лоту з catalog/detail JSON.

        Пріоритет:
          1) created_at_ts / created_at — час публікації (те, що UI Vinted
             показує як «щойно» / «N хв»).
          2) photo.*timestamp — лише fallback: фото часто вантажать РАНІШЕ
             за publish → завищений вік → фальшиві «9 хв» і Skip stale
             при ITEM_MAX_AGE_MINUTES=5.
        """
        for key in ("created_at_ts", "created_at"):
            ts = cls._coerce_ts(raw.get(key))
            if ts is not None:
                return ts

        photo = raw.get("photo")
        if isinstance(photo, dict):
            hr = photo.get("high_resolution")
            if isinstance(hr, dict):
                ts = cls._coerce_ts(hr.get("timestamp"))
                if ts is not None:
                    return ts
            ts = cls._coerce_ts(photo.get("timestamp"))
            if ts is not None:
                return ts
        return None

    @staticmethod
    def _seller_meta(raw: dict) -> dict:
        user = raw.get("user")
        if not isinstance(user, dict):
            user = raw.get("seller")
        if not isinstance(user, dict):
            return {}
        keys_of_interest = (
            "id",
            "login",
            "feedback_count",
            "positive_feedback_count",
            "neutral_feedback_count",
            "negative_feedback_count",
            "feedback_reputation",
            "feedback_rating",
            "feedback_score",
            "rating",
            "rating_value",
            "average_rating",
            "feedback",
            "reputation",
            "created_at",
            "created_at_ts",
            "account_created_ts",
            "member_since",
            "item_count",
            "is_account_banned",
            "is_deleted",
            "verification",
            "business",
        )
        meta = {k: user.get(k) for k in keys_of_interest if k in user}
        meta["_user_keys"] = sorted(user.keys())
        return meta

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

        published_at_ts = self._published_at_ts(raw)
        seller_meta = self._seller_meta(raw)
        seen_at = time.time()

        if _latency_log_enabled() and published_at_ts is not None:
            try:
                from debug_dump import append_jsonl

                append_jsonl(
                    "vinted_latency.jsonl",
                    {
                        "item_id": item_id,
                        "published_at_ts": published_at_ts,
                        "seen_at_ts": seen_at,
                        "lag_seconds": round(seen_at - published_at_ts, 1),
                        "seller": {
                            k: seller_meta.get(k)
                            for k in (
                                "id",
                                "feedback_count",
                                "created_at_ts",
                                "created_at",
                            )
                            if k in seller_meta
                        },
                        "seller_user_keys": seller_meta.get("_user_keys", []),
                    },
                )
            except Exception:
                logger.debug("vinted latency dump failed", exc_info=True)

        return Item(
            platform="vinted",
            item_id=item_id,
            title=raw.get("title", ""),
            price=price,
            currency=currency,
            url=url,
            image_url=image_url,
            published_at_ts=published_at_ts,
            seller_meta={k: v for k, v in seller_meta.items() if k != "_user_keys"},
        )

    def _get_seller_cache(self) -> VintedSellerCache:
        cache = getattr(self, "_seller_cache", None)
        if cache is None:
            cache = VintedSellerCache()
            self._seller_cache = cache
        return cache

    def _domain_for_item(self, item: Item) -> str:
        url = item.url or ""
        for code, host in self.DOMAIN_HOSTS.items():
            if host in url:
                return code
        return self.DEFAULT_DOMAIN

    def apply_cached_seller_meta(self, item: Item) -> bool:
        """Підтягує закешований профіль продавця за user.id без HTTP-запиту."""
        if item.platform != "vinted":
            return False
        meta = item.seller_meta or {}
        uid = meta.get("id")
        if uid in (None, ""):
            return False
        domain = self._domain_for_item(item)
        cached, is_miss = self._get_seller_cache().get(domain, uid)
        if cached:
            merged = dict(meta)
            for k, v in cached.items():
                if v is not None and k not in merged:
                    merged[k] = v
            item.seller_meta = merged
        return cached is not None or is_miss

    def _api_endpoint_blocked(self, store_attr: str, domain: str) -> bool:
        store = getattr(self, store_attr, None)
        if not store:
            return False
        return time.monotonic() < store.get(domain, 0.0)

    def _mark_api_endpoint_blocked(
        self, store_attr: str, domain: str, seconds: float = 600.0
    ) -> None:
        store = getattr(self, store_attr, None)
        if store is None:
            store = {}
            setattr(self, store_attr, store)
        store[domain] = time.monotonic() + seconds

    def _wait_user_lookup_budget(self, domain: str) -> None:
        """Плавний інтервал між запитами профілю продавця, щоб не тригерити Datadome."""
        try:
            min_gap = float(
                os.getenv("VINTED_USER_LOOKUP_MIN_INTERVAL_SECONDS", "0.5").strip()
                or "0.5"
            )
        except ValueError:
            min_gap = 0.5
        if min_gap <= 0:
            return
        lock = getattr(self, "_user_lookup_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._user_lookup_lock = lock
        with lock:
            last_map = getattr(self, "_last_user_lookup_at", None)
            if last_map is None:
                last_map = {}
                self._last_user_lookup_at = last_map
            now = time.monotonic()
            wait = min_gap - (now - last_map.get(domain, 0.0))
            if wait > 0:
                time.sleep(min(wait, 5.0))
            last_map[domain] = time.monotonic()

    @staticmethod
    def _seller_filters_active() -> bool:
        return (
            _truthy_default_on("VINTED_SELLER_RATING_FILTER_ENABLED")
            or _truthy_default_on("SELLER_MIN_ACCOUNT_AGE_ENABLED")
            or _truthy_default_on("VINTED_SKIP_ZERO_FEEDBACK")
            or bool(os.getenv("VINTED_MIN_SELLER_FEEDBACK", "").strip())
        )

    async def fetch_detail(self, item: Item) -> Item:
        """Збагачує Vinted-лоти (published_at + повний seller_meta) з мінімумом запитів.

        1) Спершу перевіряє SellerCache за user.id (0 HTTP).
        2) Якщо немає published_at або бракує полів продавця (відгуки/рейтинг/вік) —
           підтягує /api/v2/items/{id}/details або HTML /items/{id} за 1 запит.
        3) Якщо після сторінки лоту досі бракує created_at/відгуків і відомий user.id —
           один раз за 24 год підтягує /api/v2/users/{id} або /member/{id} та кешує.
        """
        if item.platform != "vinted":
            return item
        if not _env_truthy("VINTED_HTML_ENRICH", "1"):
            return item

        self.apply_cached_seller_meta(item)

        has_pub = item.published_at_ts is not None
        raw_need_seller = os.getenv("VINTED_HTML_ENRICH_NEED_SELLER")
        if raw_need_seller is not None and raw_need_seller.strip() != "":
            need_seller = _env_truthy("VINTED_HTML_ENRICH_NEED_SELLER", "1")
        else:
            need_seller = self._seller_filters_active()

        has_seller = has_complete_vinted_seller_meta(item.seller_meta)
        uid = (item.seller_meta or {}).get("id")
        if uid not in (None, "") and not has_seller:
            _, is_miss = self._get_seller_cache().get(
                self._domain_for_item(item), uid
            )
            if is_miss:
                # Недавній miss для цього продавця — не повторюємо без потреби
                has_seller = True

        if has_pub and (has_seller or not need_seller):
            return item
        try:
            return await asyncio.to_thread(self._enrich_item_sync, item)
        except Exception:
            logger.debug(
                "Vinted fetch_detail enrich failed for %s", item.item_id, exc_info=True
            )
            return item

    def _remember_seller_from_item(self, domain: str, item: Item) -> None:
        meta = item.seller_meta or {}
        uid = meta.get("id")
        if uid in (None, ""):
            return
        if (
            parse_feedback_count(meta) is not None
            or parse_seller_rating(meta) is not None
            or parse_account_created_ts(meta) is not None
        ):
            self._get_seller_cache().put(domain, uid, meta, is_miss=False)

    def _enrich_item_sync(self, item: Item) -> Item:
        domain = self._domain_for_item(item)
        if self._is_cooling(domain):
            return item
        if not self._bootstrap_session(domain):
            return item

        session = self._get_session(domain)
        host = self._host_for(domain)
        item_id = item.item_id
        cache = self._get_seller_cache()

        self.apply_cached_seller_meta(item)

        need_pub = item.published_at_ts is None
        need_seller = not has_complete_vinted_seller_meta(item.seller_meta)
        has_uid = bool((item.seller_meta or {}).get("id"))
        has_item_stats = (
            parse_feedback_count(item.seller_meta) is not None
            and (
                parse_seller_rating(item.seller_meta) is not None
                or parse_feedback_count(item.seller_meta) == 0
            )
        )

        # 1) Item details API + Item HTML (лише якщо бракує published_at або user.id / item-stats)
        if need_pub or (need_seller and (not has_uid or not has_item_stats)):
            details_fetched_ok = False
            if _api_catalog_enabled() and not self._api_endpoint_blocked(
                "_details_api_blocked_until", domain
            ):
                details_url = f"https://www.{host}/api/v2/items/{item_id}/details"
                try:
                    resp = self._session_get(
                        session,
                        details_url,
                        headers={
                            **self._bearer_headers(session),
                            "Accept": "application/json, text/plain, */*",
                            "Referer": item.url or f"https://www.{host}/items/{item_id}",
                            "X-Requested-With": "XMLHttpRequest",
                        },
                        timeout=8,
                    )
                    status = self._http_status(resp)
                    if status == 200:
                        data = resp.json()
                        node = data.get("item") if isinstance(data, dict) else None
                        if isinstance(node, dict):
                            self._merge_enrichment(item, node)
                            self._remember_seller_from_item(domain, item)
                            details_fetched_ok = True
                    elif status == 429:
                        self._apply_429_cooldown(domain, resp)
                        return item
                    elif status in (401, 403, 404):
                        self._mark_api_endpoint_blocked(
                            "_details_api_blocked_until", domain, 600.0
                        )
                except Exception:
                    logger.debug(
                        "Vinted details API enrich miss %s", item_id, exc_info=True
                    )

            # Перевіряємо чи досі потрібна HTML сторінка лоту
            still_need_pub = item.published_at_ts is None
            still_need_uid_or_stats = (
                not has_complete_vinted_seller_meta(item.seller_meta)
                and (
                    not (item.seller_meta or {}).get("id")
                    or parse_feedback_count(item.seller_meta) is None
                )
            )
            if not details_fetched_ok and (still_need_pub or still_need_uid_or_stats):
                page_url = item.url or f"https://www.{host}/items/{item_id}"
                try:
                    resp = self._session_get(
                        session,
                        page_url,
                        headers={
                            **self.BOOTSTRAP_HEADERS,
                            "Referer": f"https://www.{host}/catalog",
                            "Sec-Fetch-Site": "same-origin",
                        },
                        timeout=12,
                        allow_redirects=True,
                    )
                    status = self._http_status(resp)
                    if status == 429:
                        self._apply_429_cooldown(domain, resp)
                        return item
                    if status == 200:
                        body = getattr(resp, "text", None) or ""
                        patch = self._enrichment_from_item_html(body)
                        if patch:
                            self._merge_enrichment(item, patch)
                            self._remember_seller_from_item(domain, item)
                except Exception:
                    logger.debug(
                        "Vinted item HTML enrich miss %s", item_id, exc_info=True
                    )

        # 2) Якщо продавець уже завідомо провалює фільтр (напр. < 2 відгуків або < 2.0 зірок) —
        #    не витрачаємо додатковий запит на профіль.
        if should_skip_seller("vinted", item.seller_meta):
            return item

        # 3) Якщо продавець досі неповний (напр., бракує created_at),
        #    тягнемо профіль продавця 1 раз на 24 год і кешуємо по user.id.
        self.apply_cached_seller_meta(item)
        uid = (item.seller_meta or {}).get("id")
        if (
            uid not in (None, "")
            and not has_complete_vinted_seller_meta(item.seller_meta)
            and not self._is_cooling(domain)
            and not self._api_endpoint_blocked("_users_api_blocked_until", domain)
        ):
            _, is_miss = cache.get(domain, uid)
            if not is_miss:
                self._enrich_seller_profile_sync(
                    item=item,
                    session=session,
                    domain=domain,
                    host=host,
                    user_id=str(uid),
                )
        return item

    def _enrich_seller_profile_sync(
        self,
        *,
        item: Item,
        session,
        domain: str,
        host: str,
        user_id: str,
    ) -> None:
        cache = self._get_seller_cache()
        self._wait_user_lookup_budget(domain)

        # 2a) JSON /api/v2/users/{user_id}
        if _api_catalog_enabled() and not self._api_endpoint_blocked(
            "_users_api_blocked_until", domain
        ):
            user_url = f"https://www.{host}/api/v2/users/{user_id}"
            try:
                resp = self._session_get(
                    session,
                    user_url,
                    headers={
                        **self._bearer_headers(session),
                        "Accept": "application/json, text/plain, */*",
                        "Referer": item.url or f"https://www.{host}/items/{item.item_id}",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    timeout=6,
                )
                status = self._http_status(resp)
                if status == 200:
                    data = resp.json()
                    user_node = data.get("user") if isinstance(data, dict) else None
                    if isinstance(user_node, dict):
                        self._merge_enrichment(item, {"user": user_node})
                        cache.put(domain, user_id, item.seller_meta or {}, is_miss=False)
                        if has_complete_vinted_seller_meta(item.seller_meta):
                            return
                elif status == 429:
                    # Не морозимо весь домен каталогу через secondary user lookup
                    self._mark_api_endpoint_blocked(
                        "_users_api_blocked_until", domain, 120.0
                    )
                    cache.put(domain, user_id, item.seller_meta or {}, is_miss=True)
                    return
                elif status in (401, 403, 404):
                    self._mark_api_endpoint_blocked(
                        "_users_api_blocked_until", domain, 600.0
                    )
            except Exception:
                logger.debug(
                    "Vinted user API enrich miss user=%s", user_id, exc_info=True
                )

        # 2b) HTML /member/{user_id} — лише якщо явно увімкнено VINTED_MEMBER_HTML_LOOKUP=1
        #     (на сучасному Vinted у DOM /member/{id} немає "Mitglied seit").
        if (
            _env_truthy("VINTED_MEMBER_HTML_LOOKUP", "0")
            and not has_complete_vinted_seller_meta(item.seller_meta)
        ):
            member_url = f"https://www.{host}/member/{user_id}"
            try:
                resp = self._session_get(
                    session,
                    member_url,
                    headers={
                        **self.BOOTSTRAP_HEADERS,
                        "Referer": item.url or f"https://www.{host}/items/{item.item_id}",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    timeout=10,
                    allow_redirects=True,
                )
                status = self._http_status(resp)
                if status == 429:
                    self._mark_api_endpoint_blocked(
                        "_users_api_blocked_until", domain, 120.0
                    )
                    cache.put(domain, user_id, item.seller_meta or {}, is_miss=True)
                    return
                if status == 200:
                    body = getattr(resp, "text", None) or ""
                    user_patch = self._extract_user_from_member_html(
                        body, user_id=user_id
                    )
                    if user_patch:
                        self._merge_enrichment(item, {"user": user_patch})
                        cache.put(domain, user_id, item.seller_meta or {}, is_miss=False)
                        return
            except Exception:
                logger.debug(
                    "Vinted member HTML enrich miss user=%s", user_id, exc_info=True
                )

        # Записуємо результат (або короткий miss, щоб не довбити профіль на кожному лоті)
        got_any = (
            parse_account_created_ts(item.seller_meta) is not None
            or parse_feedback_count(item.seller_meta) is not None
        )
        cache.put(
            domain,
            user_id,
            item.seller_meta or {},
            is_miss=not got_any,
        )

    @staticmethod
    def _merge_enrichment(item: Item, node: dict) -> Item:
        pub = VintedParser._published_at_ts(node)
        if pub is not None and item.published_at_ts is None:
            item.published_at_ts = pub
        meta = VintedParser._seller_meta(node)
        if meta:
            merged = dict(item.seller_meta or {})
            for k, v in meta.items():
                if k == "_user_keys":
                    continue
                if v is not None and (k not in merged or merged[k] in (None, "")):
                    merged[k] = v
            item.seller_meta = merged
        return item

    @classmethod
    def _iter_flight_chunks(cls, html: str) -> list[str]:
        """Витягує текстові Flight-чанки Next.js (`self.__next_f.push([1,"..."])`)."""
        if "__next_f" not in html:
            return []
        dec = json.JSONDecoder()
        chunks: list[str] = []
        for m in re.finditer(r'__next_f\.push\(\[\s*\d+\s*,\s*"', html):
            str_start = m.end() - 1
            try:
                decoded, _ = dec.raw_decode(html[str_start : str_start + 2_000_000])
            except (ValueError, TypeError):
                continue
            if isinstance(decoded, str) and decoded:
                chunks.append(decoded)
        return chunks

    @classmethod
    def _raw_decode_key_objects(
        cls, text: str, key: str, *, max_scan: int = 200_000
    ) -> list[dict]:
        """Витягує вкладені JSON-об'єкти для `"<key>": { ... }` через JSONDecoder.raw_decode."""
        if not text or f'"{key}"' not in text:
            return []
        dec = json.JSONDecoder()
        found: list[dict] = []
        pattern = re.compile(rf'"{re.escape(key)}"\s*:\s*\{{')
        for m in pattern.finditer(text):
            start = m.end() - 1
            try:
                obj, _ = dec.raw_decode(text[start : start + max_scan])
            except (ValueError, TypeError):
                continue
            if isinstance(obj, dict):
                found.append(obj)
        return found

    @classmethod
    def _pick_best_user_dict(
        cls, candidates: list[dict], *, preferred_user_id: str | None = None
    ) -> dict | None:
        best: dict | None = None
        best_score = -1
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            uid = obj.get("id")
            if uid in (None, "", 0, "0"):
                continue
            score = 1
            if preferred_user_id and str(uid) == str(preferred_user_id):
                score += 10
            if obj.get("feedback_count") is not None:
                score += 3
            if obj.get("feedback_reputation") is not None:
                score += 3
            if obj.get("positive_feedback_count") is not None:
                score += 2
            if obj.get("created_at") or obj.get("created_at_ts"):
                score += 4
            if obj.get("login"):
                score += 1
            if obj.get("item_count") is not None:
                score += 1
            if score > best_score:
                best_score = score
                best = obj
        return best if best_score >= 2 else None

    @classmethod
    def _extract_dom_seller_hints(cls, html: str) -> dict:
        """Fallback по DOM сторінки товару/профілю через self-healing селектори."""
        user = extract_item_seller_dom(html)
        if "id" not in user:
            m_link = re.search(r"/member/(\d+)(?:-([A-Za-z0-9._-]+))?", html)
            if m_link:
                user["id"] = int(m_link.group(1))
                if m_link.group(2) and "login" not in user:
                    user["login"] = m_link.group(2)
        return user

    @classmethod
    def _extract_user_from_html_payloads(
        cls, html: str, *, preferred_user_id: str | None = None
    ) -> tuple[dict | None, float | None]:
        """Витягує seller `user` (і item `created_at_ts` якщо є) з __NEXT_DATA__,
        application/json, Next.js Flight та вкладених JSON-блоків.
        """
        candidates: list[dict] = []
        item_created_ts: float | None = None

        def _walk_json(node, depth: int = 0) -> None:
            nonlocal item_created_ts
            if depth > 12 or node is None:
                return
            if isinstance(node, dict):
                # Якщо це item-вузол — беремо його created_at і user пріоритетно
                if "user" in node and isinstance(node["user"], dict):
                    candidates.append(node["user"])
                    if item_created_ts is None and (
                        "price" in node or "title" in node or "photos" in node
                    ):
                        item_created_ts = cls._published_at_ts(node)
                if "seller" in node and isinstance(node["seller"], dict):
                    candidates.append(node["seller"])
                if preferred_user_id and str(node.get("id") or "") == str(preferred_user_id):
                    if any(
                        k in node
                        for k in (
                            "feedback_count",
                            "feedback_reputation",
                            "created_at",
                            "login",
                        )
                    ):
                        candidates.append(node)
                for v in node.values():
                    _walk_json(v, depth + 1)
            elif isinstance(node, list) and depth < 5:
                for v in node[:50]:
                    _walk_json(v, depth + 1)

        # 1) __NEXT_DATA__ та <script type="application/json">
        for sm in re.finditer(
            r'<script[^>]+(?:id=["\']__NEXT_DATA__["\']|type=["\']application/json["\'])[^>]*>(.*?)</script>',
            html,
            re.I | re.S,
        ):
            raw = (sm.group(1) or "").strip()
            if not raw or len(raw) < 20:
                continue
            try:
                _walk_json(json.loads(raw))
            except (ValueError, TypeError):
                continue

        # 2) Сирий HTML: повне JSON-декодування `"user": {...}` (працює для будь-якої вкладеності)
        candidates.extend(cls._raw_decode_key_objects(html, "user"))
        candidates.extend(cls._raw_decode_key_objects(html, "seller"))

        # 3) Next.js App Router Flight чанки (`self.__next_f.push([1,"..."])`)
        for chunk in cls._iter_flight_chunks(html):
            candidates.extend(cls._raw_decode_key_objects(chunk, "user"))
            candidates.extend(cls._raw_decode_key_objects(chunk, "seller"))
            if item_created_ts is None:
                for item_obj in cls._raw_decode_key_objects(chunk, "item"):
                    ts = cls._published_at_ts(item_obj)
                    if ts:
                        item_created_ts = ts
                        break

        best = cls._pick_best_user_dict(candidates, preferred_user_id=preferred_user_id)
        return best, item_created_ts

    @classmethod
    def _extract_user_from_member_html(
        cls, html: str, *, user_id: str | None = None
    ) -> dict:
        """Витягує дані продавця з HTML-сторінки профілю /member/{id}."""
        if not html:
            return {}
        user, _ = cls._extract_user_from_html_payloads(
            html, preferred_user_id=user_id
        )
        merged: dict = dict(user or {})

        if user_id and not merged.get("id"):
            try:
                merged["id"] = int(user_id)
            except ValueError:
                merged["id"] = user_id

        # Локалізована дата реєстрації ("Mitglied seit ...", "Member since ...", тощо)
        if parse_account_created_ts(merged) is None:
            try:
                text = BeautifulSoup(html, "html.parser").get_text("\n", strip=True)
            except Exception:
                text = re.sub(r"<[^>]+>", "\n", html)
            since = extract_vinted_member_since(text) or extract_vinted_member_since(html)
            if since:
                merged.update(since)

        # DOM fallback для зірок/відгуків
        if merged.get("feedback_count") is None or (
            merged.get("rating") is None and merged.get("feedback_reputation") is None
        ):
            dom_hints = cls._extract_dom_seller_hints(html)
            for k, v in dom_hints.items():
                if v is not None and k not in merged:
                    merged[k] = v

        return merged

    @classmethod
    def _enrichment_from_item_html(cls, html: str) -> dict:
        """Витягує created_at / user з HTML сторінки товару.

        Підтримує __NEXT_DATA__, Next.js Flight (`__next_f`), вкладений JSON
        будь-якої глибини, DOM-підказки продавця (/member/{id}, зірки/відгуки)
        і «Uploaded 2 min ago» у details-list.
        """
        patch: dict = {}
        if not html:
            return patch

        dom_user = cls._extract_dom_seller_hints(html)
        preferred_uid = str(dom_user["id"]) if dom_user.get("id") else None
        user_obj, item_ts = cls._extract_user_from_html_payloads(
            html, preferred_user_id=preferred_uid
        )
        if item_ts is not None:
            patch["created_at_ts"] = item_ts

        # created_at_ts у script blobs (fallback якщо не знайдено в item-об'єкті)
        if "created_at_ts" not in patch:
            m = re.search(r'"created_at_ts"\s*:\s*(\d{9,13})', html)
            if m:
                patch["created_at_ts"] = float(m.group(1))
                if patch["created_at_ts"] > 1e12:
                    patch["created_at_ts"] /= 1000.0
        if "created_at_ts" not in patch:
            m = re.search(
                r'"created_at"\s*:\s*"([^"]+)"',
                html,
            )
            if m:
                ts = cls._coerce_ts(m.group(1))
                if ts:
                    patch["created_at_ts"] = ts

        # UI details-list: Uploaded / Hochgeladen / Mis en ligne …
        if "created_at_ts" not in patch:
            ts = cls._uploaded_relative_from_item_html(html)
            if ts:
                patch["created_at_ts"] = ts

        # Об'єднуємо user з JSON і DOM-підказками
        if user_obj or dom_user:
            merged_user = dict(user_obj or {})
            for k, v in dom_user.items():
                if v is not None and k not in merged_user:
                    merged_user[k] = v
            patch["user"] = merged_user

        # JSON-LD Product datePublished (рідко)
        for lm in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html,
            re.I | re.S,
        ):
            try:
                data = json.loads(lm.group(1))
            except (ValueError, TypeError):
                continue
            nodes = data if isinstance(data, list) else [data]
            if isinstance(data, dict) and "@graph" in data:
                nodes = data["@graph"]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                for key in ("datePublished", "dateCreated", "uploadDate"):
                    if key in node and "created_at_ts" not in patch:
                        ts = cls._coerce_ts(node[key])
                        if ts:
                            patch["created_at_ts"] = ts
        return patch

    @classmethod
    def _uploaded_relative_from_item_html(cls, html: str) -> float | None:
        """Sidebar «Uploaded · 2 min ago» / details-list row → unix ts."""
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            soup = None

        label_re = re.compile(
            r"^(uploaded|hochgeladen|mis en ligne|mise en ligne|"
            r"publicado|subido|caricato|dodano|wystawiono)\b",
            re.I,
        )

        if soup is not None:
            # 0) Прямий селектор [data-testid='item-attributes-upload_date'] (напр. "Hochgeladen 2 Min.")
            import vinted_dom_selectors as _dom_sel

            for sel in _dom_sel.SELLER_SELECTORS.get(
                "item_upload_date", ["[data-testid='item-attributes-upload_date']"]
            ):
                try:
                    up_el = soup.select_one(sel)
                except Exception:
                    up_el = None
                if up_el is not None:
                    ts = parse_relative_listed_age(
                        up_el.get_text(" ", strip=True), allow_bare=True
                    )
                    if ts:
                        return ts

            # 1) будь-який span/div з повним «Uploaded 2 min ago» / «Hochgeladen 2 Min.»
            for el in soup.find_all(["span", "div", "time", "p"]):
                text = el.get_text(" ", strip=True)
                if not text or len(text) > 80:
                    continue
                if label_re.search(text) or re.search(
                    r"\b\d+\s*(min|mins?|minutes?|h|hours?)\s+ago\b", text, re.I
                ):
                    ts = parse_relative_listed_age(text)
                    if ts:
                        return ts

            # 2) рядок details-list: label + сусіднє значення
            for el in soup.find_all(string=label_re):
                parent = el.parent
                if parent is None:
                    continue
                row = parent
                for _ in range(4):
                    if row is None:
                        break
                    # сусідні spans у тому ж row
                    texts = [
                        t.get_text(" ", strip=True)
                        for t in row.find_all(["span", "div", "time"])
                        if t.get_text(" ", strip=True)
                    ]
                    joined = " · ".join(texts[:6])
                    ts = parse_relative_listed_age(joined)
                    if ts:
                        return ts
                    row = row.parent

        # Regex fallback без DOM (крихкий nth-child не потрібен)
        m = re.search(
            r"(?:Uploaded|Hochgeladen|Mis en ligne|Subido|Caricato|Dodano)"
            r"[\s·:\-]*"
            r"(?:\d+\s*(?:minutes?|mins?|min\.?|hours?|hrs?|h|days?)\s+ago"
            r"|vor\s+\d+\s*\w+"
            r"|il\s+y\s+a\s+\d+\s*\w+"
            r"|hace\s+\d+\s*\w+"
            r"|\d+\s*\w+\s+fa"
            r"|\d+\s*\w+\s+temu"
            r"|\d+\s*(?:sek\.?|min\.?|std\.?|tage?n?|hours?|days?|godz\.?|dni|h|m|d))",
            html,
            re.I,
        )
        if m:
            return parse_relative_listed_age(m.group(0), allow_bare=True)
        return None

    def probe_transport_sync(
        self,
        domain: str = DEFAULT_DOMAIN,
        keywords: list[str] | None = None,
    ) -> VintedTransportProbe:
        """Окремо стукає JSON API і HTML catalog (для нічного аналізатора).

        Не вважає API-404 приводом гасити домен, якщо HTML ще живий —
        той самий контракт, що й у звичайному fetch з fallback.
        """
        keywords = keywords or ["nike"]
        params = self._params(keywords)
        api_status = 0
        api_json_ok = False
        api_item_count = 0
        html_status = 0
        html_has_marker = False
        html_item_count = 0

        if not self._bootstrap_session(domain):
            mode, needs_human, summary = classify_vinted_transport(
                api_json_ok=False,
                api_item_count=0,
                html_status=0,
                html_has_itembox_marker=False,
                html_item_count=0,
                domain=domain,
                bootstrap_ok=False,
            )
            return VintedTransportProbe(
                domain=domain,
                api_status=0,
                api_json_ok=False,
                api_item_count=0,
                html_status=0,
                html_has_itembox_marker=False,
                html_item_count=0,
                mode=mode,
                needs_human=needs_human,
                summary=summary,
            )

        session = self._get_session(domain)
        host = self._host_for(domain)
        self._warm_catalog_page(domain, params)
        for api_url in self._api_catalog_paths(host):
            try:
                api_resp = self._session_get(
                    session,
                    api_url,
                    params=params,
                    headers={
                        **self._bearer_headers(session),
                        "Accept": "application/json, text/plain, */*",
                        "Referer": f"https://www.{host}/catalog",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    timeout=20,
                )
                api_status = self._http_status(api_resp)
                parsed = self._items_from_api_response(api_resp, domain)
                if parsed is not None:
                    api_json_ok = True
                    api_item_count = len(parsed)
                    break
            except RequestException:
                api_status = 0

        query = self._catalog_query(params)
        catalog_url = f"https://www.{host}/catalog?{urlencode(query)}"
        body = self._last_catalog_html.get(domain) or ""
        if body:
            html_status = 200
        else:
            try:
                html_resp = self._session_get(
                    session,
                    catalog_url,
                    headers={
                        **self.BOOTSTRAP_HEADERS,
                        "Referer": f"https://www.{host}/",
                        "Sec-Fetch-Site": "same-origin",
                    },
                    timeout=45,
                    allow_redirects=True,
                )
                html_status = self._http_status(html_resp)
                body = getattr(html_resp, "text", None) or ""
            except RequestException:
                html_status = 0
                body = ""

        html_has_marker = "product-item-id-" in body or '"items"' in body
        if html_status == 200 and body.strip():
            parsed_html = self._parse_catalog_body(
                body,
                host=host,
                domain=domain,
                catalog_url=catalog_url,
                source="probe",
            )
            html_item_count = len(parsed_html)
            if html_item_count > 0:
                self._clear_block_streak(domain)
        mode, needs_human, summary = classify_vinted_transport(
            api_json_ok=api_json_ok,
            api_item_count=api_item_count,
            html_status=html_status,
            html_has_itembox_marker=html_has_marker,
            html_item_count=html_item_count,
            domain=domain,
        )
        return VintedTransportProbe(
            domain=domain,
            api_status=api_status,
            api_json_ok=api_json_ok,
            api_item_count=api_item_count,
            html_status=html_status,
            html_has_itembox_marker=html_has_marker,
            html_item_count=html_item_count,
            mode=mode,
            needs_human=needs_human,
            summary=summary,
        )

    async def probe_transport(
        self,
        domain: str = DEFAULT_DOMAIN,
        keywords: list[str] | None = None,
    ) -> VintedTransportProbe:
        return await asyncio.to_thread(self.probe_transport_sync, domain, keywords)

    def fetch_catalog_html_for_diagnostics_sync(
        self,
        domain: str = DEFAULT_DOMAIN,
        keywords: list[str] | None = None,
        *,
        use_playwright: bool = False,
    ) -> str:
        """Відкриває сторінку каталогу Vinted і повертає HTML для перевірки селекторів."""
        params = self._params(keywords or ["nike"])
        host = self._host_for(domain)
        catalog_url = f"https://www.{host}/catalog?{urlencode(self._catalog_query(params))}"
        if use_playwright:
            return self._catalog_html_via_playwright(catalog_url, domain)
        if not self._bootstrap_session(domain):
            return ""
        body = self._warm_catalog_page(domain, params) or ""
        if "product-item-id-" not in body and _playwright_catalog_enabled():
            pw = self._catalog_html_via_playwright(catalog_url, domain)
            if pw:
                return pw
        return body

    def fetch_item_html_for_diagnostics_sync(
        self,
        item_url: str,
        *,
        domain: str = DEFAULT_DOMAIN,
        use_playwright: bool = False,
    ) -> str:
        """Відкриває сторінку поста Vinted і повертає HTML для перевірки селекторів продавця."""
        host = self._host_for(domain)
        if use_playwright:
            try:
                from playwright.sync_api import sync_playwright

                proxy = self._current_proxy_url()
                launch_kwargs: dict = {"headless": True}
                if proxy:
                    launch_kwargs["proxy"] = self._playwright_proxy(proxy)
                with sync_playwright() as p:
                    browser = p.chromium.launch(**launch_kwargs)
                    context = browser.new_context(
                        user_agent=self.DEFAULT_HEADERS["User-Agent"],
                        viewport={"width": 1365, "height": 900},
                    )
                    page = context.new_page()
                    page.goto(item_url, wait_until="domcontentloaded", timeout=15000)
                    try:
                        page.wait_for_selector("a[href*='/member/']", timeout=8000)
                    except Exception:
                        page.wait_for_timeout(800)
                    html = page.content()
                    context.close()
                    browser.close()
                return html or ""
            except Exception:
                logger.debug("Playwright item HTML diagnostics failed", exc_info=True)
                return ""

        if not self._bootstrap_session(domain):
            return ""
        session = self._get_session(domain)
        try:
            resp = self._session_get(
                session,
                item_url,
                headers={
                    **self.BOOTSTRAP_HEADERS,
                    "Referer": f"https://www.{host}/catalog",
                    "Sec-Fetch-Site": "same-origin",
                },
                timeout=12,
                allow_redirects=True,
            )
            if self._http_status(resp) == 200:
                return getattr(resp, "text", None) or ""
        except Exception:
            logger.debug("Item HTML diagnostics fetch failed for %s", item_url, exc_info=True)
        return ""

    async def aclose(self) -> None:
        for session in self._sessions.values():
            session.close()
