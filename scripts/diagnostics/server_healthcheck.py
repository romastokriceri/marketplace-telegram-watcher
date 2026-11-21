"""Серверний healthcheck: oauth, proxy, eBay/httpx, Vinted, firewall-підказки.

Запуск на Windows-сервері з кореня репо / VintedParsWinDoc:

  venv\\Scripts\\python.exe scripts\\diagnostics\\server_healthcheck.py

Або з уже активованим venv:

  python scripts/diagnostics/server_healthcheck.py
"""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

# корінь репо = parents[2] від scripts/diagnostics/this.py
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.chdir(ROOT)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")


def _ok(msg: str) -> None:
    print(f"  OK   {msg}")


def _fail(msg: str) -> None:
    print(f"  FAIL {msg}")


def _warn(msg: str) -> None:
    print(f"  WARN {msg}")


def _info(msg: str) -> None:
    print(f"  --   {msg}")


def _redact_proxy_url(value: str) -> str:
    parsed = urlparse(value)
    if not parsed.hostname:
        return "(invalid)"
    scheme = parsed.scheme or "http"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{scheme}://***@{parsed.hostname}{port}"


def check_env() -> dict:
    print("\n=== .env / config ===")
    keys = [
        "OAUTH_CALLBACK_PORT",
        "OAUTH_CALLBACK_BASE_URL",
        "OAUTH_STATE_SECRET",
        "VINTED_HTTP_PROXY",
        "VINTED_CONNECT_PROXY",
        "VINTED_CONNECT_USE_PROXY",
        "CHECKOUT_MODE",
        "MAC_CHECKOUT_URL",
        "MAC_AGENT_SECRET",
        "EBAY_CLIENT_ID",
        "EBAY_CLIENT_SECRET",
        "EBAY_ENVIRONMENT",
        "TELEGRAM_BOT_TOKEN",
    ]
    out: dict[str, str] = {}
    for k in keys:
        v = (os.getenv(k) or "").strip()
        out[k] = v
        if k in {"VINTED_HTTP_PROXY", "VINTED_CONNECT_PROXY"}:
            shown = _redact_proxy_url(v) if v else "(empty)"
        elif k.endswith("SECRET") or k.endswith("TOKEN") or "CLIENT" in k:
            shown = ("***" + v[-4:]) if len(v) > 4 else ("(empty)" if not v else "***")
        else:
            shown = v or "(empty)"
        if not v and k in {
            "OAUTH_CALLBACK_BASE_URL",
            "OAUTH_STATE_SECRET",
            "TELEGRAM_BOT_TOKEN",
        }:
            _fail(f"{k}={shown}")
        elif not v and k in {"VINTED_HTTP_PROXY", "VINTED_CONNECT_PROXY"}:
            _ok(f"{k} порожній — використовується Vinted proxy pool")
        else:
            _ok(f"{k}={shown}")
    return out


def check_tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "connected"
    except OSError as exc:
        return False, str(exc)


def check_oauth_local(port: int) -> None:
    print(f"\n=== OAuth local :{port} ===")
    ok, err = check_tcp("127.0.0.1", port)
    if not ok:
        _fail(f"127.0.0.1:{port} — {err}")
        _info("Запусти: venv\\Scripts\\python.exe oauth_server.py")
        _info("Або run.bat (окреме вікно oauth_server).")
        return
    _ok(f"порт {port} слухає на localhost")

    try:
        import urllib.request

        url = f"http://127.0.0.1:{port}/"
        with urllib.request.urlopen(url, timeout=5) as resp:
            _ok(f"HTTP {resp.status} на {url}")
    except Exception as exc:
        _fail(f"HTTP до localhost:{port} — {exc}")


