"""Provider router for eBay sniping adapters (BidSlammer, Myibidder, JustSnipe)."""

from __future__ import annotations

import logging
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


logger = logging.getLogger(__name__)


def is_bidslammer_configured(name: str | None) -> bool:
    """True only when EBAY_SNIPER_PROVIDER names BidSlammer (any alias).

    An empty value means "no sniper configured", not "BidSlammer", so buttons
    and the status monitor stay off until the operator sets a provider.
    """
    raw = (name or "").strip().lower()
    return bool(raw) and normalize_provider(raw) == "bidslammer"


def get_adapter(name: str | None = None):
    raw = (name if name is not None else os.getenv("EBAY_SNIPER_PROVIDER", "bidslammer_api")).strip().lower()
    adapter = PROVIDERS.get(raw)
    if adapter is None and raw:
        # Unknown names fall back to BidSlammer for compatibility, but say so
        # loudly: a typo must not silently route snipes to another provider.
        logger.warning("Unknown EBAY_SNIPER_PROVIDER=%r, using bidslammer", raw)
        return bidslammer_adapter
    return adapter or bidslammer_adapter
