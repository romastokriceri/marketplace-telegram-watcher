"""Живі проби Vinted для one-click buy (Connect → session → Buy/Pay).

Запуск з кореня репо (на сервері з Mac-тунелем 🟢):

  # лише мережа / проксі / каталог (безпечно)
  python scripts/diagnostics/vinted_buy_probe.py

  # + перевірка custodial-сесії
  set VINTED_LIVE_CHAT_ID=123456789
  python scripts/diagnostics/vinted_buy_probe.py

  # + checkout до Pay (БЕЗ кліку Pay)
  set VINTED_LIVE_ITEM_URL=https://www.vinted.de/items/XXXX
  python scripts/diagnostics/vinted_buy_probe.py

  # повний one-click (НАТИСНЕ Pay — реальні гроші!)
  set VINTED_LIVE_CLICK_PAY=1
  python scripts/diagnostics/vinted_buy_probe.py

Або pytest (скипається без VINTED_LIVE=1):

  set VINTED_LIVE=1
  pytest tests/test_vinted_live_hit.py -v -s
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

DOMAINS = ("de", "fr", "uk", "es", "it", "pl")
HOSTS = {
    "de": "www.vinted.de",
    "fr": "www.vinted.fr",
    "uk": "www.vinted.co.uk",
    "es": "www.vinted.es",
    "it": "www.vinted.it",
    "pl": "www.vinted.pl",
}


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _ok(msg: str) -> None:
    print(f"  OK  {msg}")


def _fail(msg: str) -> None:
    print(f" FAIL {msg}")


def _warn(msg: str) -> None:
    print(f" WARN {msg}")


def _info(msg: str) -> None:
    print(f"  ..  {msg}")


def _tcp(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def step_proxy() -> str | None:
    print("\n=== 1) Proxy (Mac preferred / pool) ===")
    try:
        from vinted_proxy_pool import (
            get_pool,
            preferred_proxy_url,
            probe_proxy,
            resolve_browser_proxy,
        )
        from vinted_proxy_pool import _redact  # noqa: PLC2701 — probe output only
    except Exception as exc:
        _fail(f"import proxy pool: {exc}")
        return None

    pref = preferred_proxy_url()
    if pref:
        parsed = urlparse(pref if "://" in pref else f"http://{pref}")
        host, port = parsed.hostname or "127.0.0.1", int(parsed.port or 80)
        listening = _tcp(host, port)
        alive = probe_proxy(pref, timeout=3.0) if listening else False
        mark = "🟢" if alive else "🔴"
        _info(f"VINTED_HTTP_PROXY {_redact(pref)} TCP={'up' if listening else 'down'} {mark}")
        if not alive:
            _warn("Mac/preferred мертвий — Connect/checkout майже напевно Datadome")
    else:
        _warn("VINTED_HTTP_PROXY порожній")

    browser = resolve_browser_proxy()
    if browser:
        _ok(f"browser proxy → {_redact(browser)}")
    else:
        _fail("resolve_browser_proxy() = None (Playwright піде з DC IP)")

    try:
        st = get_pool().status()
        _info(
            f"pool ready={st.get('ready')}/{st.get('total')} "
            f"preferred_alive={st.get('preferred_alive')} "
            f"current={st.get('current')}"
        )
    except Exception as exc:
        _warn(f"pool.status: {exc}")

    return browser


def _http_get(
    url: str, proxy: str | None, *, timeout: float = 25.0, max_body: int = 4000
) -> tuple[int, str, str]:
    """Повертає (status, body_or_snippet, how)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    }
    try:
        from curl_cffi import requests as creq

        proxies = {"http": proxy, "https": proxy} if proxy else None
        resp = creq.get(
            url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            impersonate=os.getenv("VINTED_CURL_IMPERSONATE", "chrome131"),
            allow_redirects=True,
        )
        text = resp.text or ""
        if max_body and len(text) > max_body:
            text = text[:max_body]
        return int(resp.status_code), text, "curl_cffi"
    except Exception as exc1:
        try:
            import urllib.request

            opener = urllib.request.build_opener()
            if proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
            req = urllib.request.Request(url, headers=headers)
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if max_body and len(body) > max_body:
                    body = body[:max_body]
                return int(resp.status), body, "urllib"
        except Exception as exc2:
            return 0, f"{exc1!r} | {exc2!r}", "error"


