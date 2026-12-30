"""eBay Buy It Now + Checkout automation helpers for the local browser agent.

Reuses the persistent Chrome profile manager and parking/pay safeguards from
``checkout.mac_agent`` while isolating eBay selectors and flows in this module.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from urllib.parse import urlparse

from checkout.ebay_selectors import (
    EBAY_ADDRESS_SELECTORS,
    EBAY_BUY_NOW_SELECTORS,
    EBAY_CONTINUE_SELECTORS,
    EBAY_COOKIE_ACCEPT_SELECTORS,
    EBAY_LOGGED_IN_SELECTORS,
    EBAY_PAY_SCREEN_SELECTORS,
    EBAY_PAYMENT_SELECTORS,
    EBAY_SHIPPING_SELECTORS,
    EBAY_SIGNIN_SELECTORS,
    EBAY_TOTAL_SELECTORS,
    EBAY_PROFILE_DOMAIN,
    host_from_ebay_item_url,
    normalize_ebay_host,
)
from checkout.timing import CheckoutTrace

logger = logging.getLogger(__name__)


async def _first_visible(page, selectors: tuple[str, ...], timeout_ms: int = 800):
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            await loc.wait_for(state="visible", timeout=timeout_ms)
            return loc, sel
        except Exception:
            continue
    return None, None


async def _dismiss_ebay_cookies(page) -> None:
    loc, _ = await _first_visible(page, EBAY_COOKIE_ACCEPT_SELECTORS, timeout_ms=700)
    if loc is not None:
        try:
            await loc.click()
            await page.wait_for_timeout(200)
        except Exception:
            pass


async def _is_ebay_logged_in(page) -> bool:
    for sel in EBAY_SIGNIN_SELECTORS:
        try:
            if await page.locator(sel).first.is_visible():
                return False
        except Exception:
            continue
    for sel in EBAY_LOGGED_IN_SELECTORS:
        try:
            if await page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue
    try:
        # 2026 eBay header renders .gh-identity + .gh-my-ebay without signed-out wrapper when logged in.
        if await page.locator(".gh-identity").first.is_visible() and await page.locator(".gh-my-ebay").first.is_visible():
            return True
    except Exception:
        pass
    return False


async def _read_text(page, selectors: tuple[str, ...]) -> str | None:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible():
                text = (await loc.inner_text(timeout=1_000)).strip()
                if text:
                    return text
        except Exception:
            continue
    return None


async def _dbg_ebay_summary_candidates(page) -> None:
    from checkout.mac_agent import _debug_enabled

    if not _debug_enabled():
        return
    try:
        rows = await page.evaluate(
            r"""() => {
  const money = /(?:€|£|\$|zł)\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:€|£|\$|zł|EUR|GBP|USD|PLN)/g;
  const out = [];
  document.querySelectorAll('[data-test-id],[data-testid]').forEach(e => {
    if (out.length >= 50) return;
    const text = (e.innerText || '').slice(0, 300);
    const amounts = (text.match(money) || []).slice(0, 3);
    if (!amounts.length) return;
    out.push({
      id: e.getAttribute('data-test-id') || e.getAttribute('data-testid') || '',
      tag: e.tagName.toLowerCase(),
      amounts: amounts,
    });
  });
  return out;
}"""
        )
        print(f"[ebay:dbg:summary] url={urlparse(page.url).path} rows={rows}", flush=True)
    except Exception as exc:
        print(f"[ebay:dbg:summary] failed: {type(exc).__name__}", flush=True)


async def _read_ebay_summary(page):
    from checkout.mac_agent import CheckoutSummary, parse_money

    total_text = await _read_text(page, EBAY_TOTAL_SELECTORS)
    shipping_text = await _read_text(page, EBAY_SHIPPING_SELECTORS)
    pay_text = await _read_text(page, EBAY_PAYMENT_SELECTORS)
    addr_text = await _read_text(page, EBAY_ADDRESS_SELECTORS)

    parsed_total = parse_money(total_text or "")
    parsed_ship = parse_money(shipping_text or "")
    if parsed_total is None:
        await _dbg_ebay_summary_candidates(page)
    return CheckoutSummary(
        total_cents=parsed_total[0] if parsed_total else None,
        currency=parsed_total[1] if parsed_total else (parsed_ship[1] if parsed_ship else None),
        shipping_cents=parsed_ship[0] if parsed_ship else None,
        address_present=bool(addr_text) if addr_text is not None else None,
        card_present=bool(pay_text) if pay_text is not None else None,
    )


async def ebay_session_check(agent, account_id: str, domain: str):
    from checkout.mac_agent import (
        ProfileLaunchError,
        SessionCheckResponse,
        valid_account_id,
    )

    host = normalize_ebay_host(domain)
    if not valid_account_id(account_id):
        return SessionCheckResponse(ok=False, code="bad_account", message="Невірний account_id.")
    if not host:
        return SessionCheckResponse(ok=False, code="bad_domain", message="Невірний домен eBay.")

    key = f"{account_id}-{EBAY_PROFILE_DOMAIN}"
    lease = await agent.acquire_profile(account_id, EBAY_PROFILE_DOMAIN)
    if lease is None:
        return SessionCheckResponse(ok=False, code="profile_busy", message="Профіль зайнятий.")

    try:
        async with lease:
            context = await agent._profile_context(key, account_id, EBAY_PROFILE_DOMAIN)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(f"https://www.{host}/", wait_until="domcontentloaded", timeout=20_000)
                await _dismiss_ebay_cookies(page)
                logged_in = await _is_ebay_logged_in(page)
                if logged_in:
                    return SessionCheckResponse(
                        ok=True,
                        code="ok",
                        message=f"eBay ({host}) увійшов.",
                        logged_in=True,
                        token_fresh=True,
                    )
                return SessionCheckResponse(
                    ok=False,
                    code="login_required",
                    message=f"У браузері потрібен вхід на {host}. Відкрийте eBay і увійдіть.",
                    logged_in=False,
                    token_fresh=False,
                )
            finally:
                await agent._close_ctx(context)
    except ProfileLaunchError as exc:
        return SessionCheckResponse(ok=False, code="browser_error", message=f"Помилка Chrome: {exc}")
    except Exception as exc:
        logger.exception("eBay session check failed")
        return SessionCheckResponse(ok=False, code="browser_error", message=f"Помилка: {type(exc).__name__}")


async def ebay_prepare(agent, request):
    from checkout.mac_agent import (
        ParkedCheckout,
        ProfileLaunchError,
        _step_pause,
        _timeout_ms,
        valid_account_id,
    )

    trace = CheckoutTrace(request.request_id, kind="prepare")
    host = host_from_ebay_item_url(request.item_url)
    if not host:
        return agent._response(
            trace,
            ok=False,
            code="invalid_item_url",
            message="Потрібне HTTPS-посилання на лот eBay (/itm/...).",
        )
    if not valid_account_id(request.account_id):
        return agent._response(trace, ok=False, code="bad_account", message="Невірний account_id.")

    key = f"{request.account_id}-{EBAY_PROFILE_DOMAIN}"
    lease = await agent.acquire_profile(request.account_id, EBAY_PROFILE_DOMAIN)
    if lease is None:
        return agent._response(
            trace, ok=False, code="profile_busy",
            message="Профіль eBay зараз зайнятий іншою дією.", domain=host,
        )

    keep_open = False
    context = None
    try:
        async with lease:
            with trace.stage("chrome_launch"):
                context = await agent._profile_context(key, request.account_id, EBAY_PROFILE_DOMAIN)
                page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(_timeout_ms("MAC_AGENT_STEP_TIMEOUT_MS", 10_000))

            with trace.stage("item_navigation"):
                cur_url = (page.url or "").lower()
                if not cur_url.startswith(f"https://www.{host}"):
                    try:
                        await page.goto(f"https://www.{host}/", wait_until="domcontentloaded", timeout=15_000)
                        await page.wait_for_timeout(350)
                    except Exception:
                        pass
                resp = await page.goto(
                    request.item_url,
                    wait_until="domcontentloaded",
                    timeout=_timeout_ms("MAC_AGENT_NAV_TIMEOUT_MS", 25_000),
                )
                page_html_low = (await page.content()).lower()
                if "something went wrong on our end" in page_html_low or "error page" in (await page.title() or "").lower():
                    return agent._response(
                        trace,
                        ok=False,
                        code="blocked",
                        message="eBay тимчасово показав сторінку захисту (Something went wrong). Спробуйте ще раз через хвилину.",
                        domain=host,
                    )
            status = getattr(resp, "status", None)
            if status == 404:
                return agent._response(
                    trace, ok=False, code="item_unavailable",
                    message="Лот eBay більше недоступний.", domain=host,
                )

            await _dismiss_ebay_cookies(page)
            logged_in = await _is_ebay_logged_in(page)
            if os.getenv("MAC_AGENT_DEBUG", "").strip() == "1":
                print(f"[ebay:prepare] url={page.url} host={host} logged_in={logged_in}", flush=True)
            if not logged_in:
                return agent._response(
                    trace,
                    ok=False,
                    code="login_required",
                    message=(
                        f"Потрібен вхід у eBay ({host}). Увійдіть через Telegram → "
                        "«Мої акаунти» → «🛍️ eBay-браузер (покупки)» на нашому домені."
                    ),
                    domain=host,
                )

            await _step_pause(page)
            with trace.stage("buy_now_click"):
                buy_loc, _ = await _first_visible(page, EBAY_BUY_NOW_SELECTORS, timeout_ms=4_000)
                if buy_loc is None:
                    return agent._response(
                        trace,
                        ok=False,
                        code="buy_not_found",
                        message="Кнопку Buy It Now не знайдено (можливо аукціон або лот продано).",
                        domain=host,
                    )
                await buy_loc.click()

            await page.wait_for_timeout(400)
            cont_loc, _ = await _first_visible(page, EBAY_CONTINUE_SELECTORS, timeout_ms=1_500)
            if cont_loc is not None:
                try:
                    await cont_loc.click()
                except Exception:
                    pass

            with trace.stage("checkout_wait"):
                pay_loc, _ = await _first_visible(page, EBAY_PAY_SCREEN_SELECTORS, timeout_ms=15_000)
                if pay_loc is None:
                    cur_url = page.url or ""
                    if "signin.ebay." in cur_url:
                        keep_open = True
                        return agent._response(
                            trace, ok=False, code="login_required",
                            message="eBay запросив повторний вхід. Вікно відкрито.", domain=host,
                        )
                    return agent._response(
                        trace, ok=False, code="checkout_incomplete",
                        message="Не вдалося дійти до екрана оплати eBay.", domain=host,
                    )

            with trace.stage("read_summary"):
                summary = await _read_ebay_summary(page)

            checkout_id = str(uuid.uuid4())
            agent._park(
                key,
                ParkedCheckout(
                    checkout_id, host, page, context=context, account_id=request.account_id
                ),
            )
            keep_open = True
            return agent._response(
                trace,
                ok=True,
                code="checkout_ready",
                message="eBay checkout підготовлено (оплата ще не натиснута).",
                checkout_id=checkout_id,
                domain=host,
                screenshot_saved=await agent._screenshot(page, request.request_id),
                summary=summary.model_dump() if hasattr(summary, "model_dump") else summary,
            )
    except ProfileLaunchError as exc:
        return agent._response(
            trace, ok=False, code="browser_error",
            message=f"Помилка запуску Chrome: {exc}", domain=host,
        )
    except Exception as exc:
        logger.exception("eBay prepare failed")
        return agent._response(
            trace, ok=False, code="browser_error",
            message=f"Помилка eBay prepare: {type(exc).__name__}", domain=host,
        )
    finally:
        if not keep_open and context is not None:
            await agent._close_ctx(context)


def _url_path(url: str | None) -> str | None:
    return urlparse(url or "").path or None


async def ebay_pay(agent, checkout_id: str, request):
    import asyncio
    import hmac

    from checkout.mac_agent import (
        PayResponse,
        _lock_wait_s,
        _pay_allowed,
        _pay_dry,
        _watch_after_pay,
    )

    if not _pay_allowed():
        return PayResponse(
            ok=False, code="pay_disabled",
            message="Оплата вимкнена (MAC_AGENT_ALLOW_PAY != 1).", checkout_id=checkout_id,
        )
    if checkout_id in agent._paid:
        return PayResponse(
            ok=False, code="already_paid",
            message="Кнопка оплати для цього checkout_id вже натискалась.",
            checkout_id=checkout_id,
        )

    wanted = checkout_id.encode("utf-8", "replace")
    key = next(
        (
            k
            for k, slot in list(agent._slots.items())
            if slot is not None
            and slot.checkout is not None
            and hmac.compare_digest(slot.checkout.checkout_id.encode("utf-8", "replace"), wanted)
        ),
        None,
    )
    if key is None:
        return PayResponse(
            ok=False, code="not_ready",
            message="Припаркований eBay checkout не знайдено або він протух.",
            checkout_id=checkout_id,
        )

    lock = agent._account_locks.setdefault(key, asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), timeout=min(_lock_wait_s(), 5.0))
    except TimeoutError:
        return PayResponse(
            ok=False, code="not_ready",
            message="Профіль цього акаунта зайнятий.",
            checkout_id=checkout_id,
        )

    try:
        if checkout_id in agent._paid:
            return PayResponse(
                ok=False, code="already_paid",
                message="Кнопка оплати для цього checkout_id вже натискалась.",
                checkout_id=checkout_id,
            )
        slot = agent._slots.get(key)
        if slot is None or slot.checkout is None or slot.checkout.checkout_id != checkout_id:
            return PayResponse(
                ok=False, code="not_ready",
                message="Припаркований eBay checkout не знайдено або він протух.",
                checkout_id=checkout_id,
            )
        page = slot.checkout.page
        if page.is_closed():
            return PayResponse(
                ok=False, code="not_ready",
                message="Вікно checkout закрите.",
                checkout_id=checkout_id,
            )

        summary = await _read_ebay_summary(page)
        if summary.total_cents is None:
            return PayResponse(
                ok=False, code="not_ready",
                message="Не вдалося прочитати підсумкову суму на чекауті eBay.",
                checkout_id=checkout_id,
            )
        if summary.total_cents > request.expected_total_cents:
            return PayResponse(
                ok=False, code="amount_mismatch",
                message=f"Сума зросла: {summary.total_cents / 100:.2f} > {request.expected_total_cents / 100:.2f}.",
                checkout_id=checkout_id,
                total_cents=summary.total_cents,
                currency=summary.currency or request.currency,
            )

        pay_loc, _ = await _first_visible(page, EBAY_PAY_SCREEN_SELECTORS, timeout_ms=2_000)
        if pay_loc is None:
            return PayResponse(
                ok=False, code="not_ready",
                message="Кнопка Confirm and pay недоступна.",
                checkout_id=checkout_id,
            )
        if await pay_loc.is_disabled():
            return PayResponse(
                ok=False, code="payment_method_required",
                message="Кнопка Confirm and pay неактивна — додайте або виберіть картку в акаунті eBay.",
                checkout_id=checkout_id,
            )

        if _pay_dry():
            return PayResponse(
                ok=False, code="would_click",
                message="DRY-RUN: перевірки пройшли, але реальний клік оплати вимкнено (MAC_AGENT_PAY_DRY=1).",
                checkout_id=checkout_id,
                total_cents=summary.total_cents,
                currency=summary.currency or request.currency,
                url_path=_url_path(page.url),
            )

        agent._paid[checkout_id] = time.time()
        try:
            await pay_loc.click()
        except Exception as exc:
            return PayResponse(
                ok=False, code="pay_error",
                message=f"Не вдалося натиснути Confirm and pay: {type(exc).__name__}",
                checkout_id=checkout_id,
            )

        verdict, path = await _watch_after_pay(page)
        if verdict is None and path:
            low_path = path.lower()
            if any(marker in low_path for marker in ("confirmation", "thank", "order-placed", "success")):
                verdict = "confirmed"
        if verdict == "confirmed":
            return PayResponse(
                ok=True, code="order_confirmed",
                message="Замовлення eBay оплачено!",
                checkout_id=checkout_id,
                total_cents=summary.total_cents,
                currency=summary.currency or request.currency,
                url_path=path,
            )
        if verdict == "three_ds":
            return PayResponse(
                ok=False, code="three_ds_required",
                message="Потрібне підтвердження банку / 3DS у відкритому вікні браузера.",
                checkout_id=checkout_id,
                total_cents=summary.total_cents,
                currency=summary.currency or request.currency,
                url_path=path,
            )
        return PayResponse(
            ok=False, code="pay_clicked_unverified",
            message="Кнопку оплати натиснуто. Перевірте результат у відкритому вікні або в кабінеті eBay.",
            checkout_id=checkout_id,
            total_cents=summary.total_cents,
            currency=summary.currency or request.currency,
            url_path=path,
        )
    finally:
        lock.release()


async def ebay_login(agent, account_id: str, domain: str, email: str = "", password: str = ""):
    from checkout.mac_agent import (
        ProfileLaunchError,
        SessionCheckResponse,
        valid_account_id,
    )

    host = normalize_ebay_host(domain)
    if not valid_account_id(account_id):
        return SessionCheckResponse(ok=False, code="bad_account", message="Невірний account_id.")
    if not host:
        return SessionCheckResponse(ok=False, code="bad_domain", message="Невірний домен eBay.")

    key = f"{account_id}-{EBAY_PROFILE_DOMAIN}"
    lease = await agent.acquire_profile(account_id, EBAY_PROFILE_DOMAIN)
    if lease is None:
        return SessionCheckResponse(ok=False, code="profile_busy", message="Профіль зайнятий.")

    keep_open = False
    context = None
    try:
        async with lease:
            context = await agent._profile_context(key, account_id, EBAY_PROFILE_DOMAIN)
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(f"https://www.{host}/", wait_until="domcontentloaded", timeout=20_000)
            await _dismiss_ebay_cookies(page)
            if await _is_ebay_logged_in(page):
                return SessionCheckResponse(
                    ok=True,
                    code="ok",
                    message=f"eBay ({host}) вже залогінений!",
                    logged_in=True,
                    token_fresh=True,
                )

            await page.goto(f"https://signin.{host}/", wait_until="domcontentloaded", timeout=25_000)
            await _dismiss_ebay_cookies(page)
            if email and password:
                try:
                    uid, uid_sel = await _first_visible(
                        page,
                        ("input#userid", "input[name='userid']", "input[autocomplete='username']", "input[type='email']"),
                        timeout_ms=6_000,
                    )
                    if uid is not None:
                        print(f"[ebay:login] userid matched={uid_sel}", flush=True)
                        await uid.click()
                        await uid.fill(email)
                        cont, cont_sel = await _first_visible(
                            page,
                            (
                                "button#signin-continue-btn",
                                "#signin-continue-btn",
                                "button[name='signin-continue-btn']",
                                "button[type='submit']",
                            ),
                            timeout_ms=2_000,
                        )
                        if cont is not None:
                            print(f"[ebay:login] continue matched={cont_sel}", flush=True)
                            await cont.click()
                        else:
                            await uid.press("Enter")

                    pw, pw_sel = await _first_visible(
                        page,
                        (
                            "input#pass",
                            "input[name='pass']",
                            "input[type='password']",
                            "input[autocomplete='current-password']",
                        ),
                        timeout_ms=12_000,
                    )
                    if pw is not None:
                        print(f"[ebay:login] password matched={pw_sel}", flush=True)
                        await pw.click()
                        await pw.fill(password)
                        sgn, sgn_sel = await _first_visible(
                            page,
                            ("button#sgnBt", "#sgnBt", "button[name='sgnBt']", "button[type='submit']"),
                            timeout_ms=2_000,
                        )
                        if sgn is not None:
                            print(f"[ebay:login] submit matched={sgn_sel}", flush=True)
                            await sgn.click()
                        else:
                            await pw.press("Enter")
                        await page.wait_for_timeout(3_000)
                    else:
                        print(f"[ebay:login] password input not visible url={urlparse(page.url).path}", flush=True)
                except Exception as exc:
                    print(f"[ebay:login] form step error={type(exc).__name__}", flush=True)

            if await _is_ebay_logged_in(page):
                return SessionCheckResponse(
                    ok=True,
                    code="ok",
                    message=f"Вхід у eBay ({host}) виконано!",
                    logged_in=True,
                    token_fresh=True,
                )

            agent._hold(key, context)
            keep_open = True
            return SessionCheckResponse(
                ok=False,
                code="login_required",
                message=(
                    f"Вікно входу eBay ({host}) відкрито у Chrome на агенті. "
                    "Завершіть вхід (або капчу/2FA) у вікні Chrome і натисніть «Перевірити вхід»."
                ),
                logged_in=False,
                token_fresh=False,
            )
    except ProfileLaunchError as exc:
        return SessionCheckResponse(ok=False, code="browser_error", message=f"Помилка Chrome: {exc}")
    except Exception as exc:
        logger.exception("eBay login failed")
        return SessionCheckResponse(ok=False, code="browser_error", message=f"Помилка: {type(exc).__name__}")
    finally:
        if not keep_open and context is not None:
            await agent._close_ctx(context)
