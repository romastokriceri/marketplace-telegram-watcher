import json
import logging

from bs4 import BeautifulSoup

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
from vinted_parser import VintedParser, is_api_shaped_raw
import vinted_dom_selectors

import kleinanzeigen_extractors as ka_extractors
from kleinanzeigen_parser import KleinanzeigenParser, _resolve_item_url


logger = logging.getLogger(__name__)

# скільки карток зі сторінки пошуку брати на діагностику опису за ніч
# (кожна вимагає окремого запиту на сторінку деталей — тримаємо невеликим,
# щоб не збільшувати навантаження/ризик rate-limit на додачу до звичайних watches)
KA_DESCRIPTION_SAMPLE_SIZE = 10
VINTED_SELLER_DIAG_SAMPLE_SIZE = 3

# Нічний transport-probe: не спамити адміна щоночі про штатний html_fallback.
# HTML fallback є штатним робочим режимом, тому в Telegram його не шлемо.
# Для blocked/markup_drift/broken потрібні два послідовні probe-fail, бо
# один bootstrap часто падає на окремому проксі, поки робочий polling живий.
_last_vinted_transport_mode: dict[str, str] = {}
_vinted_transport_fail_streak: dict[str, int] = {}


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


async def run_vinted_transport_diagnostics(config: Config, parser: VintedParser) -> None:
    """Перевірка JSON API vs SSR HTML — окремо від FIELD_STRATEGIES.

    Автоперепис ендпоінта/HTML-парсера нічний job НЕ робить: це інший клас
    змін, ніж JSON-path drift (там є /approve_extractor). Тут лише алерт
    адміну: «працює через fallback» / «потрібен агент».
    """
    global _last_vinted_transport_mode, _vinted_transport_fail_streak

    admin_chat_ids = _admin_chat_ids(config)
    domains = sorted(
        {
            str((_watch_params(w).get("domain") or "de")).lower()
            for w in await get_active_watches(config.db_path)
            if w.platform == "vinted"
        }
        or {"de"}
    )

    for domain in domains:
        probe = await parser.probe_transport(domain=domain)
        logger.info(
            "Vinted transport probe domain=%s mode=%s api_status=%s "
            "api_json=%s api_items=%s html_status=%s html_items=%s needs_human=%s",
            probe.domain,
            probe.mode,
            probe.api_status,
            probe.api_json_ok,
            probe.api_item_count,
            probe.html_status,
            probe.html_item_count,
            probe.needs_human,
        )
        prev = _last_vinted_transport_mode.get(domain)
        _last_vinted_transport_mode[domain] = probe.mode
        failure_mode = probe.mode in {"blocked", "markup_drift", "broken"}
        if failure_mode:
            _vinted_transport_fail_streak[domain] = (
                _vinted_transport_fail_streak.get(domain, 0) + 1
            )
        else:
            _vinted_transport_fail_streak.pop(domain, None)

        fail_streak = _vinted_transport_fail_streak.get(domain, 0)
        # A probe is deliberately advisory. The actual scheduler/parser is
        # the source of truth for delivery; one isolated probe must not tell
        # the operator that a domain is blocked when posts still arrive.
        if not (probe.needs_human and failure_mode and fail_streak >= 2):
            continue

        text = (
            "Vinted transport diagnostics\n"
            f"Domain: {probe.domain}\n"
            f"Mode: {probe.mode}"
            + (f" (was {prev})" if prev is not None and prev != probe.mode else "")
            + "\n"
            f"API: HTTP {probe.api_status}, json_ok={probe.api_json_ok}, "
            f"items={probe.api_item_count}\n"
            f"HTML: HTTP {probe.html_status}, itembox_marker="
            f"{probe.html_has_itembox_marker}, items={probe.html_item_count}\n"
            f"Needs human/agent rewrite: YES (confirmed probes: {fail_streak})\n"
            f"{probe.summary}\n\n"
            "Це підтверджений збій нічної probe; html_fallback/API-404 самі по "
            "собі не є помилкою. Перевірте фактичний polling і останні пости.\n"
            "Note: FIELD_STRATEGIES AI (/approve_extractor) чинить JSON-шляхи полів; "
            "checkout Buy/Pay селектори — теж через /approve_extractor після fail prep. "
            "Злам ендпоінта чи Datadome/bootstrap — proxy/агент, не auto-rewrite."
        )
        if not admin_chat_ids:
            logger.warning(
                "Vinted transport alert (no admin chat): %s",
                text.replace("\n", " | "),
            )
            continue
        for chat_id in admin_chat_ids:
            await send_alert(config.telegram_bot_token, chat_id, text)


