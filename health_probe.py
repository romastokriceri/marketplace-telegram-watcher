"""Швидкі structured health-проби для TG-алертів (не CLI-друк)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class ProbeResult:
    name: str
    ok: bool
    detail: str
    hint: str = ""

    def line(self) -> str:
        mark = "✅" if self.ok else "❌"
        text = f"{mark} {self.name}: {self.detail}"
        if self.hint and not self.ok:
            text += f"\n   → {self.hint}"
        return text


def _tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "connected"
    except OSError as exc:
        return False, str(exc)


async def _http_status(
    url: str,
    *,
    timeout: float = 12.0,
    proxy: str | None = None,
) -> tuple[bool, str]:
    try:
        import urllib.error
        import urllib.request

        def _do() -> tuple[bool, str]:
            handlers = []
            if proxy:
                handlers.append(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
            opener = urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "marketplace-watcher-silence-probe/1.0"},
                method="GET",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    return True, f"HTTP {resp.status}"
            except urllib.error.HTTPError as exc:
                if 300 <= exc.code < 500:
                    # 3xx/4xx = endpoint живий (oauth root може бути 200/302)
                    return True, f"HTTP {exc.code}"
                return False, f"HTTP {exc.code}: {exc.reason}"

        return await asyncio.to_thread(_do)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


async def probe_oauth_local(port: int) -> ProbeResult:
    ok, detail = await asyncio.to_thread(_tcp, "127.0.0.1", port)
    if not ok:
        return ProbeResult(
            "OAuth local",
            False,
            f"127.0.0.1:{port} — {detail}",
            "Запусти oauth_server.py / run.bat окремим вікном",
        )
    http_ok, http_detail = await _http_status(f"http://127.0.0.1:{port}/", timeout=5)
    return ProbeResult(
        "OAuth local",
        http_ok,
        http_detail if http_ok else f"TCP OK, HTTP — {http_detail}",
        "" if http_ok else "oauth_server слухає порт, але HTTP не відповідає",
    )


async def probe_oauth_public(base_url: str) -> ProbeResult:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ProbeResult(
            "OAuth public",
            False,
            "OAUTH_CALLBACK_BASE_URL порожній",
            "Постав публічний HTTPS (Cloudflare Tunnel)",
        )
    ok, detail = await _http_status(base + "/", timeout=15)
    hint = ""
    if not ok:
        if "522" in detail:
            hint = "CF 522 = origin down — cloudflared / firewall / oauth_server"
        elif "1033" in detail:
            hint = "CF 1033 = tunnel не підключений — перезапусти cloudflared"
        elif "524" in detail or "timed out" in detail.lower():
            hint = "CF 524/timeout = origin повільний або зависає"
        else:
            hint = "Перевір tunnel → http://127.0.0.1:PORT"
    return ProbeResult("OAuth public", ok, f"{base} → {detail}", hint)


async def probe_vinted_proxy() -> ProbeResult:
    proxy = (os.getenv("VINTED_HTTP_PROXY") or "").strip()
    pool_hint = ""
    pool_ready = 0
    try:
        import vinted_proxy_pool as vpp

        st = vpp.get_pool().status()
        pool_ready = int(st.get("ready") or 0)
        role = st.get("mac_role") or "backup"
        pool_hint = f"pool ready={st.get('ready')}/{st.get('total')} role={role}"
        if not proxy and st.get("total", 0) > 0:
            return ProbeResult("Vinted proxy", True, pool_hint)
    except Exception as exc:
        pool_hint = f"pool err: {exc}"

    if not proxy:
        return ProbeResult(
            "Vinted proxy",
            True,
            f"немає VINTED_HTTP_PROXY ({pool_hint or 'no pool'})",
            "Для fr/uk DC IP часто Datadome — потрібен живий residential proxy pool",
        )

    parsed = urlparse(proxy)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ok, detail = await asyncio.to_thread(_tcp, host, port, 4.0)
    if not ok:
        # Mac як backup: тунель down — OK, якщо є живий пул
        if pool_ready > 0:
            return ProbeResult(
                "Vinted proxy",
                True,
                f"Mac {host}:{port} down ({detail}); using pool — {pool_hint}",
            )
        return ProbeResult(
            "Vinted proxy",
            False,
            f"{host}:{port} — {detail}" + (f"; {pool_hint}" if pool_hint else ""),
            "Mac→UA tunnel або вручну завантажений residential proxy pool",
        )
    return ProbeResult(
        "Vinted proxy",
        True,
        f"TCP {host}:{port} OK" + (f"; {pool_hint}" if pool_hint else ""),
    )


async def probe_ebay_api() -> ProbeResult:
    env = (os.getenv("EBAY_ENVIRONMENT") or "production").strip()
    host = "api.sandbox.ebay.com" if env == "sandbox" else "api.ebay.com"
    try:
        await asyncio.to_thread(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        return ProbeResult(
            "eBay API",
            False,
            f"DNS {host} — {exc}",
            "DNS/outbound на Windows-сервері",
        )
    ok, detail = await asyncio.to_thread(_tcp, host, 443, 8.0)
    if not ok:
        return ProbeResult(
            "eBay API",
            False,
            f"TCP {host}:443 — {detail}",
            "Firewall outbound HTTPS / ConnectError у логах",
        )
    return ProbeResult("eBay API", True, f"TCP {host}:443 OK")


async def probe_vinted_http(domains: list[str] | None = None) -> list[ProbeResult]:
    """HTTP-проба homepage для кожного домену (de/fr/uk/…)."""
    proxy: str | None = None
    proxy_unavailable_detail = ""
    try:
        import vinted_proxy_pool as vpp

        pool = vpp.get_pool()
        st = pool.status()
        # VINTED_HTTP_PROXY is usually a Mac *backup*. Do not blindly use a
        # dead 127.0.0.1 tunnel when a separate residential pool exists.
        if st.get("mac_role") == "preferred" and st.get("preferred_alive"):
            candidate = vpp.preferred_proxy_url()
            if candidate and vpp.probe_proxy(candidate, timeout=3.0):
                proxy = candidate
        if proxy is None:
            # Health checks must not revive/cycle a cooled IP. Select only a
            # presently usable pool proxy, otherwise report that honestly.
            proxy = pool._find_live_pool_proxy(unverified_fallback=False)
        if proxy is None and st.get("preferred_alive"):
            candidate = vpp.preferred_proxy_url()
            if candidate and vpp.probe_proxy(candidate, timeout=3.0):
                proxy = candidate
        if proxy is None:
            proxy_unavailable_detail = (
                "немає живого Vinted proxy "
                f"(pool ready={st.get('ready')}/{st.get('total')}; "
                f"Mac {st.get('mac_role') or 'backup'}="
                f"{'up' if st.get('preferred_alive') else 'down'})"
            )
    except Exception as exc:
        proxy_unavailable_detail = f"proxy-pool unavailable: {type(exc).__name__}"

    hosts = {
        "de": "www.vinted.de",
        "fr": "www.vinted.fr",
        "uk": "www.vinted.co.uk",
        "us": "www.vinted.com",
    }
    codes = domains or ["de", "fr", "uk", "es", "it", "pl"]
    results: list[ProbeResult] = []

    import urllib.error
    import urllib.request

    def _one(code: str) -> ProbeResult:
        host = hosts.get(code, f"www.vinted.{code}")
        url = f"https://{host}/"

        if proxy is None:
            # A direct DC probe is not representative of the parser and may
            # trigger Datadome. Never send this diagnostic through a dead Mac
            # backup tunnel either.
            return ProbeResult(
                f"Vinted.{code}",
                False,
                proxy_unavailable_detail or "немає proxy для безпечної проби",
                "Спершу /vinted_proxies test; якщо ready=0 — онови residential IP",
            )

        def _do() -> tuple[bool, str]:
            handlers = []
            if proxy:
                handlers.append(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
            opener = (
                urllib.request.build_opener(*handlers)
                if handlers
                else urllib.request.build_opener()
            )
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "marketplace-watcher-silence-probe/1.0"},
            )
            try:
                with opener.open(req, timeout=20) as resp:
                    return True, f"HTTP {resp.status}" + (" via proxy" if proxy else "")
            except urllib.error.HTTPError as exc:
                if exc.code in {401, 403, 429, 503}:
                    return False, f"HTTP {exc.code}"
                if 300 <= exc.code < 500:
                    return True, f"HTTP {exc.code}"
                return False, f"HTTP {exc.code}: {exc.reason}"

        try:
            ok, detail = _do()
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        hint = ""
        if not ok:
            hint = "Datadome/proxy/мережа — дивись VINTED_* і pool"
        return ProbeResult(f"Vinted.{code}", ok, detail, hint)

    for code in codes:
        results.append(await asyncio.to_thread(_one, code))
    return results


async def _vinted_domains_from_watches(db_path: str) -> list[str]:
    try:
        from db import get_active_watches

        watches = await get_active_watches(db_path)
        domains: set[str] = set()
        for w in watches:
            if w.platform != "vinted":
                continue
            try:
                params = json.loads(w.params_json or "{}")
            except Exception:
                params = {}
            domains.add(str(params.get("domain") or "de").lower())
        return sorted(domains) or ["de", "fr", "uk", "es", "it", "pl"]
    except Exception:
        return ["de", "fr", "uk", "es", "it", "pl"]


async def probe_active_watches(db_path: str) -> ProbeResult:
    try:
        from db import get_active_watches

        watches = await get_active_watches(db_path)
        if not watches:
            return ProbeResult(
                "Watches",
                False,
                "0 активних",
                "Немає що постити — додай/увімкни watches у боті",
            )
        by: dict[str, int] = {}
        for w in watches:
            by[w.platform] = by.get(w.platform, 0) + 1
        parts = ", ".join(f"{k}={v}" for k, v in sorted(by.items()))
        return ProbeResult("Watches", True, parts)
    except Exception as exc:
        return ProbeResult("Watches", False, str(exc), "Перевір DB_PATH / locks")


async def run_endpoint_probes(*, db_path: str, oauth_port: int, oauth_base_url: str) -> list[ProbeResult]:
    """Паралельні проби — тримаємо коротко для TG-алерту."""
    vinted_domains = await _vinted_domains_from_watches(db_path)
    vinted_probes_task = probe_vinted_http(vinted_domains)
    results = await asyncio.gather(
        probe_oauth_local(oauth_port),
        probe_oauth_public(oauth_base_url),
        probe_vinted_proxy(),
        probe_ebay_api(),
        vinted_probes_task,
        probe_active_watches(db_path),
        return_exceptions=True,
    )
    out: list[ProbeResult] = []
    fixed_names = (
        "OAuth local",
        "OAuth public",
        "Vinted proxy",
        "eBay API",
    )
    for name, res in zip(fixed_names, results[:4]):
        if isinstance(res, ProbeResult):
            out.append(res)
        else:
            out.append(ProbeResult(name, False, f"probe crash: {res}"))

    vinted_res = results[4]
    if isinstance(vinted_res, list):
        out.extend(vinted_res)
    elif isinstance(vinted_res, ProbeResult):
        out.append(vinted_res)
    else:
        out.append(ProbeResult("Vinted", False, f"probe crash: {vinted_res}"))

    watches_res = results[5]
    if isinstance(watches_res, ProbeResult):
        out.append(watches_res)
    else:
        out.append(ProbeResult("Watches", False, f"probe crash: {watches_res}"))
    return out


def format_probe_block(probes: list[ProbeResult]) -> str:
    return "\n".join(p.line() for p in probes)


def failed_hints(probes: list[ProbeResult], *, limit: int = 4) -> list[str]:
    hints: list[str] = []
    for p in probes:
        if not p.ok and p.hint:
            hints.append(f"• {p.name}: {p.hint}")
        if len(hints) >= limit:
            break
    return hints