def check_oauth_public(base_url: str) -> None:
    print("\n=== OAuth public (Cloudflare) ===")
    if not base_url:
        _fail("OAUTH_CALLBACK_BASE_URL порожній")
        return
    base = base_url.rstrip("/")
    try:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            base + "/",
            headers={"User-Agent": "marketplace-watcher-healthcheck/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            _ok(f"{base}/ → HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        # 302/3xx інколи як HTTPError залежно від версії — 302 ок
        if 300 <= exc.code < 400:
            _ok(f"{base}/ → HTTP {exc.code} (redirect OK)")
        else:
            _fail(f"{base}/ → HTTP {exc.code}: {exc.reason}")
            if exc.code == 522:
                _info("Cloudflare 522 = origin недоступний з CF.")
                _info("Потрібен Cloudflare Tunnel або відкритий 443 + reverse proxy → :8443")
    except Exception as exc:
        msg = str(exc)
        _fail(f"{base}/ — {msg}")
        if "522" in msg or "timed out" in msg.lower():
            _info("Типово: Windows Firewall / немає tunnel / DNS не на цей сервер.")

    # Callback без code/state → очікуємо 400 «Некоректний запит» = маршрут живий
    try:
        import urllib.error
        import urllib.request

        cb = base + "/ebay/callback"
        req = urllib.request.Request(
            cb,
            headers={"User-Agent": "marketplace-watcher-healthcheck/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            _warn(f"{cb} → HTTP {resp.status} (очікували 400 без params)")
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            _ok(f"{cb} → HTTP 400 (маршрут eBay callback OK)")
        elif exc.code == 522:
            _fail(f"{cb} → HTTP 522 — тунель/origin; eBay логін у власниці впаде тут")
        else:
            _warn(f"{cb} → HTTP {exc.code}: {exc.reason}")
    except Exception as exc:
        _fail(f"{cb} — {exc}")


def check_proxy(proxy_url: str) -> None:
    print("\n=== VINTED_HTTP_PROXY ===")
    if not proxy_url:
        _warn("не заданий — пропуск")
        return
    parsed = urlparse(proxy_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ok, err = check_tcp(host, port)
    if not ok:
        _fail(f"немає слухача {host}:{port} — {err}")
        _info("Mac backup не запущений; перевіряється ручний Vinted proxy pool")
        return
    _ok(f"TCP {host}:{port} відкритий")

    # пробний GET через proxy на vinted.de
    try:
        import urllib.request

        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(
            "https://www.vinted.de/",
            headers={"User-Agent": "Mozilla/5.0 healthcheck"},
        )
        with opener.open(req, timeout=25) as resp:
            _ok(f"Vinted.de через proxy → HTTP {resp.status}")
    except Exception as exc:
        _fail(f"Vinted через proxy — {exc}")
        _info("Тунель є, але Mac/gost не форвардить або Datadome на домашньому IP теж.")


def check_mac_agent(env: dict[str, str]) -> None:
    """Checks the server side of the Mac checkout tunnel without opening Vinted.

    ``/health`` is deliberately side-effect free: no browser, no session and
    no request to Vinted.  This separates a missing agent/tunnel from a real
    checkout or Datadome error before a user presses Buy.
    """
    print("\n=== Mac checkout agent ===")
    mode = env.get("CHECKOUT_MODE", "").strip().lower()
    if mode != "local_playwright":
        _ok(f"CHECKOUT_MODE={mode or '(default)'} — Mac checkout mode вимкнений")
        return
    try:
        import mac_client

        result = mac_client.health()
    except Exception as exc:  # defensive: a healthcheck must not abort here
        _fail(f"Mac-agent healthcheck — {type(exc).__name__}")
        return
    if result.get("ok"):
        _ok("Mac-agent /health відповідає через серверний tunnel")
        return
    code = str(result.get("code") or "agent_error")
    _fail(f"Mac-agent: {code} — {result.get('message') or 'без деталей'}")
    if code == "agent_unreachable":
        _info("На Mac: ./scripts/install_launchd.sh status")
        _info("На Mac: ./scripts/mac_home_proxy.sh status")
        _info("Якщо агент не UP: ./scripts/install_launchd.sh start")
    elif code == "agent_auth":
        _info("MAC_AGENT_SECRET на сервері та в scripts/mac_proxy.env мають збігатися.")
    elif code == "agent_unconfigured":
        _info("На сервері потрібні MAC_CHECKOUT_URL=http://127.0.0.1:43128 і MAC_AGENT_SECRET.")


async def check_ebay() -> None:
    print("\n=== eBay API (httpx) ===")
    client_id = (os.getenv("EBAY_CLIENT_ID") or "").strip()
    secret = (os.getenv("EBAY_CLIENT_SECRET") or "").strip()
    env = (os.getenv("EBAY_ENVIRONMENT") or "production").strip()
    if not client_id or not secret:
        _fail("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET порожні")
        return

    host = (
        "api.sandbox.ebay.com" if env == "sandbox" else "api.ebay.com"
    )
    # DNS + TCP
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        _ok(f"DNS {host} → {infos[0][4][0]}")
    except OSError as exc:
        _fail(f"DNS {host} — {exc}")
        return

    ok, err = check_tcp(host, 443, timeout=10)
    if not ok:
        _fail(f"TCP {host}:443 — {err}")
        _info("Це і є твій ERROR watch group + httpx ConnectError.")
        _info("Перевір Firewall outbound / DNS / чи сервер взагалі має HTTPS назовні.")
        return
    _ok(f"TCP {host}:443 OK")

    try:
        import httpx

        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                f"https://{host}/identity/v1/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "scope": "https://api.ebay.com/oauth/api_scope",
                },
                auth=(client_id, secret),
            )
        if resp.status_code == 200 and resp.json().get("access_token"):
            _ok(f"client_credentials token OK (HTTP {resp.status_code})")
        else:
            _fail(f"token HTTP {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        _fail(f"httpx token — {type(exc).__name__}: {exc}")


def check_vinted_domains() -> None:
    print("\n=== Vinted bootstrap (без/з proxy з .env) ===")
    try:
        from vinted_parser import VintedParser

        p = VintedParser()
        for domain in ("de", "fr", "uk", "es", "it", "pl"):
            ok = p._bootstrap_session(domain, force=True)
            cooling = p._is_cooling(domain)
            if ok:
                _ok(f"{domain}: bootstrap OK")
            elif cooling:
                _fail(f"{domain}: cooldown/Datadome (bootstrap fail)")
            else:
                _fail(f"{domain}: bootstrap failed")
    except Exception as exc:
        _fail(f"VintedParser — {exc}")


async def check_watches() -> None:
    print("\n=== Active watches (db) ===")
    try:
        from config import load_config
        from db import get_active_watches

        config = load_config()
        watches = await get_active_watches(config.db_path)
        if not watches:
            _warn("немає активних watches")
            return
        by_plat: dict[str, list] = {}
        for w in watches:
            by_plat.setdefault(w.platform, []).append(w)
        for plat, ws in sorted(by_plat.items()):
            ids = [w.id for w in ws]
            _ok(f"{plat}: {len(ws)} watch(es) ids={ids}")
        _info("httpx ConnectError у логах = майже завжди platform=ebay")
    except Exception as exc:
        _warn(f"watches — {exc}")


def print_fix_hints(env: dict) -> None:
    print("\n=== Що робити далі ===")
    print("1) Proxy Mac→сервер (якщо треба Vinted fr/uk):")
    print("     на Mac:  ./scripts/mac_home_proxy.sh user@UA_SERVER")
    print("     .env:    VINTED_HTTP_PROXY=http://127.0.0.1:18080")
    print("2) OAuth публічно (522): Cloudflare Tunnel → http://127.0.0.1:PORT")
    port = env.get("OAUTH_CALLBACK_PORT") or "8443"
    print(f"     локальний oauth: http://127.0.0.1:{port}/")
    print("3) eBay httpx timeout: outbound HTTPS до api.ebay.com з цього Windows.")
    print("4) Після правок .env — рестарт run.bat / oauth_server.")


async def _amain() -> int:
    print("marketplace-telegram-watcher server healthcheck")
    print(f"cwd={ROOT}")
    env = check_env()
    port = int(env.get("OAUTH_CALLBACK_PORT") or "8443")
    check_oauth_local(port)
    check_oauth_public(env.get("OAUTH_CALLBACK_BASE_URL") or "")
    check_proxy(env.get("VINTED_HTTP_PROXY") or "")
    check_mac_agent(env)
    await check_ebay()
    check_vinted_domains()
    await check_watches()
    print_fix_hints(env)
    print("\nГотово. Скинь цей вивід, якщо треба розбір.")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain()))


if __name__ == "__main__":
    main()
