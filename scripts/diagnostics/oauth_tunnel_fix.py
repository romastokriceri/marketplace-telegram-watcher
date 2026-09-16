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


def check_public() -> tuple[str, str]:
    """Повертає (status, detail): ok | error1033 | fail | http_N."""
    url = BASE_URL + "/"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "oauth-tunnel-fix/1.0"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            code = resp.status
            if 200 <= code < 400:
                return "ok", f"HTTP {code}"
            return "fail", f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        if exc.code == 1033 or "1033" in body or "Cloudflare Tunnel error" in body:
            return "error1033", f"HTTP {exc.code} Tunnel error"
        if 300 <= exc.code < 400:
            return "ok", f"HTTP {exc.code} redirect"
        return "fail", f"HTTP {exc.code}"
    except Exception as exc:
        msg = str(exc)
        if "1033" in msg:
            return "error1033", msg
        return "fail", msg


def ensure_oauth_server(py: Path) -> bool:
    print("\n=== oauth_server (localhost) ===")
    if tcp_ok("127.0.0.1", PORT):
        _ok(f"порт {PORT} слухає")
        return True
    _fail(f"порт {PORT} закритий — стартую oauth_server.py")
    oauth = ROOT / "oauth_server.py"
    if not oauth.is_file():
        _fail(f"немає {oauth}")
        return False
    start_detached("oauth_server", [str(py), str(oauth)], cwd=ROOT)
    for _ in range(15):
        time.sleep(1)
        if tcp_ok("127.0.0.1", PORT):
            _ok(f"oauth_server піднявся на :{PORT}")
            return True
    _fail("oauth_server не відкрив порт за 15с — глянь вікно oauth_server")
    return False


def ensure_cloudflared(bin_path: Path) -> bool:
    print("\n=== cloudflared tunnel ===")
    cfg = CF_DIR / "config.yml"
    if not cfg.is_file():
        _fail(f"немає {cfg}")
        _info("Спочатку: scripts\\cloudflare_tunnel_setup.bat")
        return False
    _ok(f"config: {cfg}")

    if cloudflared_running():
        _ok("cloudflared.exe уже в процесах")
    else:
        _warn("cloudflared не запущений — стартую tunnel run")
        start_detached(
            "cloudflared-oauth",
            [str(bin_path), "tunnel", "run", TUNNEL_NAME],
            cwd=ROOT,
        )
        time.sleep(4)
        if cloudflared_running():
            _ok("cloudflared запущено")
        else:
            _fail("процес cloudflared не з’явився — глянь вікно cloudflared-oauth")
            return False

    return True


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
    # даємо тунелю час зареєструвати конекшени
    time.sleep(3)
    status, detail = check_public()
    if status == "ok":
        _ok(f"{BASE_URL}/ → {detail}")
        print("\nГотово. Реєстрація eBay / Vinted Connect знову через цей URL.")
        return 0 if oauth_ok and tunnel_ok else 1

    if status == "error1033":
        _fail(f"{BASE_URL}/ → Error 1033 (Tunnel offline)")
        _info("Cloudflare не бачить cloudflared.")
        _info("1) Залиш відкритим вікно cloudflared-oauth (Registered tunnel connection).")
        _info("2) Windows: не гаси сесію RDP повністю, або постав cloudflared як service:")
        _info(f"     {bin_path} service install")
        _info("     net start cloudflared")
        _info("3) DNS: CNAME oauth → <tunnel-id>.cfargotunnel.com Proxied")
        # друга спроба рестарту
        if tunnel_ok:
            _warn("Чекаю 8с і перевіряю ще раз…")
            time.sleep(8)
            status2, detail2 = check_public()
            if status2 == "ok":
                _ok(f"повторно OK → {detail2}")
                return 0
            _fail(f"досі погано: {detail2}")
        return 2

    _fail(f"{BASE_URL}/ → {detail}")
    if not oauth_ok:
        _info("Спочатку полагодь локальний oauth_server.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
