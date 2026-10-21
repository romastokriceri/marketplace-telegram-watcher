"""Live smoke check for deterministic and model-backed AI filter decisions."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path


_ROOT_OVERRIDE = os.getenv("OMNIROUTER_DIAGNOSTIC_ROOT", "").strip()
PROJECT_ROOT = (
    Path(_ROOT_OVERRIDE)
    if _ROOT_OVERRIDE
    else Path(__file__).resolve().parents[2]
)
sys.path.insert(0, str(PROJECT_ROOT))


async def _run(base_url: str | None) -> int:
    from urllib.parse import urlparse

    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    from ai_filter import AiFilter
    from config import load_config

    config = load_config()
    models = config.omnirouter_models or []
    effective_base_url = base_url or config.omnirouter_base_url
    parsed_base = urlparse(effective_base_url)
    safe_transport = (
        parsed_base.scheme == "https" and bool(parsed_base.netloc)
        or parsed_base.scheme == "http"
        and parsed_base.hostname in {"localhost", "127.0.0.1", "::1"}
    ) and not parsed_base.username
    if not safe_transport:
        print("FAIL: use HTTPS or a loopback HTTP AI_BASE_URL.")
        return 1
    ai_filter = AiFilter(
        api_key=config.omnirouter_api_key,
        models=models,
        enabled=config.ai_filter_enabled,
        base_url=effective_base_url,
        timeout=20,
    )
    print(f"AI filter: {'enabled' if ai_filter.enabled else 'DISABLED'}")
    print(f"Models: {', '.join(models) if models else '[none]'}")
    if not ai_filter.enabled:
        print("FAIL: AI_FILTER_ENABLED or AI_API_KEY is missing.")
        return 1

    checks = (
        (
            "hard reject: plush",
            ["my little pony"],
            "MLP Plushie Soft Toy",
            False,
        ),
        (
            "title allow-list: known doll",
            ["monster high"],
            "Monster High Draculaura Doll",
            True,
        ),
        (
            "model decision: collectible doll",
            ["monster high"],
            "Monster High Ghoul Spirit Ghoulia Yelps 2012 loose",
            True,
        ),
        (
            "model decision: branded accessory",
            ["monster high"],
            "Monster High metal keychain with logo",
            False,
        ),
    )
    errors = 0
    for label, keywords, title, expected in checks:
        actual = await ai_filter.is_relevant(keywords, title)
        passed = actual is expected
        print(f"{'PASS' if passed else 'FAIL'}: {label}: expected={expected} actual={actual}")
        errors += not passed
    print(f"\nSummary: {'OK' if errors == 0 else f'{errors} failed check(s)'}.")
    return int(errors > 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        help="Override AI_BASE_URL for this run (HTTP is allowed only on loopback).",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.base_url))


if __name__ == "__main__":
    sys.exit(main())
