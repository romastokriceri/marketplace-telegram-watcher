import asyncio
import html
import logging
import re
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, Query
from fastapi.responses import HTMLResponse, JSONResponse
from telegram import Bot
from telegram.error import TelegramError

import accounts_db
import sessions_db
import snipe_connect
import vinted_accounts_db
import vinted_login_flow
from config import load_config
from ebay_oauth import (
    EbayOAuthError,
    build_authorize_url,
    exchange_code_for_token,
    oauth_config_problem,
    verify_state,
)
from ebay_token import ensure_fresh_token
from ebay_trading import get_my_ebay_user_id
from snipe import bidslammer_adapter
from vinted_connect import DOMAIN_HOSTS, verify_token

logger = logging.getLogger(__name__)

config = load_config()
accounts_db.init_db(config.accounts_db_path)
sessions_db.init_db(config.accounts_db_path)
vinted_accounts_db.init_db(config.accounts_db_path)
vinted_accounts_db.purge_expired(db_path=config.accounts_db_path)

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
.stage{{font-size:1.05rem;font-weight:600;min-height:1.5em;margin:1rem 0}}
.pulse{{animation:pulse 1.2s ease-in-out infinite}}
@keyframes pulse{{0%,100%{{opacity:1}}50%{{opacity:.45}}}}
</style></head><body>{body}</body></html>"""
    return HTMLResponse(doc, status_code=status)


def _waiting_page(token: str) -> HTMLResponse:
    # token у JS лише через json.dumps — без XSS із спецсимволів
    import json

    token_js = json.dumps(token)
    _host = html.escape(str((_connect_jobs.get(token[:24]) or {}).get("host") or ""))
    host_line = f'<p class="hint">Регіон: <b>{_host}</b></p>' if _host else ""
    body = f"""
<h1>Підключення Vinted…</h1>
{host_line}
<p id="stage" class="stage pulse">Старт…</p>
<form id="codeForm" style="display:none">
  <label for="otp">Код з пошти Vinted</label>
  <input id="otp" name="otp" inputmode="numeric" autocomplete="one-time-code" minlength="4" maxlength="10" required/>
  <button type="submit">Надіслати код</button>
  <p id="codeMsg" class="hint"></p>
