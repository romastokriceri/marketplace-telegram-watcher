"""Відкриває Cloudflare login у Chrome Incognito + запускає tunnel setup.

На сервері:

  venv\\Scripts\\python.exe scripts\\diagnostics\\cloudflare_tunnel_wizard.py

Або одразу батник:

  scripts\\cloudflare_tunnel_setup.bat
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOSTNAME = os.getenv("OAUTH_PUBLIC_HOST", "oauth.z4r91.pp.ua")
ORIGIN = os.getenv("OAUTH_ORIGIN", "http://127.0.0.1:8443")
TUNNEL_NAME = os.getenv("CF_TUNNEL_NAME", "oauth-watcher")
LOGIN_URL = "https://dash.cloudflare.com/login"


def _chrome_paths() -> list[Path]:
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    return [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]


def open_chrome_incognito(url: str) -> bool:
    for path in _chrome_paths():
        if path.is_file():
            subprocess.Popen([str(path), "--incognito", url], close_fds=True)
            print(f"  Chrome Incognito: {path}")
            return True
    # last resort
    try:
        import webbrowser

        webbrowser.open(url)
    except Exception:
        pass
    print("  WARN: Chrome не знайдено — відкрито звичайний браузер.")
    return False


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    print("Cloudflare Tunnel wizard")
    print(f"  hostname = {HOSTNAME}")
    print(f"  origin   = {ORIGIN}")
    print(f"  tunnel   = {TUNNEL_NAME}")
    print()
    print("1) Відкриваю dash.cloudflare.com у Chrome Incognito…")
    open_chrome_incognito(LOGIN_URL)
    input("   Enter після логіну / реєстрації… ")

    bat = ROOT / "scripts" / "cloudflare_tunnel_setup.bat"
    print()
    print("2) Далі батник: скачає cloudflared, tunnel login, DNS, run.")
    print(f"     {bat}")
    ans = input("Запустити cloudflare_tunnel_setup.bat зараз? [Y/n] ").strip().lower()
    if ans in ("", "y", "yes", "т", "так"):
        if not bat.is_file():
            print(f"FAIL: немає {bat} — git pull")
            return 1
        cmd_exe = shutil.which("cmd") or r"C:\Windows\System32\cmd.exe"
        subprocess.Popen(
            [cmd_exe, "/c", "start", "cf-tunnel-setup", cmd_exe, "/k", str(bat)],
            cwd=str(ROOT),
            env={
                **os.environ,
                "PATH": r"C:\Windows\System32;C:\Windows;"
                + os.environ.get("PATH", ""),
            },
        )
        print("Окреме вікно: Authorize cloudflared (Incognito), далі Enter там.")
        return 0

    print("Ручний мінімум: scripts\\cloudflare_tunnel_setup.bat")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
