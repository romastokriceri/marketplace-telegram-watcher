"""Low-frequency result notifications for provider-managed eBay snipes.

Each cycle does two things for every ``scheduled`` BidSlammer row:

1. ``check_status``: a definitive provider answer moves the row to ``won`` or
   ``lost``.
2. Reconcile: a row without a definitive answer must still be live at the
   provider.  One ``getUserItems`` call per cycle tells us; a row missing from
   it for ``MISSING_POLLS_BEFORE_ERROR`` consecutive cycles becomes ``error``
   (``MissingAtProvider``).  We cannot tell a manual cancel from a removed
   listing, so the row is never guessed to be ``lost`` or ``cancelled``.

An unreadable provider answer (network, auth, bad shape) never changes state.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from html import escape

from telegram.ext import Application

import snipes_db
from config import Config
from snipe import bidslammer_adapter
from snipe.provider import is_bidslammer_configured

logger = logging.getLogger(__name__)
POLL_SECONDS = 300
MISSING_POLLS_BEFORE_ERROR = 2
ERROR_MISSING = "MissingAtProvider"
ERROR_OUTBID = "MaxBidExceeded"
ERROR_STALE_NOT_LIVE = "StaleNotLive"

# snipe id -> consecutive cycles in which the row was absent at the provider.
# In memory on purpose: a restart only delays the verdict by one cycle.
_MISSES: dict[int, int] = {}


async def _notify(application: Application, snipe, text: str) -> None:
    try:
        await application.bot.send_message(snipe.owner_chat_id, text, parse_mode="HTML")
    except Exception:
        logger.exception("Could not send BidSlammer notice for snipe=%s", snipe.id)


async def _apply_final(application: Application, config: Config, snipe, result) -> None:
    title = escape(snipe.title or snipe.item_id)
    if result.won:
        text = (
            f"✅ <b>eBay-аукціон виграно</b>\n"
            f"{title}\n"
            f"Max bid: {snipe.max_bid:.2f} {snipe.currency}\n"
            f"BidSlammer: {escape(result.status)}"
        )
        status, error_code = "won", ""
    else:
        detail = escape(result.message or result.status)
        text = (
            f"❌ <b>eBay-аукціон не виграно</b>\n"
            f"{title}\n"
            f"Причина від BidSlammer: {detail}"
        )
        status, error_code = "lost", result.error_code or "ProviderRejected"
    if not snipes_db.set_provider_result(
        snipe.id, status, result.status, error_code, "bidslammer", config.snipes_db_path,
        expected_status="scheduled",
    ):
        return  # the row changed meanwhile (e.g. user cancelled): stay silent
    await _notify(application, snipe, text)


async def _price_exceeds_max(config: Config, snipe) -> bool:
    """True only if eBay says the lot is active and the lowest bid that can
    still lead is above our max bid. Any doubt (no token, API error) is False."""
    from ebay_token import ensure_fresh_token
    from ebay_trading import bid_increment, get_item_status
    from snipe_handlers import resolve_ebay_account_chat_id  # lazy: avoids import cycle

    try:
        chat_id, state = resolve_ebay_account_chat_id(snipe.owner_chat_id, config)
        if chat_id is None or state != "ok":
            return False
        token = await ensure_fresh_token(chat_id, config)
        if token is None:
            return False
        item = await get_item_status(
            snipe.item_id, token, config.ebay_environment, marketplace=snipe.marketplace
        )
    except Exception:
        logger.warning("Price check failed for snipe=%s", snipe.id)
        return False
    if item.listing_status != "Active":
        return False
    floor = item.minimum_to_bid
    if floor is None and item.current_price is not None:
        floor = (
            item.current_price if item.bid_count <= 0
            else round(item.current_price + bid_increment(item.current_price), 2)
        )
    return floor is not None and floor > snipe.max_bid + 1e-9


async def _withdraw_if_outbid(application: Application, config: Config, snipe) -> None:
    """Max bid can no longer win: take the snipe out of BidSlammer."""
    if not await _price_exceeds_max(config, snipe):
        return
    from snipe_connect import resolve_user_bidslammer_api_key

    api_key = resolve_user_bidslammer_api_key(snipe.owner_chat_id, config)
    api_kwargs = {"api_key": api_key} if api_key else {}
    removed = await asyncio.to_thread(bidslammer_adapter.remove, snipe.item_id, **api_kwargs)
    if not removed.ok:  # keep the row as is; the next cycle tries again
        return
    if not snipes_db.set_provider_result(
        snipe.id, "cancelled", "outbid", ERROR_OUTBID, "bidslammer",
        config.snipes_db_path, expected_status="scheduled",
    ):
        return
    await _notify(
        application, snipe,
        f"🏳️ <b>Знімаюсь з гонки</b>\n"
        f"{escape(snipe.title or snipe.item_id)}\n"
        f"Ціна лота вже вища за твій max bid ({snipe.max_bid:.2f} {snipe.currency}). "
        "Снайп видалено з BidSlammer.",
    )


async def _recover_stale(
    application: Application, config: Config, stale: list, live: dict[str, Decimal]
) -> None:
    """Settle rows a crash left as ``StalePending`` using the provider's list.

    * live at the provider with exactly our max bid -> ``scheduled`` again
      (unless another active row already owns the lot);
    * absent from the provider's current list -> ``StaleNotLive``;
    * live with a different bid -> untouched, stays visible in /snipes.
    """
    for snipe in stale:
        title = escape(snipe.title or snipe.item_id)
        if snipe.item_id not in live:
            if snipes_db.set_provider_result(
                snipe.id, "error", "not_live", ERROR_STALE_NOT_LIVE, "bidslammer",
                config.snipes_db_path, expected_status="error",
            ):
                await _notify(
                    application, snipe,
                    f"⚠️ <b>Снайп не знайдено у BidSlammer</b>\n{title}\n"
                    "Після збою бота ставку не підтверджено, серед активних її немає. "
                    "Якщо лот уже завершився, перевір результат у Dashboard; "
                    "інакше постав снайп заново.",
                )
            continue
        ours = Decimal(str(snipe.max_bid)).quantize(Decimal("0.01"))
        if live[snipe.item_id] != ours:
            continue  # unexpected bid at the provider: leave it for the owner
        if snipes_db.get_active_provider_snipe(
            snipe.item_id, "bidslammer", config.snipes_db_path
        ) is not None:
            continue  # a newer row owns this lot: never create a duplicate
        if snipes_db.set_provider_result(
            snipe.id, "scheduled", "recovered", "", "bidslammer",
            config.snipes_db_path, expected_status="error",
        ):
            await _notify(
                application, snipe,
                f"✅ <b>Снайп відновлено</b>\n{title}\n"
                f"BidSlammer тримає ставку {ours} {snipe.currency}; бот знову стежить за нею.",
            )


async def _poll_once(
    application: Application, config: Config, misses: dict[int, int] | None = None
) -> None:
    if not is_bidslammer_configured(config.ebay_sniper_provider):
        return
    if misses is None:
        misses = _MISSES
    snipes = snipes_db.get_scheduled_provider_snipes("bidslammer", config.snipes_db_path)

    from snipe_connect import resolve_user_bidslammer_api_key

    open_rows = []
    for snipe in snipes:
        api_key = resolve_user_bidslammer_api_key(snipe.owner_chat_id, config)
        api_kwargs = {"api_key": api_key} if api_key else {}
        try:
            result = await asyncio.to_thread(
                bidslammer_adapter.check_status, snipe.item_id, **api_kwargs
            )
        except Exception:
            # One bad row (e.g. malformed item_id) must not starve the others.
            logger.exception("BidSlammer status check failed for snipe=%s", snipe.id)
            continue
        if result.terminal:
            misses.pop(snipe.id, None)
            await _apply_final(application, config, snipe, result)
        else:
            open_rows.append(snipe)

    # Forget counters of rows that are no longer waiting for a verdict.
    for snipe_id in set(misses) - {s.id for s in open_rows}:
        del misses[snipe_id]
    stale = snipes_db.get_stale_provider_snipes(
        "bidslammer", None, config.snipes_db_path
    )
    if not open_rows and not stale:
        return

    live_by_key: dict[str | None, dict[str, Decimal] | None] = {}
    for snipe in [*stale, *open_rows]:
        key = resolve_user_bidslammer_api_key(snipe.owner_chat_id, config)
        if key not in live_by_key:
            api_kwargs = {"api_key": key} if key else {}
            live_by_key[key] = await asyncio.to_thread(
                bidslammer_adapter.list_current, **api_kwargs
            )

    stale_by_key: dict[str | None, list] = {}
    for snipe in stale:
        key = resolve_user_bidslammer_api_key(snipe.owner_chat_id, config)
        stale_by_key.setdefault(key, []).append(snipe)
    for key, group in stale_by_key.items():
        live = live_by_key.get(key)
        if live is not None:
            await _recover_stale(application, config, group, live)

    for snipe in open_rows:
        key = resolve_user_bidslammer_api_key(snipe.owner_chat_id, config)
        live = live_by_key.get(key)
        if live is None:  # untrustworthy answer: keep everything as it is
            continue
        if snipe.item_id in live:
            misses.pop(snipe.id, None)
            await _withdraw_if_outbid(application, config, snipe)
            continue
        count = misses.get(snipe.id, 0) + 1
        if count < MISSING_POLLS_BEFORE_ERROR:
            misses[snipe.id] = count
            continue
        misses.pop(snipe.id, None)
        if not snipes_db.set_provider_result(
            snipe.id, "error", "missing", ERROR_MISSING, "bidslammer",
            config.snipes_db_path, expected_status="scheduled",
        ):
            continue
        await _notify(
            application, snipe,
            f"⚠️ <b>Снайп зник у BidSlammer</b>\n"
            f"{escape(snipe.title or snipe.item_id)}\n"
            "Його скасовано вручну, лот знято або результат ще не підтверджено. "
            "Перевір Dashboard BidSlammer: бот більше не вважає цей снайп активним.",
        )


async def run(application: Application, config: Config) -> None:
    """Never crash Telegram polling because a sniper provider is unavailable."""
    while True:
        try:
            await _poll_once(application, config)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("BidSlammer status monitor failed")
        await asyncio.sleep(POLL_SECONDS)