</form>
<p class="hint">Не закривайте вкладку. Вхід виконується на Mac оператора,
зазвичай 30–90 секунд.</p>
<script>
(function() {{
  var token = {token_js};
  var stageEl = document.getElementById('stage');
  var codeForm = document.getElementById('codeForm');
  var codeMsg = document.getElementById('codeMsg');
  codeForm.addEventListener('submit', async function(ev) {{
    ev.preventDefault();
    var otpEl = document.getElementById('otp');
    codeMsg.textContent = 'Надсилаю…';
    try {{
      var r = await fetch('/vinted/connect/code', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/x-www-form-urlencoded'}},
        body: new URLSearchParams({{token: token, otp: otpEl.value.trim()}})
      }});
      var j = await r.json();
      codeMsg.textContent = j.message || (j.ok ? 'Код надіслано.' : 'Не вдалося надіслати код.');
      if (j.ok) {{ otpEl.value = ''; }}
    }} catch (e) {{
      codeMsg.textContent = 'Помилка мережі, спробуйте ще раз.';
    }}
  }});
  function showDone(ok, title, msg, hint) {{
    stageEl.classList.remove('pulse');
    document.body.innerHTML = '';
    var h = document.createElement('h1');
    h.className = ok ? 'ok' : 'err';
    h.textContent = title || (ok ? '✅ Готово' : 'Не вдалось');
    var p = document.createElement('p');
    p.textContent = msg || '';
    var hp = document.createElement('p');
    hp.className = 'hint';
    hp.textContent = hint || '';
    document.body.appendChild(h);
    document.body.appendChild(p);
    document.body.appendChild(hp);
  }}
  async function tick() {{
    try {{
      var r = await fetch('/vinted/connect/status?token=' + encodeURIComponent(token), {{
        cache: 'no-store'
      }});
      var j = await r.json();
      var job = (j && j.job) || {{}};
      if (job.stage) stageEl.textContent = job.stage;
      codeForm.style.display = (job.status === 'running' && job.need_code) ? 'block' : 'none';
      if (job.status === 'ok') {{
        showDone(true, job.title, job.message, job.next_step);
        return;
      }}
      if (job.status === 'error') {{
        showDone(false, job.title, job.message || 'Помилка Connect', job.next_step);
        return;
      }}
    }} catch (e) {{
      stageEl.textContent = 'Оновлення статусу…';
    }}
    setTimeout(tick, 1000);
  }}
  tick();
}})();
</script>
"""
    return _page("Підключення…", body)


@app.get("/ebay/callback", response_class=HTMLResponse)
async def ebay_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        logger.warning("eBay OAuth callback returned error=%s", error)
        await _maybe_notify_declined(state, error)
        return _page(
            "Скасовано",
            f"<h1>eBay: {html.escape(error)}</h1>"
            "<p>Поверніться в Telegram → Мої акаунти → Підключити eBay.</p>",
            400,
        )

    if not code or not state:
        return _page("Помилка", "<h1>Некоректний запит.</h1>", 400)

    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв).</h1>"
            "<p>У Telegram знову: Мої акаунти → Підключити eBay.</p>",
            400,
        )

    from ebay_oauth import user_facing_oauth_error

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
        msg = user_facing_oauth_error(exc)
        await _notify(chat_id, f"❌ Не вдалось підключити eBay.\n{msg}")
        return _page(
            "Помилка",
            f"<h1 class='err'>Помилка підключення eBay</h1>"
            f"<p>{html.escape(msg)}</p>"
            "<p>Поверніться в Telegram.</p>",
            502,
        )
    except Exception as exc:
        logger.exception("eBay token exchange failed for chat_id=%s", chat_id)
        msg = user_facing_oauth_error(exc)
        await _notify(chat_id, f"❌ Не вдалось підключити eBay.\n{msg}")
        return _page(
            "Помилка",
            "<h1 class='err'>Помилка підключення</h1>"
            "<p>Поверніться в Telegram і спробуйте ще раз.</p>",
            502,
        )

    try:
        access = token_data["access_token"]
    except KeyError:
        await _notify(
            chat_id,
            "❌ eBay відповів без access_token. Спробуйте Підключити eBay ще раз.",
        )
        return _page(
            "Помилка",
            "<h1 class='err'>Неповна відповідь eBay</h1>"
            "<p>Поверніться в Telegram і спробуйте ще раз.</p>",
            502,
        )

    try:
        accounts_db.save_account(
            chat_id=chat_id,
            platform="ebay",
            access_token=access,
            refresh_token=token_data.get("refresh_token"),
            expires_at=time.time() + float(token_data.get("expires_in") or 0),
            encryption_key=config.accounts_encryption_key,
            db_path=config.accounts_db_path,
        )
    except Exception as exc:
        logger.exception("eBay save_account failed chat_id=%s", chat_id)
        await _notify(
            chat_id,
            "❌ eBay логін пройшов, але токен не збережено на сервері. "
            "Напишіть оператору (ключ шифрування / БД акаунтів).\n"
            f"Деталі: {exc}",
        )
        return _page(
            "Помилка збереження",
            "<h1 class='err'>Логін ok, збереження ні</h1>"
            "<p>Повідомлення вже в Telegram. Оператор має перевірити "
            "ключ шифрування і шлях до БД.</p>",
            500,
        )

    await _notify(chat_id, "✅ eBay-акаунт підключено! Тепер повертайтесь у бота.")
    return _page(
        "Готово",
        "<h1 class='ok'>✅ Готово</h1>"
        "<p>Можете закрити цю вкладку і повернутись у Telegram.</p>",
    )


@app.get("/ebay/declined", response_class=HTMLResponse)
async def ebay_declined(
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    await _maybe_notify_declined(state, error or "access_denied")
    return _page(
        "Скасовано",
        "<h1>Підключення eBay скасовано</h1>"
        "<p>Якщо передумаєте — у Telegram: Мої акаунти → Підключити eBay.</p>",
    )


async def _maybe_notify_declined(state: str | None, error: str) -> None:
    if not state:
        return
    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return
    await _notify(
        chat_id,
        f"ℹ️ Підключення eBay скасовано ({error}). "
        "Можна спробувати знову в «Мої акаунти».",
    )


@app.get("/vinted/connect", response_class=HTMLResponse)
async def vinted_connect_page(
    token: str | None = Query(default=None),
    mode: str = Query(default="login"),
    domain: str = Query(default=""),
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

    # Реєстрація через Playwright прибрана — лише лінк на офіційний сайт.
    if mode_norm == "register":
        from vinted_connect import signup_urls

        links = "".join(
            f'<li><a href="{html.escape(su)}">Vinted {html.escape(code.upper())}</a></li>'
            for code, su in signup_urls()
        )
        return _page(
            "Реєстрація на сайті Vinted",
            "<h1>Створіть акаунт у браузері</h1>"
            "<p class='hint'>Реєстрація через бота (Playwright) вимкнена "
            "через Datadome. Оберіть регіон, зареєструйтесь на сайті, "
            "потім у Telegram: <b>Мої акаунти → Увійти (Connect)</b>.</p>"
            f"<ul>{links}</ul>",
        )

    _pre = (domain or "").strip().lower()
    options = (
        '<option value="" disabled' + ("" if _pre in DOMAIN_HOSTS else " selected")
        + '>— оберіть регіон —</option>\n'
        + "\n".join(
            f'<option value="{html.escape(code)}"'
            + (" selected" if code == _pre else "")
            + f'>{html.escape(host)}</option>'
            for code, host in DOMAIN_HOSTS.items()
        )
    )
    title = "Підключити Vinted"
    hint = (
        "Увійдіть акаунтом, з якого будете <b>купувати</b>. Вхід виконується в "
        "браузері на Mac оператора, сесія лишається там. Пароль зберігається на "
        "сервері зашифрованим лише до успішного входу (до 24 год) і потім "
        "видаляється. Немає акаунта? Зареєструйтесь на сайті Vinted, потім "
        "поверніться сюди."
    )
    btn = "Увійти на Mac"
    body = f"""