def _looks_blocked(body: str) -> bool:
    """True лише для challenge-сторінки, не для нормального SSR з Datadome JS key."""
    low = (body or "").lower()
    if "product-item-id-" in low or 'data-testid="item-buy-button"' in low:
        return False
    hard = (
        "geo.captcha",
        "cf-challenge",
        "challenge-platform",
        "please verify you are a human",
        "unusual traffic",
        "access denied",
        "captcha-delivery.com",
        "dd.prod.captcha-delivery",
    )
    if any(n in low for n in hard):
        return True
    # коротка «порожня» сторінка з datadome interstitial
    if len(low) < 8000 and "datadome" in low and "captcha" in low:
        return True
    return False


def step_hit_sites(proxy: str | None) -> None:
    print("\n=== 2) Hit Vinted homepage (proxy vs bare) ===")
    for domain in DOMAINS:
        host = HOSTS[domain]
        url = f"https://{host}/"
        for label, px in (("via_proxy", proxy), ("bare_dc", None)):
            if label == "via_proxy" and not proxy:
                continue
            t0 = time.monotonic()
            code, body, how = _http_get(url, px)
            ms = int((time.monotonic() - t0) * 1000)
            blocked = _looks_blocked(body)
            tag = "BLOCK" if blocked or code in (401, 403, 429) else ("OK" if code == 200 else "BAD")
            line = f"{domain} {label} HTTP {code} {ms}ms via {how} len={len(body)}"
            if tag == "OK":
                _ok(line)
            elif tag == "BLOCK":
                _fail(line + " (Datadome/block)")
            else:
                _warn(line)
            if code == 0:
                _info(body[:200])


def step_catalog(proxy: str | None) -> str | None:
    """Шукає живий лот для подальшого checkout. Повертає item URL або None."""
    print("\n=== 3) Catalog / search (для item URL) ===")
    forced = (os.getenv("VINTED_LIVE_ITEM_URL") or "").strip()
    if forced:
        _ok(f"VINTED_LIVE_ITEM_URL задано: {forced}")
        return forced

    domain = (os.getenv("VINTED_LIVE_DOMAIN") or "de").strip().lower() or "de"
    host = HOSTS.get(domain, HOSTS["de"])
    q = (os.getenv("VINTED_LIVE_SEARCH") or "nike").strip() or "nike"
    catalog = f"https://{host}/catalog?search_text={q}&order=newest_first&page=1"
    code, body, how = _http_get(catalog, proxy, max_body=0)
    blocked = _looks_blocked(body)
    if code != 200 or blocked:
        _fail(f"catalog HTTP {code} blocked={blocked} via {how}")
        return None
    _ok(f"catalog HTTP 200 via {how} ({len(body)} chars)")

    import re

    ids = re.findall(r"product-item-id-(\d+)", body)
    if not ids:
        # embedded JSON
        ids = re.findall(r'"id"\s*:\s*(\d{6,})', body)[:20]
    if not ids:
        _warn("не знайшов product-item-id у HTML — задай VINTED_LIVE_ITEM_URL вручну")
        return None
    item_id = ids[0]
    url = f"https://{host}/items/{item_id}"
    _ok(f"кандидат лот: {url}")
    return url