async def run_vinted_extractor_diagnostics(config: Config) -> None:
    purge_expired_pending()

    watches = [
        watch
        for watch in await get_active_watches(config.db_path)
        if watch.platform == "vinted" and watch.owner_chat_id
    ]
    if not watches:
        logger.info("Vinted extractor diagnostics: no active Vinted watches")
        # усе одно пробуємо transport на de — щоб зловити даун без watches
        parser = VintedParser()
        try:
            await run_vinted_transport_diagnostics(config, parser)
        finally:
            await parser.aclose()
        return

    admin_chat_ids = _admin_chat_ids(config)
    if not admin_chat_ids:
        logger.warning(
            "Vinted extractor diagnostics: no admin chat id configured "
            "(OWNER_CHAT_ID/OWNER_CLIENT_CHAT_ID) — proposals will only be logged"
        )

    ai_client = AiFilter(
        api_key=config.omnirouter_api_key,
        models=config.omnirouter_models,
        enabled=True,
        base_url=config.omnirouter_base_url,
    )
    parser = VintedParser()
    try:
        await run_vinted_transport_diagnostics(config, parser)

        # Збираємо raw_items з усіх watches ПЕРЕД діагностикою полів, щоб
        # рахувати ok/fail на об'єднаній вибірці і робити щонайбільше ОДНУ
        # AI-діагностику (і одну pending-пропозицію) на поле за ніч, замість
        # окремої пропозиції на кожен watch, де fail_sample спрацював.
        all_raw_items: list[dict] = []
        for watch in watches[:5]:
            params = _watch_params(watch)
            raw_items = await parser.fetch_raw(**params)
            all_raw_items.extend(raw_items)

        # Спочатку перевіряємо живі DOM-селектори сторінки поста (продавець/рейтинг/відгуки),
        # навіть якщо каталог іде через HTML fallback.
        await run_vinted_dom_seller_diagnostics(
            config,
            parser,
            raw_items=all_raw_items,
            admin_chat_ids=admin_chat_ids,
        )

        # FIELD_STRATEGIES лише на API/embedded-shaped raw — html_itembox
        # stubs завжди «ламають» description/location і плодять шумні AI proposals.
        api_raw_items = [r for r in all_raw_items if is_api_shaped_raw(r)]
        skipped_html = len(all_raw_items) - len(api_raw_items)
        if skipped_html:
            logger.info(
                "Vinted extractor diagnostics: skip %d html_itembox stub(s); "
                "%d api-shaped sample(s)",
                skipped_html,
                len(api_raw_items),
            )

        if not api_raw_items:
            logger.info(
                "Vinted extractor diagnostics: no API-shaped items "
                "(only HTML stubs / empty) — skip FIELD_STRATEGIES"
            )
            return

        for field in FIELD_STRATEGIES:
            ok_samples: list[dict] = []
            fail_samples: list[dict] = []
            for raw in api_raw_items:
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


