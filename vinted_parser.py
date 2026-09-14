import asyncio
import logging
import os
import threading
import time
from typing import List

# curl_cffi імітує TLS/JA3 Chrome — звичайний urllib3/requests ловить 403
# на bootstrap ще до cookies. Fallback на requests, якщо пакет не поставлений.
try:
    from curl_cffi import requests as _curl_requests

    _CURL_CFFI = True
except ImportError:  # pragma: no cover
    _curl_requests = None
    _CURL_CFFI = False

import requests
from requests.exceptions import RequestException

from base import Item, Parser
from vinted_extractors import extract_field, get_path


logger = logging.getLogger(__name__)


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


class VintedParser(Parser):
    DOMAIN_HOSTS = {
        "de": "vinted.de",
        "fr": "vinted.fr",
        "uk": "vinted.co.uk",
        "us": "vinted.com",
    }
    ACCEPT_LANGUAGE = {
        "de": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
        "fr": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
        "uk": "en-GB,en;q=0.9",
        "us": "en-US,en;q=0.9",
    }
    DEFAULT_DOMAIN = "de"
    DEFAULT_429_COOLDOWN_SECONDS = 30.0
    # Datadome/IP ban: короткий cooldown лише множить 403 у Better Stack.
    DEFAULT_403_COOLDOWN_SECONDS = 300.0
    MAX_403_COOLDOWN_SECONDS = 1800.0
    # Anti-bot / session dead: не «справжній» missing route.
    BLOCK_HTTP_STATUSES = frozenset({401, 403, 404, 407, 451, 503})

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
        self._domain_locks: dict[str, threading.Lock] = {}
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
        self._bootstrap_session(self.DEFAULT_DOMAIN, force=True)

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
        return time.monotonic() < self._blocked_until.get(domain, 0.0)

    def _drop_session(self, domain: str) -> None:
        session = self._sessions.pop(domain, None)
        self._bootstrapped_at.pop(domain, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def _get_session(self, domain: str):
        session = self._sessions.get(domain)
        if session is None:
            impersonate = _impersonate()
            if impersonate and _curl_requests is not None:
                session = _curl_requests.Session(impersonate=impersonate)
            else:
                # тести патчать requests.Session
                session = requests.Session()
            proxy = os.getenv("VINTED_HTTP_PROXY", "").strip()
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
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
        wait = min(base * (2 ** (streak - 1)), self.MAX_403_COOLDOWN_SECONDS)
        until = time.monotonic() + wait
        self._blocked_until[domain] = until
        self._drop_session(domain)
        logger.warning(
            "Vinted %s HTTP %s circuit-break: cooldown %.0fs (streak=%s)",
            domain,
            status,
            wait,
            streak,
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

        session = self._get_session(domain)
        host = self._host_for(domain)
        url = f"https://www.{host}/"
        try:
            response = self._session_get(
                session,
                url,
                headers=self.BOOTSTRAP_HEADERS,
                timeout=20,
            )
        except RequestException as exc:
            status = 0
            resp = getattr(exc, "response", None)
            if resp is not None:
                status = self._http_status(resp)
            if status not in self.BLOCK_HTTP_STATUSES and status == 0:
                # типичний текст: "403 Client Error: Forbidden for url: ..."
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
            self._log_block_error(
                domain,
                "Vinted session bootstrap failed for %s: %s",
                host,
                exc,
            )
            return False

        status = self._http_status(response)
        if status in self.BLOCK_HTTP_STATUSES:
            self._apply_block_cooldown(domain, status)
            self._log_block_error(
                domain,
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
            self._log_block_error(
                domain,
                "Vinted session bootstrap failed for %s: %s",
                host,
                exc,
            )
            return False

        self._apply_csrf_headers(session, domain)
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
        with self._lock_for(domain):
            return self._fetch_raw_sync_locked(params, domain)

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

        session = self._get_session(domain)
        host = self._host_for(domain)
        api_url = f"https://www.{host}/api/v2/catalog/items"

        response = self._session_get(session, api_url, params=params, timeout=20)
        status = self._http_status(response)

        if status == 429:
            self._apply_429_cooldown(domain, response)
            return []

        if status in self.BLOCK_HTTP_STATUSES:
            # Один soft-retry лише для 401/403 (протухла сесія), не для 404/ban.
            if status in (401, 403) and not self._is_cooling(domain):
                logger.warning(
                    "Vinted API returned %s; refreshing session once",
                    status,
                )
                if self._bootstrap_session(domain, force=True):
                    session = self._get_session(domain)
                    response = self._session_get(
                        session, api_url, params=params, timeout=20
                    )
                    status = self._http_status(response)
                    if status == 429:
                        self._apply_429_cooldown(domain, response)
                        return []
                    if status not in self.BLOCK_HTTP_STATUSES:
                        # fall through to body parse
                        pass
                    else:
                        self._apply_block_cooldown(domain, status)
                        self._log_block_error(
                            domain,
                            "Vinted API still returned %s after bootstrap retry; cooling down",
                            status,
                        )
                        return []
                else:
                    return []
            else:
                self._apply_block_cooldown(domain, status)
                self._log_block_error(
                    domain,
                    "Vinted API blocked with HTTP %s for %s; cooling down",
                    status,
                    domain,
                )
                return []

        try:
            response.raise_for_status()
        except RequestException as exc:
            self._apply_block_cooldown(domain, status or 0)
            self._log_block_error(domain, "Vinted API request failed: %s", exc)
            return []

        body = (getattr(response, "text", None) or "").strip()
        if not body:
            self._apply_block_cooldown(domain, status or 0)
            self._log_block_error(
                domain,
                "Vinted API empty body for %s (status=%s) — likely TLS/bot block; cooling down",
                domain,
                status or "?",
            )
            return []

        ctype = (response.headers.get("Content-Type") or "").lower()
        if "json" not in ctype and not body.startswith(("{", "[")):
            self._apply_block_cooldown(domain, status or 0)
            self._log_block_error(
                domain,
                "Vinted API non-JSON for %s (status=%s, ctype=%r, head=%r) — cooling down",
                domain,
                status or "?",
                ctype,
                body[:120],
            )
            return []

        try:
            data = response.json()
        except ValueError:
            self._apply_block_cooldown(domain, status or 0)
            self._log_block_error(
                domain,
                "Vinted API JSON decode failed for %s (status=%s, head=%r) — cooling down",
                domain,
                status or "?",
                body[:120],
            )
            return []

        self._clear_block_streak(domain)
        items = data.get("items", [])
        return items if isinstance(items, list) else []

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

    @staticmethod
    def _published_at_ts(raw: dict) -> float | None:
        candidates: list = []
        photo = raw.get("photo")
        if isinstance(photo, dict):
            hr = photo.get("high_resolution")
            if isinstance(hr, dict):
                candidates.append(hr.get("timestamp"))
        candidates.append(raw.get("created_at_ts"))
        candidates.append(get_path(raw, "photo.high_resolution.timestamp"))
        for value in candidates:
            if value is None or value == "":
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _seller_meta(raw: dict) -> dict:
        user = raw.get("user")
        if not isinstance(user, dict):
            return {}
        keys_of_interest = (
            "id",
            "login",
            "feedback_count",
            "positive_feedback_count",
            "feedback_reputation",
            "created_at",
            "created_at_ts",
            "item_count",
            "is_account_banned",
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

    async def aclose(self) -> None:
        for session in self._sessions.values():
            session.close()