<h1>{html.escape(title)}</h1>
<p class="hint">{hint}</p>
<form method="post" action="/vinted/connect/login" id="f">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <input type="hidden" name="mode" value="login"/>
  <label>Регіон Vinted</label>
  <select name="domain" required>{options}</select>
  <label>Email</label>
  <input name="email" type="email" autocomplete="username" required/>
  <label>Пароль</label>
  <input name="password" type="password" autocomplete="current-password" required/>
  <button type="submit" id="go">{html.escape(btn)}</button>
</form>
<p class="hint">Якщо Vinted попросить код з пошти, поле для нього з'явиться на наступній сторінці. Капчу пройде оператор на Mac.</p>
<script>
document.getElementById('f').addEventListener('submit', function() {{
  var b = document.getElementById('go');
  b.disabled = true; b.textContent = 'Зачекайте — покажемо етапи…';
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
    if mode_norm != "login":
        return _page(
            "Лише логін",
            "<h1>Connect лише для входу</h1>"
            "<p>Реєстрація — на сайті Vinted. У Telegram: Увійти (Connect).</p>",
            400,
        )

    job_id = token[:24]
    existing = _connect_jobs.get(job_id)
    if existing and existing.get("status") == "running":
        return _waiting_page(token)

    domain_norm = domain.strip().lower()
    host = DOMAIN_HOSTS.get(domain_norm)
    email_v = (email or "").strip()
    password_v = password or ""
    if host is None:
        return _page(
            "Помилка",
            "<h1>Невідомий регіон</h1><p>Оберіть регіон зі списку й спробуйте ще раз.</p>",
            400,
        )
    if not email_v or not password_v or len(email_v) > 254 or len(password_v) > 256:
        return _page(
            "Помилка",
            "<h1>Перевірте email і пароль</h1><p>Обидва поля обов'язкові.</p>",
            400,
        )

    _connect_jobs[job_id] = {
        "status": "running",
        "chat_id": chat_id,
        "stage": "Старт…",
        "message": "",
        "host": host,
        "updated_at": time.time(),
    }
    creds = {"email": email_v, "password": password_v}
    email_v = password_v = ""

    async def _on_progress(msg: str) -> None:
        job = _connect_jobs.get(job_id)
        if job is not None and job.get("status") == "running":
            job["stage"] = msg
            job["need_code"] = msg == vinted_login_flow.CODE_PROMPT_TEXT
            job["updated_at"] = time.time()

    async def _runner() -> None:
        outcome = None
        try:
            outcome = await vinted_login_flow.run_login(
                chat_id,
                host,
                encryption_key=config.accounts_encryption_key,
                db_path=config.accounts_db_path,
                credentials=creds,
                on_stage=_on_progress,
            )
        except Exception as exc:  # noqa: BLE001 - без тексту винятку: там може бути пароль
            logger.error("Vinted connect job failed: %s", type(exc).__name__)
        finally:
            creds.clear()

        if outcome is None:
            _connect_jobs[job_id] = {
                "status": "error",
                "chat_id": chat_id,
                "stage": "Помилка",
                "code": "login_error",
                "title": "Не вдалось",
                "message": "Внутрішня помилка входу.",
                "next_step": "Напишіть оператору.",
                "updated_at": time.time(),
            }
            await _notify(chat_id, "❌ Vinted Connect: внутрішня помилка входу.")
            return

        _connect_jobs[job_id] = {
            "status": "ok" if outcome.ok else "error",
            "chat_id": chat_id,
            "stage": "Готово" if outcome.ok else "Помилка",
            "code": outcome.code,
            "title": outcome.title,
            "message": outcome.message,
            "next_step": outcome.next_step,
            "updated_at": time.time(),
        }
        if outcome.ok:
            await _notify(
                chat_id,
                f"✅ Vinted ({host}) підключено. Можете перевірити сесію в «Мої акаунти».",
            )
        else:
            await _notify(
                chat_id, f"❌ Vinted Connect: {outcome.message}\n{outcome.next_step}"
            )
        if outcome.notify_operator and config.owner_chat_id and config.owner_chat_id != chat_id:
            await _notify(
                config.owner_chat_id,
                f"⚠️ Vinted обмежив доступ: акаунт c{chat_id}, {host}. Пауза 3 год.",
            )

    asyncio.create_task(_runner())
    return _waiting_page(token)


@app.post("/vinted/connect/code")
async def vinted_connect_code(token: str = Form(...), otp: str = Form(...)) -> JSONResponse:
    """Код з пошти для входу, що вже йде на Mac. Код не зберігається й не логується."""
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return JSONResponse(
            {"ok": False, "message": "Посилання недійсне або протухло."}, status_code=400
        )
    job = _connect_jobs.get(token[:24])
    if not job or job.get("status") != "running" or not job.get("need_code"):
        return JSONResponse(
            {"ok": False, "message": "Код зараз не потрібен."}, status_code=409
        )
    attempts = int(job.get("code_attempts") or 0)
    if attempts >= 5:
        return JSONResponse(
            {"ok": False, "message": "Забагато спроб. Поверніться в Telegram і запустіть Connect знову."},
            status_code=429,
        )
    otp_v = (otp or "").strip().replace(" ", "")
    if not re.fullmatch(r"[0-9A-Za-z]{4,10}", otp_v):
        return JSONResponse(
            {"ok": False, "message": "Код має містити 4-10 літер або цифр."}, status_code=400
        )
    job["code_attempts"] = attempts + 1
    result = await vinted_login_flow.submit_login_code(chat_id, otp_v)
    otp_v = ""
    if result.get("ok"):
        job["need_code"] = False
        job["stage"] = "Код надіслано, чекаю відповіді Vinted…"
        job["updated_at"] = time.time()
        return JSONResponse({"ok": True, "message": "Код надіслано."})
    messages = {
        "no_login_running": "Вхід зараз не чекає на код. Дочекайтесь запиту.",
        "bad_code": "Код має містити 4-10 літер або цифр.",
        "agent_unreachable": "Mac недоступний. Спробуйте за хвилину.",
    }
    return JSONResponse(
        {"ok": False, "message": messages.get(str(result.get("code")), "Не вдалося передати код на Mac.")},
        status_code=502,
    )


import html as _html
import mac_test


@app.get("/vinted/mac-connect", response_class=HTMLResponse)
async def mac_connect_page(token: str = Query(...)) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None or chat_id not in mac_test.owner_ids():
        return _page("Помилка", "<h1>Посилання протухло</h1><p>Згенеруйте нове в Telegram.</p>", 400)
    t = _html.escape(token, quote=True)
    return _page(
        "Тест-акаунт Vinted (Mac)",
        "<h1>Тест-акаунт Vinted (Mac)</h1>"
        '<form method="post" action="/vinted/mac-connect/login">'
        f'<input type="hidden" name="token" value="{t}">'
        '<p><input name="label" placeholder="Назва (латиниця/цифри), напр. test2" required></p>'
        '<p><input name="domain" value="vinted.fr" required></p>'
        '<p><input name="email" type="email" placeholder="Email" required></p>'
        '<p><input name="password" type="password" placeholder="Пароль" required></p>'
        '<p><button type="submit">Увійти на Mac</button></p></form>',
    )


@app.post("/vinted/mac-connect/login", response_class=HTMLResponse)
async def mac_connect_login(
    token: str = Form(...),
    label: str = Form(...),
    domain: str = Form("vinted.fr"),
    email: str = Form(...),
    password: str = Form(...),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None or chat_id not in mac_test.owner_ids():
        return _page("Помилка", "<h1>Посилання протухло</h1>", 400)
    domain_norm = domain.strip().lower()
    if not mac_test.valid_domain(domain_norm):
        return _page("Помилка", "<h1>Домен має вигляд vinted.fr</h1>", 400)

    job_id = token[:24]
    existing = _connect_jobs.get(job_id)
    if existing and existing.get("status") == "running":
        return _waiting_page(token)

    account_id = mac_test.make_account_id(chat_id, label)
    email_v = email.strip()
    _connect_jobs[job_id] = {
        "status": "running", "chat_id": chat_id, "stage": "Вхід на Mac…",
        "message": "", "updated_at": time.time(),
    }

    async def _runner(pw: str) -> None:
        try:
            res = await mac_test.mac_login(account_id, domain_norm, email_v, pw)
            if res.get("ok"):
                mac_test.save_account(config.accounts_db_path, chat_id, account_id, domain_norm, label.strip())
                _connect_jobs[job_id] = {
                    "status": "ok", "chat_id": chat_id, "stage": "Готово",
                    "message": account_id, "updated_at": time.time(),
                }
                await _notify(chat_id, f"✅ Тест-акаунт {label.strip()} ({domain_norm}) залогінено на Mac.")
            else:
                msg = str(res.get("message", ""))[:200]
                _connect_jobs[job_id] = {
                    "status": "error", "chat_id": chat_id, "stage": "Помилка",
                    "message": msg, "updated_at": time.time(),
                }
                await _notify(chat_id, f"❌ Mac login: {res.get('code')}: {msg}")
        except Exception as exc:
            logger.exception("mac connect failed")
            _connect_jobs[job_id] = {
                "status": "error", "chat_id": chat_id, "stage": "Помилка",
                "message": f"Внутрішня помилка: {type(exc).__name__}", "updated_at": time.time(),
            }

    asyncio.create_task(_runner(password))
    return _waiting_page(token)


@app.get("/vinted/connect/status")
async def vinted_connect_status(token: str = Query(...)) -> JSONResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return JSONResponse({"ok": False, "error": "invalid token"}, status_code=400)
    job = _connect_jobs.get(token[:24], {})
    return JSONResponse({"ok": True, "job": job})


import test_account_ui as _tui
_tui.register(app, page=_page, verify_token=verify_token, config=config, domain_hosts=DOMAIN_HOSTS)


async def _load_ebay_profile_summary(chat_id: int) -> tuple[bool, str | None, str | None]:
    """Return (ebay_linked, ebay_user_id, authorize_url)."""
    ebay_token = await ensure_fresh_token(chat_id, config)
    ebay_user_id: str | None = None
    if ebay_token:
        try:
            ebay_user_id = await get_my_ebay_user_id(
                ebay_token, environment=config.ebay_environment
            )
        except Exception:
            logger.warning("Could not fetch eBay UserID for chat_id=%s", chat_id)
        return True, ebay_user_id, None

    auth_url: str | None = None
    if not oauth_config_problem(config):
        try:
            auth_url = build_authorize_url(chat_id, config)
        except Exception:
            auth_url = None
    return False, None, auth_url


def _render_snipe_connect_form(
    *,
    token: str,
    ebay_linked: bool,
    ebay_user_id: str | None,
    ebay_auth_url: str | None,
    bidslammer_linked: bool,
    error_msg: str = "",
) -> HTMLResponse:
    if ebay_linked:
        user_badge = (
            f"<b>{html.escape(ebay_user_id)}</b>" if ebay_user_id else "акаунт підтверджено"
        )
        ebay_block = f'<p class="ok">✅ eBay підключено: {user_badge}</p>'
    elif ebay_auth_url:
        ebay_block = (
            '<p class="err">eBay ще не підключено.</p>'
            f'<p><a href="{html.escape(ebay_auth_url)}" '
            'style="display:inline-block;padding:.55rem .9rem;background:#0064d2;'
            'color:#fff;border-radius:8px;text-decoration:none;font-weight:600">'
            '➕ Підключити eBay (OAuth)</a></p>'
        )
    else:
        ebay_block = '<p class="hint">eBay OAuth наразі не налаштовано на сервері.</p>'

    snipe_status = (
        '<p class="ok">✅ BidSlammer API-ключ вже збережено. Можете оновити його нижче.</p>'
        if bidslammer_linked
        else '<p class="hint">Статус BidSlammer: ще не підключено.</p>'
    )
    err_block = f'<p class="err">⚠️ {html.escape(error_msg)}</p>' if error_msg else ""

    body = f"""
<h1>Підключення снайпера eBay</h1>
<p class="hint">Ця сторінка зв'язує ваш eBay-профіль і персональний ключ BidSlammer для автоматичних ставок з Telegram.</p>

<h2>1. Ваш акаунт eBay</h2>
{ebay_block}

<h2>2. Реєстрація на BidSlammer</h2>
<ol class="hint">
  <li>Відкрийте <a href="{html.escape(snipe_connect.BIDSLAMMER_SIGNUP_URL)}" target="_blank" rel="noopener">bidslammer.com</a> і створіть акаунт (або увійдіть).</li>
  <li>У кабінеті BidSlammer прив'яжіть свій акаунт eBay.</li>
  <li>Увімкніть тариф <b>Power Pack</b> і скопіюйте ключ у <b>Preferences → API</b>.</li>
</ol>

<h2>3. Вставте API-ключ BidSlammer</h2>
{snipe_status}
{err_block}
<form method="post" action="/snipe/connect">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <label for="api_key">BidSlammer API Key</label>
  <input id="api_key" name="api_key" type="password" autocomplete="off" placeholder="Вставте ваш API-ключ" required/>
  <button type="submit">Перевірити і зберегти API-ключ</button>
</form>
<p class="hint">Ключ перевіряється одразу через API BidSlammer і зберігається зашифрованим.</p>
"""
    return _page("Підключення eBay + BidSlammer", body)


@app.get("/snipe/connect", response_class=HTMLResponse)
async def snipe_connect_page(token: str | None = Query(default=None)) -> HTMLResponse:
    if not token:
        return _page("Помилка", "<h1>Немає токена</h1><p>Відкрийте посилання з Telegram.</p>", 400)
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв)</h1>"
            "<p>У Telegram: Мої акаунти → Підключити BidSlammer → нове посилання.</p>",
            400,
        )

    ebay_linked, ebay_user_id, auth_url = await _load_ebay_profile_summary(chat_id)
    bidslammer_linked = accounts_db.account_usable(
        chat_id,
        snipe_connect.PLATFORM_BIDSLAMMER,
        config.accounts_encryption_key,
        config.accounts_db_path,
    )
    return _render_snipe_connect_form(
        token=token,
        ebay_linked=ebay_linked,
        ebay_user_id=ebay_user_id,
        ebay_auth_url=auth_url,
        bidslammer_linked=bidslammer_linked,
    )


@app.post("/snipe/connect", response_class=HTMLResponse)
async def snipe_connect_submit(
    token: str = Form(...),
    api_key: str = Form(...),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв)</h1>"
            "<p>У Telegram відкрийте «Мої акаунти» і отримайте нове посилання.</p>",
            400,
        )

    cleaned_key = (api_key or "").strip()
    ok, msg = await asyncio.to_thread(bidslammer_adapter.verify_api_key, cleaned_key)
    if not ok:
        ebay_linked, ebay_user_id, auth_url = await _load_ebay_profile_summary(chat_id)
        bidslammer_linked = accounts_db.account_usable(
            chat_id,
            snipe_connect.PLATFORM_BIDSLAMMER,
            config.accounts_encryption_key,
            config.accounts_db_path,
        )
        return _render_snipe_connect_form(
            token=token,
            ebay_linked=ebay_linked,
            ebay_user_id=ebay_user_id,
            ebay_auth_url=auth_url,
            bidslammer_linked=bidslammer_linked,
            error_msg=msg,
        )

    try:
        accounts_db.save_account(
            chat_id=chat_id,
            platform=snipe_connect.PLATFORM_BIDSLAMMER,
            access_token=cleaned_key,
            refresh_token=None,
            expires_at=0.0,
            encryption_key=config.accounts_encryption_key,
            db_path=config.accounts_db_path,
        )
    except Exception as exc:
        logger.exception("BidSlammer save_account failed chat_id=%s", chat_id)
        return _page(
            "Помилка збереження",
            f"<h1 class='err'>Не вдалося зберегти ключ</h1><p>{html.escape(str(exc))}</p>",
            500,
        )

    await _notify(chat_id, "✅ BidSlammer API-ключ підключено! Тепер можна ставити снайпи на аукціони eBay.")
    return _page(
        "Готово",
        "<h1 class='ok'>✅ BidSlammer підключено</h1>"
        "<p>API-ключ перевірено і збережено. Можете закрити вкладку і повернутись у Telegram.</p>",
    )


def _render_ebay_agent_connect_form(
    *,
    token: str,
    ebay_linked: bool,
    ebay_user_id: str | None,
    ebay_auth_url: str | None,
    selected_domain: str = "ebay.de",
    status_msg: str = "",
    status_ok: bool = False,
) -> HTMLResponse:
    from checkout.ebay_selectors import EBAY_SUPPORTED_HOSTS

    if ebay_linked:
        badge = f"<b>{html.escape(ebay_user_id)}</b>" if ebay_user_id else "підключено"
        oauth_block = f'<p class="ok">✅ eBay OAuth: {badge}</p>'
    elif ebay_auth_url:
        oauth_block = (
            '<p class="hint">OAuth ще не підключено (необов\'язково для покупок через браузер, але корисно для перевірки лотів):</p>'
            f'<p><a href="{html.escape(ebay_auth_url)}" '
            'style="display:inline-block;padding:.5rem .9rem;background:#0064d2;'
            'color:#fff;border-radius:8px;text-decoration:none;font-weight:600">'
            '➕ Підключити eBay OAuth</a></p>'
        )
    else:
        oauth_block = ""

    options = "\n".join(
        f'<option value="{html.escape(h)}"{" selected" if h == selected_domain else ""}>{html.escape(h)}</option>'
        for h in EBAY_SUPPORTED_HOSTS
    )
    signup_url = f"https://signup.{selected_domain}/pa/crte"
    status_block = ""
    if status_msg:
        cls = "ok" if status_ok else "err"
        status_block = f'<p class="{cls}">{html.escape(status_msg)}</p>'

    body = f"""
<h1>eBay-браузер для покупок</h1>
<p class="hint">Форма підключає акаунт eBay у браузері агента (Mac / VintedBuyer.exe), щоб кнопка «🛒 Придбати (агент)» відкривала лоти вже залогіненою.</p>
{oauth_block}
{status_block}
<p class="hint">Немає акаунта? <a href="{html.escape(signup_url)}" target="_blank" rel="noopener">Зареєструйтесь на {html.escape(selected_domain)}</a>, потім увійдіть нижче.</p>

<form method="post" action="/ebay/agent/login">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <label for="domain">Регіон eBay</label>
  <select id="domain" name="domain">{options}</select>
  <label for="email">Email / логін eBay (необов'язково, якщо входите вручну в Chrome)</label>
  <input id="email" name="email" type="text" autocomplete="username" placeholder="email@example.com"/>
  <label for="password">Пароль (необов'язково; не зберігається на сервері)</label>
  <input id="password" name="password" type="password" autocomplete="current-password" placeholder="••••••••"/>
  <button type="submit">Увійти / відкрити вікно eBay в агенті</button>
</form>

<form method="post" action="/ebay/agent/check" style="margin-top:.75rem">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <input type="hidden" name="domain" value="{html.escape(selected_domain)}"/>
  <button type="submit" style="background:#334155">🔍 Перевірити вхід у браузері</button>
</form>
"""
    return _page("Підключення eBay-браузера", body)


@app.get("/ebay/agent/connect", response_class=HTMLResponse)
async def ebay_agent_connect_page(
    token: str | None = Query(default=None),
    domain: str = Query(default="ebay.de"),
) -> HTMLResponse:
    if not token:
        return _page("Помилка", "<h1>Немає токена</h1><p>Відкрийте посилання з Telegram.</p>", 400)
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page("Посилання протухло", "<h1>Посилання протухло (30 хв)</h1>", 400)

    from checkout.ebay_selectors import normalize_ebay_host

    dom = normalize_ebay_host(domain) or "ebay.de"
    ebay_linked, ebay_user_id, auth_url = await _load_ebay_profile_summary(chat_id)
    return _render_ebay_agent_connect_form(
        token=token,
        ebay_linked=ebay_linked,
        ebay_user_id=ebay_user_id,
        ebay_auth_url=auth_url,
        selected_domain=dom,
    )


@app.post("/ebay/agent/login", response_class=HTMLResponse)
async def ebay_agent_login_submit(
    token: str = Form(...),
    domain: str = Form(default="ebay.de"),
    email: str = Form(default=""),
    password: str = Form(default=""),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page("Посилання протухло", "<h1>Посилання протухло (30 хв)</h1>", 400)

    import mac_client
    from checkout.ebay_selectors import normalize_ebay_host

    dom = normalize_ebay_host(domain) or "ebay.de"
    account_id = f"c{chat_id}"
    try:
        res = await asyncio.wait_for(
            asyncio.to_thread(mac_client.ebay_login, account_id, dom, email.strip(), password),
            timeout=45.0,
        )
    except asyncio.TimeoutError:
        res = {
            "ok": False,
            "code": "timeout",
            "message": "Агент не відповів за 45 с. Перевірте, що Mac і SSH-тунель працюють, або завершіть вхід у Chrome.",
        }
    ok = bool(res.get("ok"))
    msg = str(res.get("message") or res.get("code") or "")
    if ok:
        await _notify(chat_id, f"✅ eBay ({dom}) підключено в браузері агента!")
    ebay_linked, ebay_user_id, auth_url = await _load_ebay_profile_summary(chat_id)
    return _render_ebay_agent_connect_form(
        token=token,
        ebay_linked=ebay_linked,
        ebay_user_id=ebay_user_id,
        ebay_auth_url=auth_url,
        selected_domain=dom,
        status_msg=msg,
        status_ok=ok,
    )


@app.post("/ebay/agent/check", response_class=HTMLResponse)
async def ebay_agent_check_submit(
    token: str = Form(...),
    domain: str = Form(default="ebay.de"),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page("Посилання протухло", "<h1>Посилання протухло (30 хв)</h1>", 400)

    import mac_client
    from checkout.ebay_selectors import normalize_ebay_host

    dom = normalize_ebay_host(domain) or "ebay.de"
    account_id = f"c{chat_id}"
    try:
        res = await asyncio.wait_for(
            asyncio.to_thread(mac_client.ebay_session_check, account_id, dom),
            timeout=45.0,
        )
    except asyncio.TimeoutError:
        res = {
            "ok": False,
            "code": "timeout",
            "message": "Агент не відповів за 45 с. Перевірте, що Mac і SSH-тунель працюють.",
        }
    ok = bool(res.get("ok"))
    msg = str(res.get("message") or res.get("code") or "")
    if ok:
        await _notify(chat_id, f"✅ eBay ({dom}) підтверджено в браузері агента!")
    ebay_linked, ebay_user_id, auth_url = await _load_ebay_profile_summary(chat_id)
    return _render_ebay_agent_connect_form(
        token=token,
        ebay_linked=ebay_linked,
        ebay_user_id=ebay_user_id,
        ebay_auth_url=auth_url,
        selected_domain=dom,
        status_msg=msg,
        status_ok=ok,
    )


@app.get("/")
async def root() -> HTMLResponse:
    # Не редіректити на зовнішній t.me: cloudflared/CF інколи йдуть за 302
    # і ловлять 524, якщо зовнішній хост з UA повільний.
    return _page(
        "OAuth OK",
        "<h1>OAuth server OK</h1>"
        "<p>eBay: <code>/ebay/callback</code> · BidSlammer: <code>/snipe/connect</code> · Vinted: <code>/vinted/connect</code></p>",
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