async def run_vinted_dom_seller_diagnostics(
    config: Config,
    parser: VintedParser,
    *,
    raw_items: list[dict] | None = None,
    item_htmls: list[str] | None = None,
    admin_chat_ids: list[str] | None = None,
) -> dict[str, bool]:
    """Нічна перевірка DOM-селекторів сторінки поста Vinted (продавець/рейтинг/відгуки).

    Аналог run_kleinanzeigen_extractor_diagnostics: відкриває до
    VINTED_SELLER_DIAG_SAMPLE_SIZE реальних постів, перевіряє активні селектори
    з vinted_dom_selectors.py і при поломці формує /approve_extractor <id>.
    """
    import asyncio

    vinted_dom_selectors.purge_expired_dom_pending()
    admins = admin_chat_ids if admin_chat_ids is not None else _admin_chat_ids(config)

    htmls: list[str] = list(item_htmls or [])
    if not htmls:
        candidates = [
            r for r in (raw_items or []) if isinstance(r, dict) and r.get("url")
        ]
        for raw in candidates[:VINTED_SELLER_DIAG_SAMPLE_SIZE]:
            url = str(raw["url"])
            dom = "de"
            for code, host in parser.DOMAIN_HOSTS.items():
                if host in url:
                    dom = code
                    break
            html = await asyncio.to_thread(
                parser.fetch_item_html_for_diagnostics_sync, url, domain=dom
            )
            if html:
                htmls.append(html)

    if not htmls:
        logger.info("Vinted seller DOM diagnostics: no item HTML samples fetched, skipping")
        return {}

    fields = (
        "item_seller_link",
        "item_seller_username",
        "item_seller_rating",
        "item_seller_feedback_count",
        "item_upload_date",
    )
    status_by_field: dict[str, bool] = {}

    for field_name in fields:
        fail_htmls = [
            html
            for html in htmls
            if vinted_dom_selectors.extract_seller_field(html, field_name) is None
        ]
        if not fail_htmls:
            status_by_field[field_name] = True
            continue
        # Якщо хоча б на частині постів селектор працює (напр., у нового продавця
        # ще немає відгуків/рейтингу), не піднімаємо хибну тривогу.
        if len(fail_htmls) < len(htmls):
            status_by_field[field_name] = True
            continue

        status_by_field[field_name] = False
        if vinted_dom_selectors.has_recent_dom_pending(field_name) is not None:
            logger.info(
                "Vinted seller DOM diagnostics: skipping %s, pending proposal already open",
                field_name,
            )
            continue

        diag = vinted_dom_selectors.diagnose_item_seller_selector(field_name, fail_htmls)
        if not diag.new_selector:
            logger.warning(
                "Vinted seller DOM diagnostics: %s failed on %s/%s item pages, "
                "no heuristic candidate found",
                field_name,
                len(fail_htmls),
                len(htmls),
            )
            continue

        verify = vinted_dom_selectors.verify_item_seller_selector(
            field_name, diag.new_selector, htmls
        )
        if not verify.ok:
            logger.info(
                "Rejected Vinted seller DOM proposal field=%s selector=%s errors=%s",
                field_name,
                diag.new_selector,
                verify.errors,
            )
            continue

        pending = vinted_dom_selectors.create_pending_dom_selector(
            field_name=field_name,
            old_selector=diag.old_selector,
            new_selector=diag.new_selector,
            verify=verify,
            sample_values=diag.sample_values,
        )
        text = (
            "Vinted seller DOM selector proposal\n"
            f"Field: {pending.field}\n"
            f"Old: {pending.old_selector}\n"
            f"New: {pending.new_selector}\n"
            f"Verify: ratio={pending.verify.ratio:.0%} {_verify_summary(pending.verify.errors)}\n"
            f"Samples: {pending.sample_values}\n"
            f"Approve: /approve_extractor {pending.id}"
        )
        if not admins:
            logger.warning(
                "Vinted seller DOM proposal created (no admin chat): %s",
                text.replace("\n", " | "),
            )
            continue
        for chat_id in admins:
            await send_alert(config.telegram_bot_token, chat_id, text)

    logger.info(
        "Vinted seller DOM diagnostics (%d item pages): %s",
        len(htmls),
        status_by_field,
    )
    return status_by_field


async def _send_ka_proposal_alert(config: Config, admin_chat_ids: list[str], pending) -> None:
    text = (
        "Kleinanzeigen extractor proposal\n"
        f"Field: {pending.field}\n"
        f"Old selector: {pending.old_selector}\n"
        f"New selector: {pending.new_selector}\n"
        f"Verify: ratio={pending.verify.ratio:.0%} "
        f"{_verify_summary(pending.verify.errors)}\n"
        f"Samples: {pending.sample_values}\n"
        f"Approve: /approve_ka_extractor {pending.id}"
    )
    if not admin_chat_ids:
        logger.warning(
            "Kleinanzeigen extractor proposal created but no admin chat id "
            "to notify: %s", text.replace("\n", " | ")
        )
        return
    for chat_id in admin_chat_ids:
        await send_alert(config.telegram_bot_token, chat_id, text)


