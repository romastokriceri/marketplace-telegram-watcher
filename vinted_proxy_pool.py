"""Пул проксі лише для Vinted: файл + ротація при 403.

Формати рядка (один проксі на рядок, # коментарі):
  host:port:user:pass          ← експорт Webshare download
  user:pass@host:port
  http://user:pass@host:port

Автооновлення (рекомендовано):
  VINTED_PROXY_LIST_URL=<webshare download link>  у .env
  → підтягує при старті (якщо файл старий/немає) і щодня по cron.

Опційно вручну: /vinted_proxies refresh або файл у TG.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_LIST_PATH = "data/vinted_proxies.txt"


def _list_path() -> Path:
    return Path(os.getenv("VINTED_PROXY_LIST_PATH", DEFAULT_LIST_PATH).strip() or DEFAULT_LIST_PATH)


def _list_url() -> str:
    return os.getenv("VINTED_PROXY_LIST_URL", "").strip()


def _max_age_hours() -> float:
    try:
        return float(os.getenv("VINTED_PROXY_LIST_MAX_AGE_HOURS", "24").strip() or "24")
    except ValueError:
        return 24.0


def parse_proxy_line(line: str) -> str | None:
    """Нормалізує рядок у URL для requests: http://user:pass@host:port."""
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "://" in raw:
        return raw
    if "@" in raw and raw.count(":") >= 2:
        return f"http://{raw}"
    parts = raw.split(":")
    if len(parts) == 4:
        host, port, user, password = parts
        return f"http://{user}:{password}@{host}:{port}"
    if len(parts) == 2:
        host, port = parts
        return f"http://{host}:{port}"
    logger.warning("Skip unparsed proxy line: %r", raw[:80])
    return None


def load_proxy_urls(path: Path | None = None) -> list[str]:
    path = path or _list_path()
    urls: list[str] = []
    seen: set[str] = set()
    if path.is_file():
        text = path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            url = parse_proxy_line(line)
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
    single = os.getenv("VINTED_HTTP_PROXY", "").strip()
    if single and single not in seen:
        # Mac→UA tunnel часто мертвий: якщо 127.0.0.1 не слухає —
        # НЕ ставити першим (інакше весь Vinted падає curl error 7).
        if _is_dead_loopback_proxy(single):
            logger.warning(
                "VINTED_HTTP_PROXY %s not listening — skip; using pool only",
                _redact(single),
            )
        else:
            # fallback в кінці, не ahead of Webshare pool
            urls.append(single)
            seen.add(single)
    return urls


