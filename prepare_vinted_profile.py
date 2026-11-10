import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def base_dir():
    cfg = os.getenv("MAC_VINTED_PROFILE_DIR", "").strip()
    if cfg:
        return Path(cfg).expanduser()
    return Path.home() / "Library" / "Application Support" / "marketplace-vinted"


def main():
    base = base_dir()
    existing = sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []
    if len(sys.argv) < 2:
        print("Профілі в", base)
        for name in existing:
            print("  ", name)
        print("Запустіть: python3 prepare_vinted_profile.py <назва_профілю>")
        return 0
    chrome = os.getenv("MAC_CHROME_PATH", "").strip()
    with sync_playwright() as pw:
        for name in sys.argv[1:]:
            host = {"fr": "www.vinted.fr", "uk": "www.vinted.co.uk", "de": "www.vinted.de"}.get(name, name if name.startswith("www.") else "www." + name)
            print("\n=== %s -> https://%s ===" % (name, host))
            kwargs = {"executable_path": chrome} if chrome else {"channel": "chrome"}
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(base / name),
                headless=False,
                viewport={"width": 1440, "height": 1000},
                **kwargs,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://" + host, wait_until="domcontentloaded")
            print("У вікні: прийміть cookie, оберіть країну, увійдіть в акаунт,")
            print("відкрийте будь-який лот і переконайтесь, що модалок немає, а Buy видно.")
            input("Коли готово, натисніть Enter тут... ")
            ctx.close()
    print("Готово.")
    return 0


sys.exit(main())
