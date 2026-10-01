"""Перевірка + ремонт oauth.z4r91.pp.ua (Cloudflare Tunnel + oauth_server).

Error 1033 = cloudflared не запущений / тунель не в мережі.
eBay і Vinted Connect реєстрація падають разом, бо один hostname.

На UA-сервері (після git pull):

  venv\\Scripts\\python.exe scripts\\diagnostics\\oauth_tunnel_fix.py

Або:

  scripts\\oauth_tunnel_fix.bat
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

HOSTNAME = os.getenv("OAUTH_PUBLIC_HOST", "oauth.z4r91.pp.ua").strip()
BASE_URL = (os.getenv("OAUTH_CALLBACK_BASE_URL") or f"https://{HOSTNAME}").rstrip("/")
PORT = int(os.getenv("OAUTH_CALLBACK_PORT") or "8443")
TUNNEL_NAME = os.getenv("CF_TUNNEL_NAME", "oauth-watcher")
# QUIC на UA часто timeout — http2 стабільніше для tunnel edge.
TUNNEL_PROTOCOL = os.getenv("CF_TUNNEL_PROTOCOL", "http2").strip() or "http2"
CF_DIR = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".cloudflared"
BIN_CANDIDATES = [
    ROOT / "tools" / "cloudflared" / "cloudflared.exe",
    Path(r"C:\apps\tools\cloudflared\cloudflared.exe"),
    Path(r"C:\apps\VintedParsWinDoc\tools\cloudflared\cloudflared.exe"),
    Path(os.environ.get("LOCALAPPDATA", "")) / "cloudflared" / "cloudflared.exe",
    Path(r"C:\cloudflared\cloudflared.exe"),
]


def _ok(msg: str) -> None:
    print(f"  OK   {msg}")


def _fail(msg: str) -> None:
    print(f"  FAIL {msg}")


def _warn(msg: str) -> None:
    print(f"  WARN {msg}")


def _info(msg: str) -> None:
    print(f"  --   {msg}")


def find_cloudflared() -> Path | None:
    for p in BIN_CANDIDATES:
        if p.is_file():
            return p
    # PATH
    from shutil import which

    w = which("cloudflared") or which("cloudflared.exe")
    return Path(w) if w else None


def find_venv_python() -> Path:
    p = ROOT / "venv" / "Scripts" / "python.exe"
    return p if p.is_file() else Path(sys.executable)


def tcp_ok(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def process_running(name_substr: str) -> bool:
    """Windows: tasklist. Else: pgrep-ish via psutil if available, else False."""
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {name_substr}"],
            text=True,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return name_substr.lower() in out.lower() and "No tasks" not in out
    except Exception:
        return False


def cloudflared_running() -> bool:
    return process_running("cloudflared.exe")


def start_detached(title: str, args: list[str], cwd: Path | None = None) -> None:
    """Нове cmd-вікно, щоб процес жив після виходу скрипта."""
    cmd_exe = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
    # /k лишає вікно відкритим при помилці
    inner = subprocess.list2cmdline(args)
    full = [cmd_exe, "/c", "start", title, cmd_exe, "/k", inner]
    subprocess.Popen(full, cwd=str(cwd or ROOT))


def check_local_origin(timeout: float = 5.0) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{PORT}/"
    try:
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "oauth-fix-local"})
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
            ms = int((time.monotonic() - t0) * 1000)
            return True, f"HTTP {code} за {ms}ms"
    except urllib.error.HTTPError as exc:
        # FastAPI RedirectResponse інколи як HTTPError
        if 300 <= exc.code < 400:
            return True, f"HTTP {exc.code} redirect"
        return False, f"HTTP {exc.code}"
    except Exception as exc:
        return False, str(exc)


def check_public(timeout: float = 45.0) -> tuple[str, str]:
    """Повертає (status, detail) для public URL та типових CF-помилок."""
    url = BASE_URL + "/"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "oauth-tunnel-fix/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.status
            if 200 <= code < 400:
                return "ok", f"HTTP {code}"
            if code == 524:
                return "error524", "HTTP 524 origin timeout"
            return "fail", f"HTTP {code}"
    except TimeoutError as exc:
        return "timeout", str(exc)
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        low = reason.lower()
        if "timed out" in low or "timeout" in low:
            return "timeout", reason
        if "1033" in reason:
            return "error1033", reason
        if "bad gateway" in low or "502" in low:
            return "error502", f"HTTP 502 Bad Gateway: {reason}"
        return "fail", reason
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:800]
        except Exception:
            pass
        if exc.code == 524 or "524" in body:
            return "error524", "HTTP 524 A Timeout Occurred (origin не відповів)"
        if exc.code == 502 or "502" in body:
            return "error502", "HTTP 502 Bad Gateway (тунель має старий/недоступний origin)"
        if exc.code == 1033 or "1033" in body or "Cloudflare Tunnel error" in body:
            return "error1033", f"HTTP {exc.code} Tunnel error"
        if 300 <= exc.code < 400:
            return "ok", f"HTTP {exc.code} redirect"
        return "fail", f"HTTP {exc.code}"
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "524" in msg:
            return "error524", msg
        if "timed out" in low or "timeout" in low:
            return "timeout", msg
        if "1033" in msg:
            return "error1033", msg
        if "bad gateway" in low or "502" in low:
            return "error502", f"HTTP 502 Bad Gateway: {msg}"
        return "fail", msg


def ensure_protocol_in_config(cfg: Path) -> None:
    """Дописує protocol: http2 якщо немає (QUIC flaky на UA)."""
    text = cfg.read_text(encoding="utf-8", errors="replace")
    if re_search_protocol(text):
        return
    cfg.write_text(f"protocol: {TUNNEL_PROTOCOL}\n" + text, encoding="utf-8")
    _ok(f"у config.yml додано protocol: {TUNNEL_PROTOCOL}")


def ensure_origin_in_config(cfg: Path) -> bool:
    """Keep the tunnel origin in sync with OAUTH_CALLBACK_PORT from .env."""
    text = cfg.read_text(encoding="utf-8", errors="replace")
    origin = f"http://127.0.0.1:{PORT}"
    lines = text.splitlines(keepends=True)
    changed = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("service: http://127.0.0.1:"):
            ending = "\n" if line.endswith("\n") else ""
            indent = line[: len(line) - len(line.lstrip())]
            replacement = f"{indent}service: {origin}{ending}"
            if line != replacement:
                changed = True
            out.append(replacement)
        else:
            out.append(line)
    if changed:
        cfg.write_text("".join(out), encoding="utf-8")
        _ok(f"config.yml origin оновлено на {origin}")
        return True
    else:
        _ok(f"config.yml origin уже {origin}")
        return False


def re_search_protocol(text: str) -> bool:
    for line in text.splitlines():
        if line.strip().startswith("protocol:"):
            return True
    return False


def kill_cloudflared() -> None:
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", "cloudflared.exe"],
            check=False,
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass
    time.sleep(2)


def start_tunnel(bin_path: Path) -> bool:
    start_detached(
        "cloudflared-oauth",
        [
            str(bin_path),
            "tunnel",
            "--protocol",
            TUNNEL_PROTOCOL,
            "run",
            TUNNEL_NAME,
        ],
        cwd=ROOT,
    )
    time.sleep(5)
    return cloudflared_running()


def ensure_oauth_server(py: Path, *, force_restart: bool = False) -> bool:
    print("\n=== oauth_server (localhost) ===")
    if force_restart:
        _warn("рестарт oauth_server")
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "python.exe", "/FI", "WINDOWTITLE eq oauth_server*"],
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        # м’якше: просто стартуємо новий на порт — якщо зайнятий, юзер закриє старе вікно
        time.sleep(1)

    if tcp_ok("127.0.0.1", PORT) and not force_restart:
        ok, detail = check_local_origin()
        if ok:
            _ok(f"порт {PORT} слухає · {detail}")
            return True
        _fail(f"порт відкритий, але HTTP поганий: {detail}")
        _info("Закрий старе вікно oauth_server і дай скрипту підняти нове.")

    _fail(f"порт {PORT} — стартую oauth_server.py")
    oauth = ROOT / "oauth_server.py"
    if not oauth.is_file():
        _fail(f"немає {oauth}")
        return False
    start_detached("oauth_server", [str(py), str(oauth)], cwd=ROOT)
    for _ in range(20):
        time.sleep(1)
        if not tcp_ok("127.0.0.1", PORT):
            continue
        ok, detail = check_local_origin()
        if ok:
            _ok(f"oauth_server піднявся · {detail}")
            return True
    _fail("oauth_server не відповідає HTTP за 20с — глянь вікно oauth_server")
    return False


def ensure_cloudflared(bin_path: Path, *, force_restart: bool = False) -> bool:
    print("\n=== cloudflared tunnel ===")
    cfg = CF_DIR / "config.yml"
    if not cfg.is_file():
        _fail(f"немає {cfg}")
        _info("Спочатку: scripts\\cloudflare_tunnel_setup.bat")
        return False
    _ok(f"config: {cfg}")
    ensure_protocol_in_config(cfg)
    origin_changed = ensure_origin_in_config(cfg)

    if (force_restart or origin_changed) and cloudflared_running():
        _warn("рестарт cloudflared з protocol=" + TUNNEL_PROTOCOL)
        kill_cloudflared()

    if cloudflared_running() and not force_restart:
        _ok("cloudflared.exe уже в процесах")
        return True

    _warn(f"стартую tunnel run --protocol {TUNNEL_PROTOCOL}")
    if start_tunnel(bin_path):
        _ok("cloudflared запущено")
        return True
    _fail("процес cloudflared не з’явився — глянь вікно cloudflared-oauth")
    return False


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    print("oauth tunnel check + fix")
    print(f"  public = {BASE_URL}")
    print(f"  origin = http://127.0.0.1:{PORT}")
    print(f"  tunnel = {TUNNEL_NAME}")
    print(f"  protocol = {TUNNEL_PROTOCOL}")
    print(f"  cwd    = {ROOT}")

    py = find_venv_python()
    _info(f"python = {py}")

    bin_path = find_cloudflared()
    if bin_path is None:
        _fail("cloudflared.exe не знайдено")
        _info("Запусти scripts\\cloudflare_tunnel_setup.bat один раз")
        return 1
    _ok(f"cloudflared = {bin_path}")

    oauth_ok = ensure_oauth_server(py)
    tunnel_ok = ensure_cloudflared(bin_path)

    print("\n=== Публічний URL ===")
    time.sleep(3)
    status, detail = check_public()
    if status == "ok":
        _ok(f"{BASE_URL}/ → {detail}")
        print("\nГотово. Реєстрація eBay / Vinted Connect знову через цей URL.")
        return 0 if oauth_ok and tunnel_ok else 1

    if status in {"timeout", "error1033", "error502", "error524", "fail"}:
        _fail(f"{BASE_URL}/ → {detail}")
        if status == "error524":
            _info(f"524 = тунель є, але origin :{PORT} не відповів вчасно.")
            _info("Рестарт oauth_server (без редіректу на t.me)…")
            oauth_ok = ensure_oauth_server(py, force_restart=True)
        if status in {"timeout", "error1033", "error502"}:
            _info("502/1033/timeout: рестарт тунелю з оновленим origin та http2…")
            tunnel_ok = ensure_cloudflared(bin_path, force_restart=True)
        elif status == "error524":
            # часто досить оновити origin; тунель лишаємо, або легкий рестарт
            tunnel_ok = ensure_cloudflared(bin_path, force_restart=True)
        _warn("чекаю 10с…")
        time.sleep(10)
        status2, detail2 = check_public()
        if status2 == "ok":
            _ok(f"після рестарту OK → {detail2}")
            return 0 if oauth_ok and tunnel_ok else 1
        _fail(f"досі погано: {detail2}")
        ok_local, local_detail = check_local_origin()
        if ok_local:
            _ok(f"локально origin OK: {local_detail}")
            _info("Тоді проблема CF↔tunnel. У вікні cloudflared — Registered…?")
        else:
            _fail(f"локально origin: {local_detail}")
            _info("Закрий ВСІ старі python oauth_server, запусти run.bat / oauth знову.")
        _info("Потім: curl.exe -s -o NUL -w \"%{http_code}\" " + BASE_URL + "/")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
