"""
Окремий сервіс снайпінгу eBay-аукціонів. Свідомо НЕ вбудований в run.py —
запускається окремим процесом/контейнером:

    python ebay_sniper.py

Використовує ті самі accounts.db (per-user OAuth токени) і snipes.db (нова
таблиця, snipes_db.py). Команда /snipe в snipe_handlers.py лише пише
завдання в snipes.db — увесь час-критичний код живе тут.

Потребує нових полів у config.py:
    snipes_db_path, snipe_default_fire_offset_ms
"""
import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

from telegram import Bot
from telegram.error import TelegramError

import snipes_db
import stats
from config import Config, load_config
from ebay_token import ensure_fresh_token
from ebay_trading import EbayTradingError, get_item_status, place_bid

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler("ebay_sniper.log", encoding="utf-8")],
)
from debug_dump import install_debug_logging

install_debug_logging()
logger = logging.getLogger("ebay_sniper")

PRECHECK_BEFORE_FIRE_SECONDS = 60   # звірити item_end_time незадовго до пострілу
RECHECK_INTERVAL_SECONDS = 300      # як часто підхоплювати нові due snipes


async def _notify(bot_token: str, chat_id: int, text: str) -> None:
    bot = Bot(token=bot_token)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except TelegramError:
        logger.exception("Could not notify chat_id=%s", chat_id)


async def _notify_owner_and_admin(config: Config, owner_chat_id: int, text: str) -> None:
    """Шле повідомлення власнику снайпу, і ОКРЕМО — в особистий чат адміна
    (config.owner_chat_id), якщо він заданий і не збігається з власником
    (щоб не дублювати те саме повідомлення двічі в один чат)."""
    await _notify(config.telegram_bot_token, owner_chat_id, text)
    if config.owner_chat_id and config.owner_chat_id != owner_chat_id:
        await _notify(config.telegram_bot_token, config.owner_chat_id, f"[admin] {text}")


async def _fire(snipe: snipes_db.Snipe, config: Config) -> None:
    logger.info("Firing snipe #%s: item=%s max_bid=%s", snipe.id, snipe.item_id, snipe.max_bid)

    token = await ensure_fresh_token(snipe.owner_chat_id, config)
    if token is None:
        snipes_db.set_status(
            snipe.id, snipes_db.STATUS_FAILED, "eBay-акаунт не підключений або токен недійсний",
            config.snipes_db_path,
        )
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config, snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id} ({snipe.item_id}) не вдався: підключи eBay-акаунт заново в «🔐 Мої акаунти».",
        )
        return

    try:
        result = await place_bid(
            item_id=snipe.item_id,
            max_bid=snipe.max_bid,
            currency=snipe.currency,
            iaf_token=token,
            environment=config.ebay_environment,
            marketplace=snipe.marketplace,
        )
        snipes_db.set_status(snipe.id, snipes_db.STATUS_FIRED, result.ack, config.snipes_db_path)
        await stats.record_snipe_outcome_async("fired", config.stats_db_path)
        await _notify_owner_and_admin(
            config, snipe.owner_chat_id,
            f"🎯 Ставку на {snipe.item_id} (до {snipe.max_bid} {snipe.currency}) відправлено "
            f"({result.ack}). Перевір результат на eBay після завершення лоту.",
        )
    except EbayTradingError as exc:
        logger.warning("Snipe #%s failed: %s", snipe.id, exc)
        snipes_db.set_status(snipe.id, snipes_db.STATUS_FAILED, str(exc), config.snipes_db_path)
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        await _notify_owner_and_admin(
            config, snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id} ({snipe.item_id}) не вдався: {exc}",
        )
    except Exception:
        logger.exception("Snipe #%s crashed unexpectedly", snipe.id)
        snipes_db.set_status(snipe.id, snipes_db.STATUS_FAILED, "internal error", config.snipes_db_path)
        await stats.record_snipe_outcome_async("failed", config.stats_db_path)
        # Раніше цей блок нічого не повідомляв юзеру — людина думала, що
        # ставка пішла, а насправді снайп мовчки провалився. Для дії, що
        # торкається реальних грошей, мовчазний збій неприпустимий.
        await _notify_owner_and_admin(
            config, snipe.owner_chat_id,
            f"❌ Снайп #{snipe.id} ({snipe.item_id}) не вдався через внутрішню помилку. "
            f"Перевір лот вручну на eBay — ставка могла не пройти.",
        )


