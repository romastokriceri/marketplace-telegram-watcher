"""Measure a safe, read-only Vinted checkout browser path.

The default selection comes from a randomly chosen Vinted purchase intent
already posted by this bot. The Mac agent only opens the listing and detects
login/anti-bot state; it never clicks Buy, chooses delivery, or presses Pay.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from config import load_config
import purchase_intents
from vinted_actor import probe_checkout_on_mac


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item-url", help="HTTPS Vinted item URL; omit for a random recent posted lot")
    parser.add_argument("--max-age-hours", type=float, default=24.0)
    return parser.parse_args()


async def run() -> int:
    args = parse_args()
    config = load_config()
    item_url = args.item_url
    picked = None
    if not item_url:
        picked = purchase_intents.random_recent_vinted_intent(
            max_age_hours=args.max_age_hours,
            db_path=config.purchase_intents_db_path,
        )
        if picked is None:
            print("No recent Vinted purchase intent found; pass --item-url explicitly.", file=sys.stderr)
            return 2
        item_url = picked.url

    result = await probe_checkout_on_mac(item_url=item_url)
    output = {
        "ok": result.ok,
        "code": result.code,
        "message": result.message,
        "domain": result.domain,
        "trace_id": result.trace_id,
        "elapsed_ms": result.elapsed_ms,
        "timings": result.timings,
        "selection": (
            {"intent_id": picked.id, "title": picked.title, "age_source": "random_recent_post"}
            if picked
            else {"age_source": "explicit_url"}
        ),
        "guarantees": ["Buy was not clicked", "Pay was not clicked", "No delivery or payment data was changed"],
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
