import json
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from ai_filter import AiFilter
from config import Config
from db import Watch, get_active_watches
from telegram_poster import send_alert
from vinted_extractors import (
    FIELD_STRATEGIES,
    create_pending_extractor,
    diagnose_field,
    extract_field,
    has_recent_pending,
    purge_expired_pending,
    verify_proposed_path,
)
from vinted_parser import VintedParser


logger = logging.getLogger(__name__)


def _is_valid_sample_value(field: str, value) -> bool:
    if value in (None, "", [], {}):
        return False
    if field == "price":
        try:
            float(value)
        except (TypeError, ValueError):
            return False
        return True
    if field == "photo":
        return isinstance(value, str) and value.startswith(("http://", "https://"))
    if field in {"description", "location"}:
        return isinstance(value, str) and bool(value.strip())
    return True


def _watch_params(watch: Watch) -> dict:
    try:
        return json.loads(watch.params_json or "{}")
    except json.JSONDecodeError:
        return {}


def _verify_summary(errors: list[str]) -> str:
    return "OK" if not errors else "FAILED: " + "; ".join(errors)


def _admin_chat_ids(config: Config) -> list[str]:
    """Хто отримує алерти про пропозиції зміни FIELD_STRATEGIES.

    Це зміна коду (module-level dict, спільний для всіх юзерів), а не
    персональне налаштування — тож іде адмінам з .env, а не власнику watch,
    на чиїх даних випадково спрацював fail_sample.

    ПРИПУЩЕННЯ: атрибути config називаються owner_chat_id /
    owner_client_chat_id (за аналогією з іншими полями Config та назвами
    змінних у .env.example — OWNER_CHAT_ID / OWNER_CLIENT_CHAT_ID). Якщо
    Config.py називає їх інакше, ці два рядки треба поправити під реальні
    назви атрибутів.
    """
    ids = {
        str(chat_id)
        for chat_id in (
            getattr(config, "owner_chat_id", None),
            getattr(config, "owner_client_chat_id", None),
        )
        if chat_id
    }
    return sorted(ids)


async def run_vinted_extractor_diagnostics(config: Config) -> None:
    purge_expired_pending()

    watches = [
        watch
        for watch in await get_active_watches(config.db_path)
        if watch.platform == "vinted" and watch.owner_chat_id
    ]
    if not watches:
        logger.info("Vinted extractor diagnostics: no active Vinted watches")
        return

    admin_chat_ids = _admin_chat_ids(config)
    if not admin_chat_ids:
        logger.warning(
            "Vinted extractor diagnostics: no admin chat id configured "
            "(OWNER_CHAT_ID/OWNER_CLIENT_CHAT_ID) — proposals will only be logged"
        )

    ai_client = AiFilter(
        api_key=config.openrouter_api_key,
        models=config.openrouter_models,
        enabled=True,
    )
    parser = VintedParser()
    try:
        # Збираємо raw_items з усіх watches ПЕРЕД діагностикою полів, щоб
        # рахувати ok/fail на об'єднаній вибірці і робити щонайбільше ОДНУ
        # AI-діагностику (і одну pending-пропозицію) на поле за ніч, замість
        # окремої пропозиції на кожен watch, де fail_sample спрацював.
        all_raw_items: list[dict] = []
        for watch in watches[:5]:
            params = _watch_params(watch)
            raw_items = await parser.fetch_raw(**params)
            all_raw_items.extend(raw_items)

        if not all_raw_items:
            logger.info("Vinted extractor diagnostics: no items fetched, skipping")
            return

        for field in FIELD_STRATEGIES:
            ok_samples: list[dict] = []
            fail_samples: list[dict] = []
            for raw in all_raw_items:
                value = extract_field(raw, field)
                if _is_valid_sample_value(field, value):
                    ok_samples.append(raw)
                else:
                    fail_samples.append(raw)

            if not fail_samples:
                continue

            existing = has_recent_pending(field)
            if existing is not None:
                logger.info(
                    "Vinted extractor diagnostics: skipping field=%s, "
                    "pending proposal %s already open (created_at=%s)",
                    field,
                    existing.id,
                    existing.created_at,
                )
                continue

            proposed_path = await diagnose_field(
                field=field,
                fail_samples=fail_samples,
                ok_samples=ok_samples,
                ai_client=ai_client,
            )
            if not proposed_path:
                continue

            verify = verify_proposed_path(
                field=field,
                path=proposed_path,
                fail_samples=fail_samples,
                ok_samples=ok_samples,
            )
            if not verify.ok:
                logger.info(
                    "Rejected extractor proposal field=%s path=%s errors=%s",
                    field,
                    proposed_path,
                    verify.errors,
                )
                continue

            pending = create_pending_extractor(field, proposed_path, verify)
            text = (
                "Vinted extractor proposal\n"
                f"Field: {pending.field}\n"
                f"Old path: {pending.old_path or '-'}\n"
                f"New path: {pending.new_path}\n"
                f"Verify: {_verify_summary(pending.verify.errors)}\n"
                f"Approve: /approve_extractor {pending.id}"
            )
            if not admin_chat_ids:
                logger.warning(
                    "Vinted extractor proposal created but no admin chat id "
                    "to notify: %s", text.replace("\n", " | ")
                )
                continue
            for chat_id in admin_chat_ids:
                await send_alert(config.telegram_bot_token, chat_id, text)
    finally:
        await parser.aclose()


def start_nightly_extractor_scheduler(config: Config) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=config.timezone)
    trigger = CronTrigger(hour=23, minute=5, timezone=config.timezone)
    scheduler.add_job(
        run_vinted_extractor_diagnostics,
        trigger=trigger,
        args=[config],
        id="vinted_extractor_diagnostics",
        replace_existing=True,
    )
    scheduler.start()
    return scheduler