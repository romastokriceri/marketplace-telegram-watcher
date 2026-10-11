"""Пул проксі лише для Vinted: файл + ротація при 403/402.

Формати рядка (один проксі на рядок, # коментарі):
  host:port:user:pass          ← експорт Webshare download
  user:pass@host:port
  http://user:pass@host:port

VINTED_HTTP_PROXY (Mac→UA tunnel) — тримай у .env завжди:
  мертвий тунель (немає TCP/forward) → не використовується;
  ожив → знову доступний. Роль через VINTED_HTTP_PROXY_ROLE:
    backup (дефолт) — спочатку пул Webshare, Mac лише якщо пулу нема;
    preferred — Mac першим, якщо живий.

Автооновлення:
  VINTED_PROXY_LIST_URL=<webshare download link>  у .env
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_LIST_PATH = "data/vinted_proxies.txt"
MANUAL_STAMP_NAME = "vinted_proxies.manual"
# Дешевий HTTP endpoint для CONNECT/GET через проксі (не Vinted — лише «живий?»).
_PROBE_URL = os.getenv("VINTED_PROXY_PROBE_URL", "http://1.1.1.1/").strip() or "http://1.1.1.1/"


def _list_path() -> Path:
    return Path(os.getenv("VINTED_PROXY_LIST_PATH", DEFAULT_LIST_PATH).strip() or DEFAULT_LIST_PATH)


def _manual_stamp_path(path: Path | None = None) -> Path:
    p = path or _list_path()
    return p.parent / MANUAL_STAMP_NAME


def proxy_list_is_manual(path: Path | None = None) -> bool:
    """Ручний список (clear/upload) — URL не перезаписує, поки не /refresh."""
    if os.getenv("VINTED_PROXY_LIST_AUTO", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return True
    return _manual_stamp_path(path).is_file()


def mark_proxy_list_manual(path: Path | None = None) -> None:
    stamp = _manual_stamp_path(path)
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(
        "manual — VINTED_PROXY_LIST_URL skipped until /vinted_proxies refresh\n",
        encoding="utf-8",
    )


def clear_proxy_list_manual_stamp(path: Path | None = None) -> None:
    stamp = _manual_stamp_path(path)
    try:
        stamp.unlink(missing_ok=True)
    except TypeError:
        if stamp.is_file():
            stamp.unlink()


def _list_url() -> str:
    return os.getenv("VINTED_PROXY_LIST_URL", "").strip()


def _max_age_hours() -> float:
    try:
        return float(os.getenv("VINTED_PROXY_LIST_MAX_AGE_HOURS", "24").strip() or "24")
    except ValueError:
        return 24.0


def preferred_proxy_url() -> str | None:
    """Mac / одиночний VINTED_HTTP_PROXY — ніколи не стираємо з конфігу."""
    raw = os.getenv("VINTED_HTTP_PROXY", "").strip()
    return raw or None


def mac_proxy_role() -> str:
    """backup (дефолт) | preferred — не треба коментувати VINTED_HTTP_PROXY."""
    raw = os.getenv("VINTED_HTTP_PROXY_ROLE", "backup").strip().lower()
    if raw in {"preferred", "first", "primary", "prefer"}:
        return "preferred"
    return "backup"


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
    """Лише файл пулу. Preferred (Mac) — окремо через preferred_proxy_url()."""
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
    return urls


def _proxy_host_port(proxy_url: str) -> tuple[str, int] | None:
    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    host = parsed.hostname
    if not host:
        return None
    return host, int(parsed.port or 80)


def is_loopback_proxy(proxy_url: str) -> bool:
    hp = _proxy_host_port(proxy_url)
    if hp is None:
        return False
    return hp[0].lower() in {"127.0.0.1", "localhost", "::1"}


def _tcp_listening(proxy_url: str, timeout: float = 0.5) -> bool:
    hp = _proxy_host_port(proxy_url)
    if hp is None:
        return False
    host, port = hp
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _is_dead_loopback_proxy(proxy_url: str) -> bool:
    if not is_loopback_proxy(proxy_url):
        return False
    return not _tcp_listening(proxy_url)


def probe_proxy(proxy_url: str, timeout: float = 6.0) -> bool:
    """True якщо через проксі можна CONNECT (HTTPS) — ловить Webshare 402."""
    if not proxy_url:
        return False
    if is_loopback_proxy(proxy_url):
        return _tcp_listening(proxy_url, timeout=min(timeout, 1.0))

    if not _tcp_listening(proxy_url, timeout=min(2.0, timeout)):
        return False

    # HTTPS probe: саме CONNECT до 443 ловить «response 402» від Webshare.
    # Звичайний HTTP GET на 1.1.1.1 може пройти, а Vinted HTTPS — ні.
    https_probe = (
        os.getenv("VINTED_PROXY_HTTPS_PROBE_URL", "https://www.google.com/")
        .strip()
        or "https://www.google.com/"
    )
    try:
        handler = urllib.request.ProxyHandler(
            {"http": proxy_url, "https": proxy_url}
        )
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(
            https_probe,
            headers={"User-Agent": "marketplace-watcher-proxy-probe/1.0"},
            method="HEAD",
        )
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            return int(code or 0) < 500
    except urllib.error.HTTPError as exc:
        if exc.code in (402, 407):
            return False
        # 403/404 від origin за живим тунелем — проксі ок
        return exc.code not in (402, 407) and exc.code < 500
    except Exception as exc:
        text = str(exc).lower()
        if any(
            n in text
            for n in (
                "402",
                "407",
                "payment required",
                "tunnel connection failed",
                "connect tunnel failed",
                "proxyerror",
                "timed out",
                "connection refused",
                "could not connect",
            )
        ):
            return False
        # Fallback: дешевий HTTP (якщо HTTPS probe блокує ціль, не проксі)
        try:
            handler = urllib.request.ProxyHandler(
                {"http": proxy_url, "https": proxy_url}
            )
            opener = urllib.request.build_opener(handler)
            req = urllib.request.Request(
                _PROBE_URL,
                headers={"User-Agent": "marketplace-watcher-proxy-probe/1.0"},
                method="GET",
            )
            with opener.open(req, timeout=timeout) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                return int(code or 0) < 500
        except Exception as exc2:
            text2 = str(exc2).lower()
            if any(n in text2 for n in ("402", "407", "payment required", "tunnel")):
                return False
            logger.debug("Proxy probe soft-fail %s: %s", _redact(proxy_url), exc2)
            return False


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
    # (ensure_fresh → download → save) get_pool тримає _POOL_LOCK → дедлок.
    pool = _POOL
    if pool is not None:
        try:
            pool.reload()
        except Exception:
            logger.exception("Proxy pool reload after save failed")
    return len(urls)


def clear_proxy_list(path: Path | None = None) -> None:
    """Стирає файл пулу (старі IP), ставить manual-stamp, скидає pool у RAM."""
    path = path or _list_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    mark_proxy_list_manual(path)
    logger.info("Cleared proxy list %s (manual mode)", path)
    pool = _POOL
    if pool is not None:
        try:
            pool.reload()
        except Exception:
            logger.exception("Proxy pool reload after clear failed")


def save_proxy_list_manual(text: str, path: Path | None = None) -> int:
    """Upload з Telegram: зберігає файл і блокує авто-overwrite з URL."""
    n = save_proxy_list_text(text, path)
    mark_proxy_list_manual(path)
    return n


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
    # Явний refresh з URL — знімаємо manual stamp
    clear_proxy_list_manual_stamp(path)
    return n


def file_age_hours(path: Path | None = None) -> float | None:
    path = path or _list_path()
    if not path.is_file():
        return None
    return max(0.0, (time.time() - path.stat().st_mtime) / 3600.0)


def ensure_fresh_proxy_list(*, force: bool = False) -> int | None:
    """Якщо є VINTED_PROXY_LIST_URL — скачати при відсутності/старості файлу.

    Не перезаписує ручний список (clear/upload / VINTED_PROXY_LIST_AUTO=0),
    окрім force=True (команда refresh).
    """
    url = _list_url()
    if not url:
        return None
    if not force and proxy_list_is_manual():
        logger.info(
            "Vinted proxy list in manual mode — skip VINTED_PROXY_LIST_URL "
            "(refresh to unlock)"
        )
        return None
    path = _list_path()
    # Порожній файл після clear — не тягнути старий URL без force
    if (
        not force
        and path.is_file()
        and not load_proxy_urls(path)
    ):
        logger.info(
            "Vinted proxy list file empty — skip auto URL download "
            "(upload 2 proxies or /vinted_proxies refresh)"
        )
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
    """Preferred Mac + round-robin пул; skip dead; probe живих."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._urls: list[str] = []
        self._index = 0
        self._bad_until: dict[str, float] = {}
        # cache: url -> (ok, monotonic_expires)
        self._alive_cache: dict[str, tuple[bool, float]] = {}
        self._mtime: float = 0.0
        self._probe_lock = threading.Lock()
        try:
            ensure_fresh_proxy_list()
        except Exception:
            logger.exception("Initial VINTED_PROXY_LIST_URL refresh failed")
        self.reload()

    def reload(self) -> int:
        path = _list_path()
        mtime = path.stat().st_mtime if path.is_file() else 0.0
        urls = load_proxy_urls(path)
        pref = preferred_proxy_url()
        with self._lock:
            self._urls = urls
            self._mtime = mtime
            self._index = 0
            # не чистимо _bad_until / cache повністю — лише зниклі URL
            known = set(urls)
            if pref:
                known.add(pref)
            self._bad_until = {k: v for k, v in self._bad_until.items() if k in known}
            self._alive_cache = {
                k: v for k, v in self._alive_cache.items() if k in known
            }
        logger.info(
            "Vinted proxy pool: %d URL(s) from %s; preferred=%s",
            len(urls),
            path,
            _redact(pref) if pref else "none",
        )
        return len(urls)

    def _maybe_reload_file(self) -> None:
        path = _list_path()
        try:
            mtime = path.stat().st_mtime if path.is_file() else 0.0
        except OSError:
            return
        if mtime > self._mtime:
            self.reload()

    def _cache_get(self, url: str) -> bool | None:
        hit = self._alive_cache.get(url)
        if hit is None:
            return None
        ok, exp = hit
        if time.monotonic() > exp:
            return None
        return ok

    def _cache_set(self, url: str, ok: bool, *, ttl_ok: float = 120.0, ttl_bad: float = 45.0) -> None:
        ttl = ttl_ok if ok else ttl_bad
        self._alive_cache[url] = (ok, time.monotonic() + ttl)

    def _is_cooling(self, url: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return self._bad_until.get(url, 0.0) > now

    def _preferred_ready(self) -> str | None:
        pref = preferred_proxy_url()
        if not pref:
            return None
        now = time.monotonic()
        if self._is_cooling(pref, now):
            # Mac reverse tunnel: TCP знову слухає — не чекати 90s bad_until
            if is_loopback_proxy(pref) and _tcp_listening(pref, timeout=0.5):
                with self._lock:
                    self._bad_until.pop(pref, None)
                    self._cache_set(pref, True, ttl_ok=60.0)
                logger.info(
                    "Vinted preferred proxy revived (TCP up): %s",
                    _redact(pref),
                )
                return pref
            return None
        cached = self._cache_get(pref)
        if cached is True:
            return pref
        if cached is False and not (
            is_loopback_proxy(pref) and _tcp_listening(pref, timeout=0.5)
        ):
            return None
        # Живий? (Mac: порт слухає; remote: probe)
        ok = probe_proxy(pref, timeout=3.0 if is_loopback_proxy(pref) else 6.0)
        self._cache_set(pref, ok, ttl_ok=60.0, ttl_bad=20.0)
        if ok:
            logger.info("Vinted preferred proxy alive: %s", _redact(pref))
            return pref
        logger.debug(
            "Vinted preferred proxy not ready (will use pool): %s",
            _redact(pref),
        )
        return None

    def revive_preferred(self) -> bool:
        """True якщо Mac/preferred знову придатний (і знято bad_until)."""
        return self._preferred_ready() is not None

    def _pick_from_pool_locked(self) -> str | None:
        if not self._urls:
            return None
        now = time.monotonic()
        n = len(self._urls)
        candidates: list[str] = []
        for _ in range(n):
            url = self._urls[self._index % n]
            self._index = (self._index + 1) % n
            if self._is_cooling(url, now):
                continue
            cached = self._cache_get(url)
            if cached is False:
                continue
            if cached is True:
                return url
            candidates.append(url)

        # Пробуємо кандидатів поза lock (щоб не блокувати mark_bad), але
        # викликач тримає lock — probe робимо коротко з TCP, повний probe
        # у current() без lock.
        for url in candidates:
            return url

        # Усі в cooldown — найраніший «відігріється»
        return min(self._urls, key=lambda u: self._bad_until.get(u, 0.0))

    def current(self) -> str | None:
        """Живий проксі: роль Mac = backup|preferred (див. mac_proxy_role)."""
        self._maybe_reload_file()
        return self._pick_proxy()

    def _find_live_pool_proxy(
        self, max_probes: int = 8, *, unverified_fallback: bool = True
    ) -> str | None:
        """Round-robin + probe: пропускає мертві/402, повертає перший живий.

        unverified_fallback=False — лише probe/cache OK (щоб віддати хід Mac backup).
        """
        probed = 0
        last_fallback: str | None = None
        with self._lock:
            pool_snapshot = list(self._urls)
            start = self._index
            n = len(pool_snapshot)
        if n == 0:
            return None

        for i in range(n):
            with self._lock:
                url = pool_snapshot[(start + i) % n]
                self._index = (start + i + 1) % n
                if self._is_cooling(url):
                    continue
                cached = self._cache_get(url)
            if cached is False:
                continue
            if cached is True:
                return url
            last_fallback = url
            if probed >= max_probes:
                continue
            probed += 1
            ok = probe_proxy(url)
            with self._lock:
                self._cache_set(url, ok)
                if not ok:
                    # Короткий skip; довгий 402-cooldown ставить parser.mark_bad
                    self._bad_until[url] = time.monotonic() + 120.0
            if ok:
                logger.info(
                    "Vinted proxy live after probe: %s",
                    _redact(url),
                )
                return url
            logger.info("Vinted proxy dead/skip: %s", _redact(url))

        if not unverified_fallback:
            return None
        if last_fallback:
            return last_fallback
        with self._lock:
            if not self._urls:
                return None
            return min(self._urls, key=lambda u: self._bad_until.get(u, 0.0))

    def _pick_proxy(self) -> str | None:
        """Пул або Mac залежно від VINTED_HTTP_PROXY_ROLE (backup|preferred)."""
        role = mac_proxy_role()
        if role == "preferred":
            pref = self._preferred_ready()
            if pref:
                return pref
            return self._find_live_pool_proxy()
        # backup: живий пул → Mac якщо живий → будь-який з пулу як last resort
        pool_live = self._find_live_pool_proxy(unverified_fallback=False)
        if pool_live:
            return pool_live
        pref = self._preferred_ready()
        if pref:
            logger.info(
                "Vinted using Mac backup (pool empty/dead): %s",
                _redact(pref),
            )
            return pref
        return self._find_live_pool_proxy(unverified_fallback=True)

    def mark_bad(self, proxy_url: str | None, seconds: float = 600.0) -> None:
        if not proxy_url:
            return
        # Mac tunnel: короткий cooldown — тунель часто піднімають знову
        if is_loopback_proxy(proxy_url):
            seconds = min(seconds, 90.0)
        with self._lock:
            self._bad_until[proxy_url] = time.monotonic() + max(30.0, seconds)
            self._cache_set(proxy_url, False, ttl_bad=min(seconds, 120.0))
            logger.warning(
                "Vinted proxy cooldown %.0fs: %s",
                seconds,
                _redact(proxy_url),
            )

    def rotate(self) -> str | None:
        """Наступний живий (після fail поточного). Mac — лише якщо роль/backup дозволяє."""
        self._maybe_reload_file()
        return self._pick_proxy()

    def test_pool(self, timeout: float = 6.0) -> list[dict[str, object]]:
        """Probe each configured proxy's HTTPS tunnel; this does not test Vinted acceptance."""
        self._maybe_reload_file()
        with self._lock:
            urls = list(self._urls)
        results: list[dict[str, object]] = []
        for url in urls:
            ok = probe_proxy(url, timeout=timeout)
            with self._lock:
                self._cache_set(url, ok)
                if ok:
                    self._bad_until.pop(url, None)
                else:
                    self._bad_until[url] = time.monotonic() + 120.0
            results.append({"proxy": _redact(url), "https_ok": ok})
        return results

    def status(self) -> dict:
        self._maybe_reload_file()
        now = time.monotonic()
        pref = preferred_proxy_url()
        role = mac_proxy_role()
        pref_tcp = False
        pref_alive = False
        if pref:
            pref_tcp = (
                _tcp_listening(pref, timeout=0.5)
                if is_loopback_proxy(pref)
                else True
            )
            # TCP знову up — знімаємо stale bad_until, інакше /vinted_proxies
            # довго показує 🔴 при живому порту
            if pref_tcp and self._is_cooling(pref, now):
                with self._lock:
                    self._bad_until.pop(pref, None)
                    self._cache_set(pref, True, ttl_ok=60.0)
            pref_alive = self._preferred_ready() is not None
        with self._lock:
            ready = sum(1 for u in self._urls if self._bad_until.get(u, 0.0) <= now)
            pool_pick = self._pick_from_pool_locked()
        if role == "preferred" and pref_alive and pref:
            current = pref
        elif pool_pick:
            current = pool_pick
        elif pref_alive and pref:
            current = pref
        else:
            current = pool_pick
        return {
            "total": len(self._urls),
            "ready": ready,
            "preferred": _redact(pref) if pref else "",
            "preferred_alive": pref_alive,
            "preferred_tcp": pref_tcp,
            "mac_role": role,
            "path": str(_list_path()),
            "url_configured": bool(_list_url()),
            "manual": proxy_list_is_manual(),
            "file_age_hours": file_age_hours(),
            "current": _redact(current or ""),
        }


def _redact(url: str) -> str:
    if not url:
        return ""
    if "@" not in url:
        return url
    try:
        left, right = url.split("@", 1)
        scheme, _cred = left.split("://", 1)
        return f"{scheme}://***@{right}"
    except ValueError:
        return "***"


def playwright_proxy_config(proxy_url: str) -> dict:
    """Конфіг proxy для Playwright browser.new_context(proxy=...)."""
    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    scheme = parsed.scheme or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    conf: dict = {"server": f"{scheme}://{host}:{port}"}
    if parsed.username:
        conf["username"] = parsed.username
        conf["password"] = parsed.password or ""
    return conf


def resolve_browser_proxy(*, explicit_env: str = "VINTED_CONNECT_PROXY") -> str | None:
    """Проксі для Playwright (Connect / checkout): explicit → пул/Mac за роллю.

    Мертвий VINTED_HTTP_PROXY не повертаємо (немає forward на Mac) —
    Connect бере Webshare з пулу. Mac у .env можна не коментувати.
    """
    explicit = os.getenv(explicit_env, "").strip()
    if explicit:
        # Не даємо старому Mac/мертвому ручному proxy заблокувати Webshare
        # pool. Explicit має пріоритет лише коли реально проходить CONNECT.
        if probe_proxy(explicit, timeout=3.0):
            return explicit
        logger.warning(
            "Explicit Vinted browser proxy is unavailable; falling back to pool: %s",
            _redact(explicit),
        )
    use = os.getenv("VINTED_CONNECT_USE_PROXY", "1").strip().lower()
    if use not in {"1", "true", "yes", "on"}:
        return None
    try:
        pool = get_pool()
        url = pool.current()
        if url and probe_proxy(url, timeout=3.0):
            return url
        if url:
            pool.mark_bad(url, seconds=600.0)
            # One immediate rotation avoids returning the same 402/dead IP.
            rotated = pool.rotate()
            if rotated and probe_proxy(rotated, timeout=3.0):
                return rotated
        return None
    except Exception:
        logger.debug("Browser proxy pool unavailable", exc_info=True)
    pref = preferred_proxy_url()
    if pref and probe_proxy(pref, timeout=2.0):
        return pref
    return None


_POOL: VintedProxyPool | None = None
_POOL_LOCK = threading.Lock()


def get_pool() -> VintedProxyPool:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = VintedProxyPool()
        return _POOL
