import html
import logging
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, Query
from fastapi.responses import HTMLResponse, JSONResponse
from telegram import Bot
from telegram.error import TelegramError

import accounts_db
import sessions_db
from config import load_config
from ebay_oauth import EbayOAuthError, exchange_code_for_token, verify_state
from vinted_connect import DOMAIN_HOSTS, verify_token
from vinted_session_capture import capture_with_credentials

logger = logging.getLogger(__name__)

config = load_config()
accounts_db.init_db(config.accounts_db_path)
sessions_db.init_db(config.accounts_db_path)

app = FastAPI(title="Marketplace Watcher OAuth + Vinted Connect")

# token -> job status (in-memory; достатньо для single-process uvicorn)
_connect_jobs: dict[str, dict[str, Any]] = {}


async def _notify(chat_id: int, text: str) -> None:
    bot = Bot(token=config.telegram_bot_token)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except TelegramError:
        logger.exception("Could not notify chat_id=%s", chat_id)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!DOCTYPE html>
<html lang="uk"><head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:420px;margin:2rem auto;padding:0 1rem;line-height:1.45}}
label{{display:block;margin:.75rem 0 .25rem;font-weight:600}}
input,select,button{{width:100%;padding:.65rem;font-size:1rem;box-sizing:border-box}}
button{{margin-top:1rem;background:#09b1ba;color:#fff;border:0;border-radius:8px;cursor:pointer}}
.hint{{color:#555;font-size:.9rem}}
.err{{color:#b00020}}
.ok{{color:#0a7}}
</style></head><body>{body}</body></html>"""
    return HTMLResponse(doc, status_code=status)


@app.get("/ebay/callback", response_class=HTMLResponse)
async def ebay_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        logger.warning("eBay OAuth callback returned error=%s", error)
        return HTMLResponse(
            f"<h1>eBay повернув помилку: {error}</h1><p>Поверніться в Telegram і спробуйте ще раз.</p>",
            status_code=400,
        )

    if not code or not state:
        return HTMLResponse("<h1>Некоректний запит.</h1>", status_code=400)

    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return HTMLResponse(
            "<h1>Посилання недійсне або протухло (15 хв).</h1>"
            "<p>Поверніться в Telegram і натисніть «Підключити eBay» ще раз.</p>",
            status_code=400,
        )

    try:
        token_data = await exchange_code_for_token(code, config)
    except EbayOAuthError as exc:
        logger.error(
            "eBay token exchange failed for chat_id=%s: %s", chat_id, exc.body or exc
        )
        try:
            from debug_dump import dump_event

            dump_event(
                "ebay_oauth_exchange_fail",
                {
                    "chat_id": chat_id,
                    "status_code": exc.status_code,
                    "body": (exc.body or str(exc))[:2000],
                },
            )
        except Exception:
            pass
        await _notify(
            chat_id,
            "❌ Не вдалось підключити eBay-акаунт.\n"
            f"{exc}\n"
            "Перевірте, що EBAY_RU_NAME — це RuName з кабінету, не URL, "
            "і що в scope немає buy.order без дозволу eBay.",
        )
        detail = html.escape(str(exc))
        return HTMLResponse(
            f"<h1>Помилка підключення eBay</h1><p>{detail}</p>"
            "<p>Поверніться в Telegram.</p>",
            status_code=502,
        )
    except Exception:
        logger.exception("eBay token exchange failed for chat_id=%s", chat_id)
        await _notify(chat_id, "❌ Не вдалось підключити eBay-акаунт. Спробуйте ще раз у боті.")
        return HTMLResponse("<h1>Помилка підключення.</h1><p>Поверніться в Telegram.</p>", status_code=502)

    accounts_db.save_account(
        chat_id=chat_id,
        platform="ebay",
        access_token=token_data["access_token"],
        refresh_token=token_data.get("refresh_token"),
        expires_at=time.time() + token_data.get("expires_in", 0),
        encryption_key=config.accounts_encryption_key,
        db_path=config.accounts_db_path,
    )

    await _notify(chat_id, "✅ eBay-акаунт підключено! Тепер повертайтесь у бота.")
    return HTMLResponse("<h1>✅ Готово</h1><p>Можете закрити цю вкладку і повернутись у Telegram.</p>")


@app.get("/vinted/connect", response_class=HTMLResponse)
async def vinted_connect_page(
    token: str | None = Query(default=None),
    mode: str = Query(default="login"),
) -> HTMLResponse:
    if not token:
        return _page("Помилка", "<h1>Немає токена</h1><p>Відкрийте посилання з Telegram.</p>", 400)
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв)</h1>"
            "<p>У Telegram: Мої акаунти → Підключити Vinted → нове посилання.</p>",
            400,
        )

    mode_norm = (mode or "login").strip().lower()
    if mode_norm not in {"login", "register"}:
        mode_norm = "login"
    is_register = mode_norm == "register"

    proxy_ok = False
    try:
        from vinted_proxy_pool import resolve_browser_proxy

        proxy_ok = bool(resolve_browser_proxy())
    except Exception:
        proxy_ok = False
    if not proxy_ok:
        return _page(
            "Немає проксі",
            "<h1 class='err'>Mac / residential проксі неживий</h1>"
            "<p>Connect і реєстрація з DC IP сервера майже завжди дають Datadome.</p>"
            "<p>Підніміть Mac-тунель, у Telegram перевірте статус у «Мої акаунти», "
            "потім нове посилання.</p>",
            503,
        )

    options = "\n".join(
        f'<option value="{html.escape(code)}">{html.escape(host)}</option>'
        for code, host in DOMAIN_HOSTS.items()
    )
    title = "Створити акаунт Vinted" if is_register else "Підключити Vinted"
    hint = (
        "Створіть <b>новий</b> акаунт покупця для обраного регіону. "
        "Якщо Vinted попросить підтвердити email — зробіть це в пошті, "
        "потім у Telegram: <b>Підключити Vinted</b> (увійти), не реєстрацію знову."
        if is_register
        else (
            "Увійдіть акаунтом, з якого будете <b>купувати</b> "
            "(buyer-ак власниці / клієнта). Пароль на диск не зберігається — "
            "лише зашифрована сесія браузера."
        )
    )
    btn = "Зареєструвати і зберегти сесію" if is_register else "Увійти і зберегти сесію"
    pwd_ac = "new-password" if is_register else "current-password"
    body = f"""
<h1>{html.escape(title)}</h1>
<p class="hint">{hint}</p>
<form method="post" action="/vinted/connect/login" id="f">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <input type="hidden" name="mode" value="{html.escape(mode_norm)}"/>
  <label>Регіон Vinted</label>
  <select name="domain">{options}</select>
  <label>Email</label>
  <input name="email" type="email" autocomplete="username" required/>
  <label>Пароль</label>
  <input name="password" type="password" autocomplete="{pwd_ac}" required/>
  <button type="submit" id="go">{html.escape(btn)}</button>
</form>
<p class="hint">Якщо є 2FA/капча — напишіть оператору.</p>
<script>
document.getElementById('f').addEventListener('submit', function() {{
  var b = document.getElementById('go');
  b.disabled = true; b.textContent = 'Зачекайте, відкривається браузер…';
}});
</script>
"""
    return _page(title, body)


@app.post("/vinted/connect/login", response_class=HTMLResponse)
async def vinted_connect_login(
    token: str = Form(...),
    domain: str = Form("de"),
    email: str = Form(...),
    password: str = Form(...),
    mode: str = Form("login"),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Помилка",
            "<h1>Посилання протухло</h1><p>Згенеруйте нове в Telegram.</p>",
            400,
        )

    mode_norm = (mode or "login").strip().lower()
    if mode_norm not in {"login", "register"}:
        mode_norm = "login"

    job_id = token[:24]
    _connect_jobs[job_id] = {"status": "running", "chat_id": chat_id, "message": ""}

    result = await capture_with_credentials(
        domain=domain.strip().lower(),
        email=email,
        password=password,
        mode=mode_norm,
    )
    password = ""  # noqa: F841

    if not result.ok or not result.storage_state:
        _connect_jobs[job_id] = {
            "status": "error",
            "chat_id": chat_id,
            "message": result.message,
        }
        label = "реєстрація" if mode_norm == "register" else "Connect"
        await _notify(chat_id, f"❌ Vinted {label} не вдалась: {result.message}")
        return _page(
            "Помилка",
            f"<h1 class='err'>Не вдалось</h1>"
            f"<p>{html.escape(result.message)}</p>"
            "<p>Поверніться в Telegram і спробуйте нове посилання.</p>",
            400,
        )

    try:
        saved_domain = sessions_db.import_storage_state_dict(
            chat_id,
            config.accounts_encryption_key,
            result.storage_state,
            db_path=config.accounts_db_path,
            preferred_domain=result.domain,
        )
    except (sessions_db.SessionImportError, ValueError) as exc:
        await _notify(chat_id, f"❌ Vinted: не збережено сесію: {exc}")
        return _page(
            "Помилка",
            f"<h1 class='err'>Сесію отримано, але не збережено</h1>"
            f"<p>{html.escape(str(exc))}</p>",
            400,
        )

    _connect_jobs[job_id] = {
        "status": "ok",
        "chat_id": chat_id,
        "message": saved_domain,
    }
    verb = "зареєстровано і підключено" if mode_norm == "register" else "підключено"
    await _notify(
        chat_id,
        f"✅ Vinted ({saved_domain}) {verb} через Connect. "
        "Можете перевірити сесію в «Мої акаунти».",
    )
    return _page(
        "Готово",
        f"<h1 class='ok'>✅ Готово</h1>"
        f"<p>Vinted <b>{html.escape(saved_domain)}</b> збережено зашифровано.</p>"
        "<p>Закрийте вкладку і поверніться в Telegram.</p>",
    )


@app.get("/vinted/connect/status")
async def vinted_connect_status(token: str = Query(...)) -> JSONResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return JSONResponse({"ok": False, "error": "invalid token"}, status_code=400)
    job = _connect_jobs.get(token[:24], {})
    return JSONResponse({"ok": True, "job": job})


@app.get("/")
async def root() -> HTMLResponse:
    # Не редіректити на зовнішній t.me: cloudflared/CF інколи йдуть за 302
    # і ловлять 524, якщо зовнішній хост з UA повільний.
    return _page(
        "OAuth OK",
        "<h1>OAuth server OK</h1>"
        "<p>eBay: <code>/ebay/callback</code> · Vinted: <code>/vinted/connect</code></p>",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from debug_dump import install_debug_logging

    install_debug_logging()
    logger.info(
        "OAuth+Connect on port %s (base=%s)",
        config.oauth_callback_port,
        config.oauth_callback_base_url or "(unset)",
    )
    uvicorn.run(app, host="0.0.0.0", port=config.oauth_callback_port)


if __name__ == "__main__":
    main()
