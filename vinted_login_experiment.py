"""
Ізольований експеримент: чи можна залогінитись у Vinted через Playwright і
повторно використати сесію без нового логіну.

Це НЕ частина бота. Запускається вручну, окремо. Нічого з цього файлу не
підключається до run.py / scheduler.py / telegram_bot.py — це лише перевірка
технічної здійсненності Кроку 2, перш ніж будувати щось постійне.

Встановлення (одноразово):
    pip install playwright
    playwright install chromium

Використання:
    python vinted_login_experiment.py login
        Відкриває ВИДИМИЙ (headless=False) браузер на Vinted. Ви ВРУЧНУ
        вводите логін/пароль і проходите будь-яку капчу/2FA самі — скрипт
        нічого не автоматизує на цьому етапі, лише чекає. Щойно з'явиться
        ознака залогіненого стану, зберігає storage_state (cookies +
        localStorage) у vinted_session.json.

    python vinted_login_experiment.py check
        Відкриває НОВИЙ browser context, завантажуючи vinted_session.json,
        і перевіряє, чи акаунт досі виглядає залогіненим — БЕЗ нового
        ручного входу. Відповідь тут і є практичним результатом
        експерименту: чи можна взагалі "тримати" сесію, чи Vinted гасить
        її майже одразу.

⚠️ vinted_session.json — де-факто ключ до вашого акаунту в plaintext.
НЕ комітьте цей файл, тримайте поза репозиторієм (додайте в .gitignore).
Для реальної інтеграції в бот його треба буде шифрувати (Fernet) — так
само, як зараз зроблено для access_token/refresh_token в accounts_db.py.
Для ЦЬОГО експерименту шифрування навмисно пропущено, щоб спростити
діагностику неполадок.

⚠️ LOGGED_IN_SELECTOR нижче — здогад, який елемент з'являється в хедері
лише для залогіненого юзера. Це найкрихкіша частина скрипта: перевірте
його вручну в DevTools (Elements/Inspector) на вашому акаунті і поправте
рядок нижче ДО запуску — інакше `login` провисить усі 5 хвилин і завершиться
з фолбеком.
"""

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

# Поміняйте на свій регіон за потреби: vinted.fr, vinted.co.uk, vinted.com...
DOMAIN = "vinted.de"

SESSION_FILE = Path("vinted_session.json")

# Здогад за замовчуванням — ОБОВ'ЯЗКОВО звірте з реальною розміткою у
# DevTools вашого акаунту перш ніж покладатись на цей скрипт.
LOGGED_IN_SELECTOR = "[data-testid='header--user-menu']"

LOGIN_WAIT_TIMEOUT_MS = 5 * 60 * 1000  # 5 хв на ручний логін
CHECK_TIMEOUT_MS = 15 * 1000


async def do_login() -> None:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        await page.goto(f"https://www.{DOMAIN}/", wait_until="domcontentloaded")

        print(
            "Браузер відкрито. Залогіньтесь ВРУЧНУ (кнопка входу у хедері), "
            "пройдіть капчу/2FA, якщо з'явиться. Скрипт сам продовжить, "
            "щойно побачить ознаку залогіненого стану "
            f"({LOGGED_IN_SELECTOR!r}), максимум {LOGIN_WAIT_TIMEOUT_MS // 60000} хв."
        )

        try:
            await page.wait_for_selector(
                LOGGED_IN_SELECTOR, timeout=LOGIN_WAIT_TIMEOUT_MS
            )
        except Exception:
            print(
                "Не дочекався ознаки логіну. Або селектор застарів "
                f"({LOGGED_IN_SELECTOR!r}), або логін не завершився. "
                "Перевірте вручну в DevTools і поправте LOGGED_IN_SELECTOR "
                "у цьому файлі."
            )
            await browser.close()
            return

        state = await context.storage_state()
        SESSION_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
        print(f"Залогінено. Сесію збережено у {SESSION_FILE.resolve()}")

        await browser.close()


async def do_check() -> None:
    if not SESSION_FILE.exists():
        print(f"{SESSION_FILE} не знайдено — спершу запустіть: "
              "python vinted_login_experiment.py login")
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context(storage_state=str(SESSION_FILE))
        page = await context.new_page()
        await page.goto(f"https://www.{DOMAIN}/", wait_until="domcontentloaded")

        try:
            await page.wait_for_selector(LOGGED_IN_SELECTOR, timeout=CHECK_TIMEOUT_MS)
            print(
                "✅ Сесія досі активна — залогінений стан підтверджено "
                "БЕЗ нового ручного входу."
            )
        except Exception:
            print(
                "❌ Сесія НЕ активна (або селектор застарів). Це і є "
                "відповідь на головне питання експерименту: якщо це "
                "стається стабільно і скоро після логіну, Крок 2 "
                "вимагатиме частих ручних ре-логінів і варто зупинитись "
                "на Кроці 1."
            )

        await asyncio.sleep(3)  # дати час подивитись у видимому браузері
        await browser.close()


async def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in {"login", "check"}:
        print("Використання: python vinted_login_experiment.py [login|check]")
        return
    if sys.argv[1] == "login":
        await do_login()
    else:
        await do_check()


if __name__ == "__main__":
    asyncio.run(main())