async def run_kleinanzeigen_extractor_diagnostics(config: Config) -> None:
    """Аналог run_vinted_extractor_diagnostics, але:
    - кандидат-селектор шукається евристикою (kleinanzeigen_extractors),
      без AI-виклику;
    - price діагностується на картках зі сторінки пошуку, description —
      на невеликій вибірці сторінок деталей (KA_DESCRIPTION_SAMPLE_SIZE),
      бо на відміну від Vinted тут для опису потрібен окремий HTTP-запит
      на кожне оголошення, а не одне поле в тому самому raw item.
    """
    ka_extractors.purge_expired_ka_pending()

    watches = [
        watch
        for watch in await get_active_watches(config.db_path)
        if watch.platform == "kleinanzeigen" and watch.owner_chat_id
    ]
    if not watches:
        logger.info("Kleinanzeigen extractor diagnostics: no active Kleinanzeigen watches")
        return

    admin_chat_ids = _admin_chat_ids(config)
    parser = KleinanzeigenParser()

    all_cards: list[str] = []
    for watch in watches[:5]:
        params = _watch_params(watch)
        cards = await parser.fetch_raw_cards(url=watch.url or None, **({} if watch.url else params))
        all_cards.extend(cards)

    if not all_cards:
        logger.info("Kleinanzeigen extractor diagnostics: no cards fetched, skipping")
        return

    # --- price: fail-семпли з карток пошуку ---
    fail_cards = [card for card in all_cards if ka_extractors.extract_price(card) <= 0.0]
    if not fail_cards:
        logger.info("Kleinanzeigen extractor diagnostics: price ok on all %s cards", len(all_cards))
    elif ka_extractors.has_recent_ka_pending("price") is not None:
        logger.info("Kleinanzeigen extractor diagnostics: skipping price, pending proposal already open")
    else:
        diag = ka_extractors.diagnose_price_selector(fail_cards)
        if not diag.new_selector:
            logger.info(
                "Kleinanzeigen extractor diagnostics: price broken on %s/%s cards, "
                "but heuristic found no candidate selector - needs manual look",
                len(fail_cards), len(all_cards),
            )
        else:
            ok, ratio, errors = ka_extractors.verify_price_selector(diag.new_selector, all_cards)
            if not ok:
                logger.info(
                    "Rejected Kleinanzeigen price proposal selector=%s errors=%s",
                    diag.new_selector, errors,
                )
            else:
                pending = ka_extractors.create_pending_ka_extractor(
                    "price",
                    diag.old_selector,
                    diag.new_selector,
                    ka_extractors.KaVerifyResult(ok=True, ratio=ratio, errors=[]),
                    diag.sample_values,
                )
                await _send_ka_proposal_alert(config, admin_chat_ids, pending)

    # --- description: fail-семпли з невеликої вибірки сторінок деталей ---
    detail_htmls: list[str] = []
    for card_html in all_cards[:KA_DESCRIPTION_SAMPLE_SIZE]:
        soup = BeautifulSoup(card_html, "html.parser")
        link_el = soup.select_one("a[href*='/s-anzeige/']")
        if not link_el:
            continue
        item_url = _resolve_item_url(link_el.get("href", ""))
        if not item_url:
            continue
        html = await parser.fetch_detail_html(item_url)
        if html:
            detail_htmls.append(html)

    if not detail_htmls:
        logger.info("Kleinanzeigen extractor diagnostics: no detail pages fetched, skipping description check")
        return

    fail_details = [html for html in detail_htmls if not ka_extractors.extract_description(html)]
    if not fail_details:
        logger.info(
            "Kleinanzeigen extractor diagnostics: description ok on all %s sampled detail pages",
            len(detail_htmls),
        )
        return
    if ka_extractors.has_recent_ka_pending("description") is not None:
        logger.info("Kleinanzeigen extractor diagnostics: skipping description, pending proposal already open")
        return

    diag = ka_extractors.diagnose_description_selector(fail_details)
    if not diag.new_selector:
        logger.info(
            "Kleinanzeigen extractor diagnostics: description broken on %s/%s sampled pages, "
            "but heuristic found no candidate container - needs manual look",
            len(fail_details), len(detail_htmls),
        )
        return

    pending = ka_extractors.create_pending_ka_extractor(
        "description",
        diag.old_selector,
        diag.new_selector,
        ka_extractors.KaVerifyResult(ok=True, ratio=diag.matched_fail / diag.total_fail, errors=[]),
        diag.sample_values,
    )
    await _send_ka_proposal_alert(config, admin_chat_ids, pending)


def start_nightly_extractor_scheduler(config: Config):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = AsyncIOScheduler(timezone=config.timezone)
    scheduler.add_job(
        run_vinted_extractor_diagnostics,
        trigger=CronTrigger(hour=23, minute=5, timezone=config.timezone),
        args=[config],
        id="vinted_extractor_diagnostics",
        replace_existing=True,
    )
    # 23:35, а не 23:05 — навмисно рознесено з Vinted job, щоб обидві
    # нічні перевірки (кожна з власними HTTP-запитами до сайтів) не
    # стартували одночасно.
    scheduler.add_job(
        run_kleinanzeigen_extractor_diagnostics,
        trigger=CronTrigger(hour=23, minute=35, timezone=config.timezone),
        args=[config],
        id="kleinanzeigen_extractor_diagnostics",
        replace_existing=True,
    )

    # Екстрений алерт: >N хв без постів удень + проби ендпоінтів.
    from silence_watchdog import (
        check_posting_silence,
        silence_alert_enabled,
        silence_check_minutes,
        silence_threshold_minutes,
    )

    if silence_alert_enabled():
        check_every = silence_check_minutes()

        async def _silence_watch() -> None:
            try:
                await check_posting_silence(config)
            except Exception:
                logger.exception("Silence watchdog failed")

        scheduler.add_job(
            _silence_watch,
            trigger=IntervalTrigger(minutes=check_every),
            id="posting_silence_watchdog",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(
            "Silence watchdog every %.0f min (alert after %.0f min no posts)",
            check_every,
            silence_threshold_minutes(),
        )

    scheduler.start()
    return scheduler
