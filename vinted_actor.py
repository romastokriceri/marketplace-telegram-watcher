"""Перевірка custodial Vinted-сесії (Playwright), без чекауту/оплати.

Не змішувати з анонімним VintedParser. Імпортується з бота для разового
check; окремий довгоживучий процес знадобиться лише для checkout.
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

import sessions_db

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
}

# Той самий здогад, що в vinted_login_experiment.py — крихкий селектор.
LOGGED_IN_SELECTOR = "[data-testid='header--user-menu']"
CHECK_TIMEOUT_MS = 15_000


@dataclass(frozen=True)
class SessionCheckResult:
    ok: bool
    domain: str
    message: str


async def check_session(
    chat_id: int,
    encryption_key: str,
    db_path: str,
    *,
    domain: str | None = None,
    headless: bool = True,
) -> SessionCheckResult:
    """Завантажує blob з БД і перевіряє logged-in у браузері. Оновлює status."""
    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if s.status == sessions_db.STATUS_ACTIVE
    ]
    if not sessions:
        return SessionCheckResult(False, "", "Немає активної Vinted-сесії.")

    target = next((s for s in sessions if domain and s.domain == domain), None)
    if target is None:
        target = sessions[0]

    storage_state = sessions_db.load_blob(
        chat_id,
        sessions_db.PLATFORM_VINTED,
        target.domain,
        encryption_key,
        db_path,
    )
    if storage_state is None:
        return SessionCheckResult(False, target.domain, "Не вдалось розшифрувати сесію.")

    host = DOMAIN_HOSTS.get(target.domain, DOMAIN_HOSTS["de"])
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return SessionCheckResult(
            False,
            target.domain,
            "playwright не встановлений (pip install playwright && playwright install chromium).",
        )

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as tmp:
            import json

            json.dump(storage_state, tmp)
            tmp_path = Path(tmp.name)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(storage_state=str(tmp_path))
                page = await context.new_page()
                await page.goto(f"https://www.{host}/", wait_until="domcontentloaded")
                await page.wait_for_selector(
                    LOGGED_IN_SELECTOR, timeout=CHECK_TIMEOUT_MS
                )
            finally:
                await browser.close()
    except Exception as exc:
        logger.warning(
            "Vinted session check failed chat_id=%s domain=%s: %s",
            chat_id,
            target.domain,
            exc,
        )
        sessions_db.set_session_status(
            chat_id,
            sessions_db.PLATFORM_VINTED,
            target.domain,
            sessions_db.STATUS_INVALID,
            db_path=db_path,
        )
        return SessionCheckResult(
            False,
            target.domain,
            "Сесія невалідна або селектор застарів. Зробіть re-login і імпорт знову.",
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    sessions_db.set_session_status(
        chat_id,
        sessions_db.PLATFORM_VINTED,
        target.domain,
        sessions_db.STATUS_ACTIVE,
        touch_validated=True,
        db_path=db_path,
    )
    return SessionCheckResult(
        True,
        target.domain,
        f"Сесія {target.domain} активна (logged-in без нового логіну).",
    )
