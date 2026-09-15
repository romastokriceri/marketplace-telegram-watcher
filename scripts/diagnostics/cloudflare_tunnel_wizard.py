"""Відкриває Cloudflare login у браузері + підказки для Tunnel (oauth → :8443).

На сервері (після git pull):

  venv\\Scripts\\python.exe scripts\\diagnostics\\cloudflare_tunnel_wizard.py

Або батник з автозавантаженням cloudflared:

  scripts\\cloudflare_tunnel_setup.bat
"""

from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOSTNAME = os.getenv("OAUTH_PUBLIC_HOST", "oauth.z4r91.pp.ua")
ORIGIN = os.getenv("OAUTH_ORIGIN", "http://127.0.0.1:8443")
TUNNEL_NAME = os.getenv("CF_TUNNEL_NAME", "oauth-watcher")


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
    print("1) Відкриваю dash.cloudflare.com — залогінься / зареєструйся.")
    webbrowser.open("https://dash.cloudflare.com/login")
    input("   Enter після логіну в браузері… ")

    print()
    print("2) Далі зручніше батник (скачає cloudflared і зробить tunnel login):")
    bat = ROOT / "scripts" / "cloudflare_tunnel_setup.bat"
    print(f"     {bat}")
    print()
    ans = input("Запустити cloudflare_tunnel_setup.bat зараз? [Y/n] ").strip().lower()
    if ans in ("", "y", "yes", "т", "так"):
        if not bat.is_file():
            print(f"FAIL: немає {bat} — зроби git pull")
            return 1
        # start new console so tunnel can stay open
        subprocess.Popen(
            ["cmd", "/c", "start", "cf-tunnel-setup", "cmd", "/k", str(bat)],
            cwd=str(ROOT),
        )
        print("Окреме вікно запущено: Authorize cloudflared у браузері, далі Enter у тому вікні.")
        return 0

    print()
    print("Ручний мінімум після логіну в Dashboard:")
    print("  cloudflared tunnel login")
    print(f"  cloudflared tunnel create {TUNNEL_NAME}")
    print(f"  cloudflared tunnel route dns {TUNNEL_NAME} {HOSTNAME}")
    print(f"  # config.yml ingress → {ORIGIN}")
    print(f"  cloudflared tunnel run {TUNNEL_NAME}")
    webbrowser.open("https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
