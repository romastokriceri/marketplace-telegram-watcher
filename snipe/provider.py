"""Provider router for eBay sniping adapters (BidSlammer, Myibidder, JustSnipe)."""

from __future__ import annotations

import os

from snipe import bidslammer_adapter, justsnipe_adapter, myibidder_adapter

PROVIDERS = {
    "bidslammer": bidslammer_adapter,
    "bidslammer_api": bidslammer_adapter,
    "myibidder": myibidder_adapter,
    "justsnipe": justsnipe_adapter,
}

CANONICAL_NAMES = {
    "bidslammer": "bidslammer",
    "bidslammer_api": "bidslammer",
    "myibidder": "myibidder",
    "justsnipe": "justsnipe",
}


def normalize_provider(name: str | None = None) -> str:
    raw = (name if name is not None else os.getenv("EBAY_SNIPER_PROVIDER", "bidslammer_api")).strip().lower()
    return CANONICAL_NAMES.get(raw, "bidslammer")


def get_adapter(name: str | None = None):
    raw = (name if name is not None else os.getenv("EBAY_SNIPER_PROVIDER", "bidslammer_api")).strip().lower()
    return PROVIDERS.get(raw, bidslammer_adapter)
