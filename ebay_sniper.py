"""
Сервіс снайпінгу eBay-аукціонів.

Флоу кнопки «Зробити ставку»:
  1) юзер задає макс. суму → запис у snipes.db (pending)
  2) моніторинг ціни: якщо інші вже вище ліміту → notify + cancel
  3) за ~2 хв до кінця PlaceOffer (MaxBid = ліміт; eBay proxy не переплатить)
  4) після кінця лоту: won → лінк Pay Now; lost → notify

Запуск: окремо `python ebay_sniper.py` АБО разом з run.py (asyncio.gather).
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

import snipes_db
import stats
from config import Config, load_config
from ebay_token import ensure_fresh_token
from ebay_trading import (
    EbayTradingError,
    auction_pay_hint_url,
    compute_trend_bid,
    get_item_status,
    get_my_ebay_user_id,
    place_bid,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("ebay_sniper.log", encoding="utf-8"),
    ],
)
from debug_dump import install_debug_logging

install_debug_logging()
logger = logging.getLogger("ebay_sniper")

# Підхоплювати pending заздалегідь (моніторинг з початку, не лише за 2 хв)
RECHECK_INTERVAL_SECONDS = 60
MONITOR_POLL_SECONDS = 45
# За скільки до кінця починаємо «вікно пострілу» (дефолт з config теж ~2 хв)
DEFAULT_FIRE_WINDOW_MS = 120_000
POST_FIRE_POLL_SECONDS = 20
POST_FIRE_MAX_WAIT_SECONDS = 600


async def _notify(
    bot_token: str,
    chat_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    bot = Bot(token=bot_token)
    try:
        await bot.send_message(
            chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode="HTML"
        )
    except TelegramError:
        logger.exception("Could not notify chat_id=%s", chat_id)


async def _notify_owner_and_admin(
    config: Config,
    owner_chat_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    await _notify(
        config.telegram_bot_token, owner_chat_id, text, reply_markup=reply_markup
    )
    if config.owner_chat_id and config.owner_chat_id != owner_chat_id:
        await _notify(
            config.telegram_bot_token,
            config.owner_chat_id,
            f"[admin] {text}",
            reply_markup=reply_markup,
        )


def _still_pending(snipe_id: int, config: Config) -> snipes_db.Snipe | None:
    current = snipes_db.get_snipe(snipe_id, config.snipes_db_path)
    if current is None or current.status != snipes_db.STATUS_PENDING:
        return None
    return current


async def _cancel_outbid(
    snipe: snipes_db.Snipe, config: Config, status_price: float | None
) -> None:
    snipes_db.set_status(
        snipe.id,
        snipes_db.STATUS_CANCELLED,
        f"outbid: current={status_price} max={snipe.max_bid}",
        config.snipes_db_path,
    )
    await stats.record_snipe_outcome_async("cancelled", config.stats_db_path)
    price_txt = (
        f"{status_price:.2f} {snipe.currency}" if status_price is not None else "?"
    )
    await _notify_owner_and_admin(
        config,
        snipe.owner_chat_id,
        f"⏹ Ставку по <b>{snipe.title or snipe.item_id}</b> зупинено.\n"
        f"Поточна ціна {price_txt} уже ≥ твого ліміту "
        f"{snipe.max_bid:.2f} {snipe.currency}.\n"
        f"Снайп #{snipe.id} скасовано.",
    )


async def _monitor_until_fire_window(
    snipe: snipes_db.Snipe, config: Config
) -> snipes_db.Snipe | None:
    """Поки не настав час пострілу — стежимо за ціною / статусом лоту."""
    fire_offset = timedelta(
        milliseconds=snipe.fire_offset_ms or DEFAULT_FIRE_WINDOW_MS
    )
    while True:
        current = _still_pending(snipe.id, config)
        if current is None:
            return None
        snipe = current
        now = datetime.now(timezone.utc)
        fire_at = snipe.end_time_dt() - fire_offset
        if now >= fire_at:
            await _notify_owner_and_admin(
                config,
                snipe.owner_chat_id,
                f"⏳ <b>Вікно пострілу</b> снайп #{snipe.id}\n"
                f"{snipe.title or snipe.item_id}\n"
                f"Ліміт {snipe.max_bid:.2f} {snipe.currency} — зараз ставлю ставку "
                f"на eBay (ще ~15с до ideal timing)…",
            )
            return snipe

        token = await ensure_fresh_token(snipe.owner_chat_id, config)
        if token is None:
            await asyncio.sleep(MONITOR_POLL_SECONDS)
            continue
        try:
            status = await get_item_status(
                snipe.item_id,
                token,
                config.ebay_environment,
                marketplace=snipe.marketplace,
            )
        except EbayTradingError:
            logger.exception("Snipe #%s monitor GetItem failed", snipe.id)
            await asyncio.sleep(MONITOR_POLL_SECONDS)
            continue

        if status.listing_status != "Active":
            snipes_db.set_status(
                snipe.id,
                snipes_db.STATUS_FAILED,
                f"listing status: {status.listing_status}",
                config.snipes_db_path,
            )
            await stats.record_snipe_outcome_async("failed", config.stats_db_path)
            await _notify_owner_and_admin(
                config,
                snipe.owner_chat_id,
                f"❌ Лот {snipe.item_id} більше не активний "
                f"({status.listing_status}). Снайп #{snipe.id} зупинено.",
            )
            return None

        if status.end_time != snipe.end_time_dt():
            snipes_db.update_end_time(
                snipe.id, status.end_time.isoformat(), config.snipes_db_path
            )
            snipe = snipes_db.get_snipe(snipe.id, config.snipes_db_path) or snipe
            logger.info(
                "Snipe #%s end_time updated → %s", snipe.id, snipe.item_end_time
            )

        # Інші вже вище ліміту — немає сенсу чекати пострілу
        floor = status.minimum_to_bid
        if floor is None and status.current_price is not None:
            from ebay_trading import bid_increment

            floor = round(status.current_price + bid_increment(status.current_price), 2)
        if floor is not None and floor > snipe.max_bid + 1e-9:
            await _cancel_outbid(snipe, config, status.current_price)
            return None

        sleep_s = min(
            MONITOR_POLL_SECONDS,
            max(1.0, (fire_at - datetime.now(timezone.utc)).total_seconds()),
        )
        await asyncio.sleep(sleep_s)


async def _fire_trend_bid(snipe: snipes_db.Snipe, config: Config) -> None:
    logger.info(
        "Firing snipe #%s item=%s max=%s (last-%sms window)",
        snipe.id,
        snipe.item_id,
        snipe.max_bid,
        snipe.fire_offset_ms,
    )
    token = await ensure_fresh_token(snipe.owner_chat_id, config)
    if token is None:
        snipes_db.set_status(
            snipe.id,
            snipes_db.STATUS_FAILED,
            "eBay-акаунт не підключений або токен недійсний",
            config.snipes_db_path,
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id}: немає валідного eBay-токена. Перепідключи акаунт.",
        )
        return

    try:
        status = await get_item_status(
            snipe.item_id,
            token,
            config.ebay_environment,
            marketplace=snipe.marketplace,
        )
    except EbayTradingError as exc:
        snipes_db.set_status(
            snipe.id, snipes_db.STATUS_FAILED, str(exc), config.snipes_db_path
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id}: не вдалось зчитати лот перед ставкою: {exc}",
        )
        return

    if status.listing_status != "Active":
        snipes_db.set_status(
            snipe.id,
            snipes_db.STATUS_FAILED,
            f"listing status: {status.listing_status}",
            config.snipes_db_path,
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id}: лот уже {status.listing_status}.",
        )
        return

    place_amount = compute_trend_bid(
        current_price=status.current_price,
        max_bid=snipe.max_bid,
        bid_count=status.bid_count,
        minimum_to_bid=status.minimum_to_bid,
    )
    if place_amount is None:
        await _cancel_outbid(snipe, config, status.current_price)
        return

    # Ближче до кінця вікна (останні ~15с), якщо ще є час
    end = status.end_time
    target = end - timedelta(seconds=15)
    wait = (target - datetime.now(timezone.utc)).total_seconds()
    if wait > 0:
        await asyncio.sleep(wait)
        if _still_pending(snipe.id, config) is None:
            return

    currency = status.currency or snipe.currency
    try:
        result = await place_bid(
            item_id=snipe.item_id,
            max_bid=place_amount,
            currency=currency,
            iaf_token=token,
            environment=config.ebay_environment,
            marketplace=snipe.marketplace,
        )
    except EbayTradingError as exc:
        logger.warning("Snipe #%s PlaceOffer failed: %s", snipe.id, exc)
        snipes_db.set_status(
            snipe.id, snipes_db.STATUS_FAILED, str(exc), config.snipes_db_path
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id} ({snipe.item_id}): ставка не пройшла: {exc}",
        )
        return
    except Exception:
        logger.exception("Snipe #%s crashed on PlaceOffer", snipe.id)
        snipes_db.set_status(
            snipe.id, snipes_db.STATUS_FAILED, "internal error", config.snipes_db_path
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id}: внутрішня помилка. Перевір лот на eBay.",
        )
        return

    snipes_db.set_status(
        snipe.id,
        snipes_db.STATUS_FIRED,
        f"{result.ack}; max={place_amount}",
        config.snipes_db_path,
    )
    await stats.record_snipe_outcome_async("fired", config.stats_db_path)
    cur = status.current_price
    await _notify_owner_and_admin(
        config,
        snipe.owner_chat_id,
        f"🎯 <b>Ставку ПРИЙНЯТО eBay</b> (снайп #{snipe.id})\n"
        f"Лот: {status.title or snipe.item_id}\n"
        f"Було ≈ {cur} {currency}, твій MaxBid {place_amount:.2f} {currency}\n"
        f"Ack: {result.ack}\n"
        f"eBay proxy підніме лише до потрібного рівня ≤ ліміту.\n"
        f"Чекаю кінець лоту → напишу виграш або програш…",
    )
    await _resolve_outcome(snipe, config, token, my_hint=result.high_bidder_user_id)


async def _resolve_outcome(
    snipe: snipes_db.Snipe,
    config: Config,
    token: str,
    *,
    my_hint: str | None,
) -> None:
    my_id = my_hint or await get_my_ebay_user_id(
        token, config.ebay_environment, snipe.marketplace
    )
    deadline = datetime.now(timezone.utc) + timedelta(seconds=POST_FIRE_MAX_WAIT_SECONDS)
    last: object | None = None
    while datetime.now(timezone.utc) < deadline:
        await asyncio.sleep(POST_FIRE_POLL_SECONDS)
        try:
            last = await get_item_status(
                snipe.item_id,
                token,
                config.ebay_environment,
                marketplace=snipe.marketplace,
            )
        except EbayTradingError:
            logger.exception("Snipe #%s post-fire GetItem failed", snipe.id)
            continue
        if last.listing_status in {"Completed", "Ended"}:
            break

    if last is None:
        return

    won = bool(
        my_id
        and last.high_bidder_user_id
        and last.high_bidder_user_id.lower() == my_id.lower()
    )
    pay_url = auction_pay_hint_url(snipe.item_id, snipe.marketplace)
    if won or (
        last.listing_status in {"Completed", "Ended"}
        and last.high_bidder_user_id
        and my_id
        and last.high_bidder_user_id.lower() == my_id.lower()
    ):
        snipes_db.set_status(
            snipe.id, snipes_db.STATUS_WON, "high bidder", config.snipes_db_path
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("💳 Оплатити виграш (Pay Now)", url=pay_url)]]
        )
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"✅ <b>Виграш!</b> Снайп #{snipe.id}\n"
            f"{last.title or snipe.item_id}\n"
            f"Ціна: {last.current_price} {last.currency or snipe.currency}\n\n"
            f"Оплата аукціону на eBay — через <b>Pay Now</b> на сторінці лоту "
            f"(окремого «кошика» як у магазині немає).\n"
            f"Повна автооплата з бота без eBay buy.order API недоступна — "
            f"натисни кнопку нижче й підтверди оплату в eBay.",
            reply_markup=kb,
        )
        return

    if last.listing_status in {"Completed", "Ended"}:
        snipes_db.set_status(
            snipe.id,
            snipes_db.STATUS_LOST,
            f"high={last.high_bidder_user_id}",
            config.snipes_db_path,
        )
        await _notify_owner_and_admin(
            config,
            snipe.owner_chat_id,
            f"❌ Лот {snipe.item_id} завершено без твоєї перемоги "
            f"(ціна {last.current_price} {last.currency or snipe.currency}). "
            f"Снайп #{snipe.id}.",
        )


async def _schedule(snipe: snipes_db.Snipe, config: Config) -> None:
    ready = await _monitor_until_fire_window(snipe, config)
    if ready is None:
        return
    if _still_pending(ready.id, config) is None:
        return
    await _fire_trend_bid(ready, config)


async def run() -> None:
    config = load_config()
    snipes_db.init_db(config.snipes_db_path)
    stats.init_stats_db(config.stats_db_path)
    scheduled: set[int] = set()

    logger.info(
        "eBay sniper started (monitor=%ss)",
        MONITOR_POLL_SECONDS,
    )
    while True:
        pending = await snipes_db.get_all_pending_async(config.snipes_db_path)
        for snipe in pending:
            if snipe.id in scheduled:
                continue
            scheduled.add(snipe.id)
            asyncio.create_task(_schedule(snipe, config))
            logger.info(
                "Watching snipe #%s item=%s end=%s max=%s",
                snipe.id,
                snipe.item_id,
                snipe.item_end_time,
                snipe.max_bid,
            )
        finished = {
            sid
            for sid in list(scheduled)
            if (s := snipes_db.get_snipe(sid, config.snipes_db_path)) is None
            or s.status != snipes_db.STATUS_PENDING
        }
        scheduled -= finished
        await asyncio.sleep(RECHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Stopped by user (Ctrl+C)")