async def _schedule(snipe: snipes_db.Snipe, config: Config) -> None:
    fire_at = snipe.end_time_dt() - timedelta(milliseconds=snipe.fire_offset_ms)
    now = datetime.now(timezone.utc)
    sleep_s = (fire_at - now).total_seconds()

    # звіряємось з eBay незадовго до пострілу — продавець міг продовжити лістинг
    precheck_sleep = sleep_s - PRECHECK_BEFORE_FIRE_SECONDS
    if precheck_sleep > 0:
        await asyncio.sleep(precheck_sleep)
        token = await ensure_fresh_token(snipe.owner_chat_id, config)
        if token is not None:
            try:
                status = await get_item_status(
                    snipe.item_id, token, config.ebay_environment, marketplace=snipe.marketplace
                )
                if status.listing_status != "Active":
                    snipes_db.set_status(
                        snipe.id, snipes_db.STATUS_FAILED, f"listing status: {status.listing_status}",
                        config.snipes_db_path,
                    )
                    await stats.record_snipe_outcome_async("failed", config.stats_db_path)
                    # Раніше цей випадок (лот зняли/завершили достроково)
                    # ніяк не повідомлявся — юзер думав, що снайп ще чекає
                    # пострілу, аж поки сам не перевірить /snipes.
                    await _notify_owner_and_admin(
                        config, snipe.owner_chat_id,
                        f"❌ Снайп #{snipe.id} ({snipe.item_id}) скасовано: лот більше не активний "
                        f"(статус: {status.listing_status}).",
                    )
                    return
                if status.end_time != snipe.end_time_dt():
                    logger.info("Snipe #%s: end_time changed %s -> %s, rescheduling",
                                snipe.id, snipe.item_end_time, status.end_time.isoformat())
                    snipes_db.update_end_time(snipe.id, status.end_time.isoformat(), config.snipes_db_path)
                    snipe = snipes_db.get_snipe(snipe.id, config.snipes_db_path)
                    await _schedule(snipe, config)  # перепланувати з новим часом
                    return
            except EbayTradingError:
                # Precheck — це лише "звірка про всяк випадок", а не критичний
                # крок: якщо він не пройшов, все одно стріляємо за розкладом.
                # Але раніше про сам факт провалу precheck ніхто не дізнавався,
                # окрім логів — додаю сповіщення, щоб адмін знав, що звірка
                # не пройшла (можливо, тимчасовий збій eBay API).
                logger.exception("Snipe #%s: precheck GetItemStatus failed, firing anyway", snipe.id)
                await _notify_owner_and_admin(
                    config, snipe.owner_chat_id,
                    f"⚠️ Снайп #{snipe.id} ({snipe.item_id}): попередня звірка з eBay не пройшла, "
                    f"постріл все одно відбудеться за розкладом.",
                )

        fire_at = snipe.end_time_dt() - timedelta(milliseconds=snipe.fire_offset_ms)
        remaining = (fire_at - datetime.now(timezone.utc)).total_seconds()
        if remaining > 0:
            await asyncio.sleep(remaining)
    elif sleep_s > 0:
        await asyncio.sleep(sleep_s)

    # перечитати статус — могли скасувати командою поки чекали
    current = snipes_db.get_snipe(snipe.id, config.snipes_db_path)
    if current is None or current.status != snipes_db.STATUS_PENDING:
        logger.info("Snipe #%s no longer pending (status=%s), skipping fire",
                     snipe.id, current.status if current else "deleted")
        return

    await _fire(current, config)


async def run() -> None:
    config = load_config()
    snipes_db.init_db(config.snipes_db_path)
    stats.init_stats_db(config.stats_db_path)
    scheduled: set[int] = set()

    logger.info("eBay sniper service started")
    while True:
        due = await snipes_db.get_due_snipes(
            within_seconds=RECHECK_INTERVAL_SECONDS * 2, db_path=config.snipes_db_path
        )
        for snipe in due:
            if snipe.id in scheduled:
                continue
            scheduled.add(snipe.id)
            asyncio.create_task(_schedule(snipe, config))
            logger.info("Scheduled snipe #%s for item %s at %s", snipe.id, snipe.item_id, snipe.item_end_time)

        await asyncio.sleep(RECHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Stopped by user (Ctrl+C)")