def _is_dead_loopback_proxy(proxy_url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    port = parsed.port or 80
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return False
    except OSError:
        return True


def save_proxy_list_text(text: str, path: Path | None = None) -> int:
    """Записує сирий текст (Webshare download / TG файл). Повертає кількість валідних."""
    path = path or _list_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    urls: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        url = parse_proxy_line(line)
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    logger.info("Saved %d proxies to %s", len(urls), path)
    # Не викликати get_pool() тут: під час VintedProxyPool.__init__
    # (ensure_fresh → download → save) get_pool тримає _POOL_LOCK → дедлок,
    # і run.py зависає одразу після "Saved N proxies".
    # __init__ сам зробить self.reload(); для вже живого пулу — reload напряму.
    pool = _POOL
    if pool is not None:
        try:
            pool.reload()
        except Exception:
            logger.exception("Proxy pool reload after save failed")
    return len(urls)


def download_proxy_list(url: str | None = None, path: Path | None = None) -> int:
    """GET Webshare (або інший) download URL → файл. Токен уже в шляху URL."""
    url = (url or _list_url()).strip()
    if not url:
        raise ValueError("VINTED_PROXY_LIST_URL порожній")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "marketplace-watcher-proxy-refresh/1.0",
            "Accept": "text/plain,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    if not text.strip():
        raise ValueError("Proxy download returned empty body")
    n = save_proxy_list_text(text, path)
    if n <= 0:
        raise ValueError(
            "Proxy download: 0 parsed lines — перевір URL / формат "
            "(очікується host:port:user:pass)"
        )
    return n


def file_age_hours(path: Path | None = None) -> float | None:
    path = path or _list_path()
    if not path.is_file():
        return None
    return max(0.0, (time.time() - path.stat().st_mtime) / 3600.0)


def ensure_fresh_proxy_list(*, force: bool = False) -> int | None:
    """Якщо є VINTED_PROXY_LIST_URL — скачати при відсутності/старості файлу."""
    url = _list_url()
    if not url:
        return None
    age = file_age_hours()
    max_age = _max_age_hours()
    if not force and age is not None and age < max_age and load_proxy_urls():
        logger.debug(
            "Vinted proxy list fresh (%.1fh < %.1fh), skip download",
            age,
            max_age,
        )
        return None
    logger.info(
        "Refreshing Vinted proxy list from VINTED_PROXY_LIST_URL "
        "(force=%s age=%s max_age=%.1fh)",
        force,
        f"{age:.1f}h" if age is not None else "missing",
        max_age,
    )
    return download_proxy_list(url)


class VintedProxyPool:
    """Round-robin + mark_bad після Datadome/403."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._urls: list[str] = []
        self._index = 0
        self._bad_until: dict[str, float] = {}
        self._mtime: float = 0.0
        try:
            ensure_fresh_proxy_list()
        except Exception:
            logger.exception("Initial VINTED_PROXY_LIST_URL refresh failed")
        self.reload()

    def reload(self) -> int:
        path = _list_path()
        mtime = path.stat().st_mtime if path.is_file() else 0.0
        urls = load_proxy_urls(path)
        with self._lock:
            self._urls = urls
            self._mtime = mtime
            self._index = 0
        logger.info("Vinted proxy pool: %d URL(s) from %s", len(urls), path)
        return len(urls)

    def _maybe_reload_file(self) -> None:
        path = _list_path()
        try:
            mtime = path.stat().st_mtime if path.is_file() else 0.0
        except OSError:
            return
        if mtime > self._mtime:
            self.reload()

    def current(self) -> str | None:
        self._maybe_reload_file()
        with self._lock:
            return self._pick_locked()

    def _pick_locked(self) -> str | None:
        if not self._urls:
            return None
        now = time.monotonic()
        n = len(self._urls)
        for _ in range(n):
            url = self._urls[self._index % n]
            self._index = (self._index + 1) % n
            if self._bad_until.get(url, 0.0) <= now:
                return url
        return min(self._urls, key=lambda u: self._bad_until.get(u, 0.0))

    def mark_bad(self, proxy_url: str | None, seconds: float = 600.0) -> None:
        if not proxy_url:
            return
        with self._lock:
            self._bad_until[proxy_url] = time.monotonic() + max(60.0, seconds)
            logger.warning(
                "Vinted proxy cooldown %.0fs: %s",
                seconds,
                _redact(proxy_url),
            )

    def rotate(self) -> str | None:
        self._maybe_reload_file()
        with self._lock:
            return self._pick_locked()

    def status(self) -> dict:
        self._maybe_reload_file()
        now = time.monotonic()
        with self._lock:
            ready = sum(1 for u in self._urls if self._bad_until.get(u, 0.0) <= now)
            return {
                "total": len(self._urls),
                "ready": ready,
                "path": str(_list_path()),
                "url_configured": bool(_list_url()),
                "file_age_hours": file_age_hours(),
                "current": _redact(self._pick_locked() or ""),
            }


def _redact(url: str) -> str:
    if "@" not in url:
        return url
    try:
        left, right = url.split("@", 1)
        scheme, _cred = left.split("://", 1)
        return f"{scheme}://***@{right}"
    except ValueError:
        return "***"


_POOL: VintedProxyPool | None = None
_POOL_LOCK = threading.Lock()


def get_pool() -> VintedProxyPool:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = VintedProxyPool()
        return _POOL