def step_sessions() -> tuple[int | None, str | None]:
    print("\n=== 4) Custodial sessions in DB ===")
    key = (os.getenv("ACCOUNTS_ENCRYPTION_KEY") or "").strip()
    db = (os.getenv("ACCOUNTS_DB_PATH") or "data/accounts.db").strip()
    chat_raw = (os.getenv("VINTED_LIVE_CHAT_ID") or "").strip()
    if not key:
        _warn("ACCOUNTS_ENCRYPTION_KEY порожній — skip session/checkout")
        return None, None
    if not Path(db).is_file():
        _warn(f"немає {db}")
        return None, None

    try:
        import sessions_db
    except Exception as exc:
        _fail(f"sessions_db: {exc}")
        return None, None

    chat_id = int(chat_raw) if chat_raw.isdigit() else None
    if chat_id is None:
        # показати хто має active vinted
        _info("VINTED_LIVE_CHAT_ID не задано — шукаю active сесії…")
        try:
            import sqlite3

            with sqlite3.connect(db) as conn:
                rows = conn.execute(
                    "SELECT chat_id, domain, status FROM user_sessions "
                    "WHERE platform='vinted' AND status='active' "
                    "ORDER BY linked_at DESC LIMIT 10"
                ).fetchall()
            if not rows:
                _warn("немає active Vinted-сесій — Connect у боті спочатку")
                return None, None
            for r in rows:
                _info(f"  chat_id={r[0]} domain={r[1]} status={r[2]}")
            chat_id = int(rows[0][0])
            _ok(f"беру перший chat_id={chat_id}")
        except Exception as exc:
            _fail(f"scan sessions: {exc}")
            return None, None

    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db)
        if s.status == sessions_db.STATUS_ACTIVE
    ]
    if not sessions:
        _fail(f"chat_id={chat_id}: немає active Vinted-сесії")
        return chat_id, None
    for s in sessions:
        _ok(f"session domain={s.domain} status={s.status}")
    return chat_id, key


async def step_check_session(chat_id: int, key: str) -> bool:
    print("\n=== 5) Playwright check_session (через proxy) ===")
    db = (os.getenv("ACCOUNTS_DB_PATH") or "data/accounts.db").strip()
    import vinted_actor

    result = await vinted_actor.check_session(chat_id, key, db, headless=True)
    if result.ok:
        _ok(f"{result.domain}: {result.message}")
        return True
    _fail(f"{result.domain}: {result.message}")
    return False


async def step_checkout(chat_id: int, key: str, item_url: str) -> bool:
    click_pay = _truthy("VINTED_LIVE_CLICK_PAY", "0")
    print(
        f"\n=== 6) prepare_checkout click_pay={click_pay} ===\n"
        f"      item={item_url}"
    )
    if click_pay:
        _warn("VINTED_LIVE_CLICK_PAY=1 — буде РЕАЛЬНИЙ клік Pay!")
    db = (os.getenv("ACCOUNTS_DB_PATH") or "data/accounts.db").strip()
    import vinted_actor

    result = await vinted_actor.prepare_checkout(
        chat_id,
        item_url,
        key,
        db,
        headless=not _truthy("VINTED_LIVE_HEADED", "0"),
        click_pay=click_pay,
    )
    if result.ok:
        _ok(
            f"domain={result.domain} paid={result.paid} "
            f"pay_sel={result.pay_selector_found!r}"
        )
        _ok(f"checkout_url={result.checkout_url}")
        _info(result.message)
        return True
    _fail(result.message)
    if result.checkout_url:
        _info(f"url={result.checkout_url}")
    return False


async def _amain() -> int:
    print("vinted_buy_probe")
    print(f"cwd={Path.cwd()} root={ROOT}")
    fails = 0

    proxy = step_proxy()
    step_hit_sites(proxy)
    item_url = step_catalog(proxy)

    chat_id, key = step_sessions()
    if chat_id and key:
        ok = await step_check_session(chat_id, key)
        if not ok:
            fails += 1
        if item_url and _truthy("VINTED_LIVE_CHECKOUT", "0"):
            # увімкнути: VINTED_LIVE_CHECKOUT=1 (Buy→Pay screen; Pay лише з CLICK_PAY=1)
            ok2 = await step_checkout(chat_id, key, item_url)
            if not ok2:
                fails += 1
        elif item_url:
            _info(
                "checkout пропущено — постав VINTED_LIVE_CHECKOUT=1 "
                "(і опційно VINTED_LIVE_CLICK_PAY=1 для реального Pay)"
            )
    else:
        _warn("без сесії — кроки 5–6 пропущені")
        fails += 1

    print("\n=== Підсумок ===")
    if fails:
        _fail(f"{fails} критичних кроків не пройшли — one-click ще не готовий")
        _info("Чеклист: Mac green -> Connect -> VINTED_LIVE_CHAT_ID -> VINTED_LIVE_ITEM_URL")
        return 1
    _ok("базовий шлях живий; для Pay: VINTED_LIVE_CLICK_PAY=1")
    return 0


def main() -> None:
    # Windows cp1251 консоль падає на emoji в підсумку
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(asyncio.run(_amain()))


if __name__ == "__main__":
    main()
