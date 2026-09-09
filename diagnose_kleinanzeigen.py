"""
Діагностика: чому Price: 0.00 EUR і немає опису для Kleinanzeigen-товарів.

Запускати ЛОКАЛЬНО (не звідси — kleinanzeigen.de не в мережевому
allowlist цього середовища). Скрипт:
  1. Тягне сторінку пошуку і показує РЕАЛЬНИЙ HTML навколо ціни в картці
     оголошення (щоб перевірити, чи актуальний ще
     .aditem-main--middle--price-shipping--price / .price).
  2. Заходить на сторінку конкретного оголошення і шукає опис кількома
     типовими кандидатами (щоб визначити, який селектор реально працює
     зараз, за зразком того, як get_ka.py вже робить для og:image/gallery/
     json-ld для фото).

Не змінює kleinanzeigen_parser.py — лише друкує знахідки в консоль.
Скинь мені повний вивід (stdout), і я вже поправлю реальні селектори.
"""

import asyncio
import sys

from bs4 import BeautifulSoup

from kleinanzeigen_parser import KleinanzeigenParser, HEADERS
import httpx

# Windows-консоль (і особливо `> file.txt` редирект) за замовчуванням
# використовує cp1252, який не вміє кирилицю — саме тому попередній запуск
# впав з UnicodeEncodeError на першому ж кириличному print(). UTF-8 тут
# примусово, незалежно від локалі системи чи типу редиректу.
if sys.stdout.encoding is None or sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


async def main() -> None:
    p = KleinanzeigenParser()
    try:
        items = await p.fetch(keywords=["fahrrad"])
        print("count:", len(items))
        if not items:
            print("Немає жодного оголошення — спершу перевір, що пошук взагалі щось знаходить.")
            return

        # ---- 1. Ціна на сторінці ПОШУКУ (там, де зараз .price/.aditem-main--*) ----
        search_url = "https://www.kleinanzeigen.de/s-fahrrad/k0"
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=25) as client:
            resp = await client.get(search_url)
        soup = BeautifulSoup(resp.text, "html.parser")

        el = soup.select_one("article.aditem, li.aditem, [data-adid]")
        if el is None:
            print("Жодного article.aditem / [data-adid] не знайдено на сторінці пошуку — "
                  "проблема ширша, ніж тільки ціна (селектори картки взагалі не збігаються).")
        else:
            print("\n--- HTML однієї картки оголошення (для пошуку реального класу ціни) ---")
            print(el.prettify()[:3000])

            print("\n--- Кандидати на ціну всередині картки (усе, де є цифри й € або схоже) ---")
            for tag in el.find_all(True):
                text = tag.get_text(strip=True)
                if text and any(ch.isdigit() for ch in text) and len(text) < 40:
                    classes = tag.get("class")
                    print(f"<{tag.name} class={classes}> -> {text!r}")

        # ---- 2. Опис на сторінці ОГОЛОШЕННЯ ----
        item = items[0]
        print(f"\n--- Заходжу на сторінку оголошення: {item.url}")
        async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=25) as client:
            resp = await client.get(item.url)
        soup = BeautifulSoup(resp.text, "html.parser")

        candidates = {
            "#viewad-description-text": soup.select_one("#viewad-description-text"),
            ".articleContent (description)": soup.select_one(".articleContent"),
            "[data-testid='description']": soup.select_one("[data-testid='description']"),
            "meta[name=description]": soup.find("meta", attrs={"name": "description"}),
            "meta[property=og:description]": soup.find("meta", attrs={"property": "og:description"}),
        }
        print("\n--- Кандидати на опис оголошення ---")
        for label, node in candidates.items():
            if node is None:
                print(f"{label}: не знайдено")
            elif node.name == "meta":
                print(f"{label}: {node.get('content', '')[:200]!r}")
            else:
                print(f"{label}: {node.get_text(' ', strip=True)[:200]!r}")

        print("\n--- Ціна на самій сторінці оголошення (може відрізнятись від картки в пошуку) ---")
        price_candidates = {
            "#viewad-price": soup.select_one("#viewad-price"),
            ".boxedarticle--price": soup.select_one(".boxedarticle--price"),
            "[data-testid='price']": soup.select_one("[data-testid='price']"),
        }
        for label, node in price_candidates.items():
            print(f"{label}: {node.get_text(strip=True) if node else 'не знайдено'!r}")

    finally:
        aclose = getattr(p, "aclose", None)
        if aclose is not None:
            await aclose()


if __name__ == "__main__":
    asyncio.run(main())
