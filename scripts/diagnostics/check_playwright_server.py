"""Check that the headless Chromium runtime works on the server.

Run from the project root with the same venv as run.py:
    python scripts/diagnostics/check_playwright_server.py
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")


async def main() -> None:
    from vinted_browser_manager import check_runtime

    await check_runtime()
    print("OK: Playwright Chromium can start in server/headless mode.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except Exception as exc:
        raise SystemExit(f"FAIL: {exc}") from exc
