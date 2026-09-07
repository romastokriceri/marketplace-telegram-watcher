"""
Діагностика блокування Kleinanzeigen. Запускати ЛОКАЛЬНО (там, де крутиться
бот) — це середовище не має мережевого доступу до kleinanzeigen.de.

Що робить:
1. Прогріває сесію заходом на головну (як у поточному парсері).
2. Робить реальний пошуковий запит (підставте свій search_url нижче).
3. Зберігає ПОВНЕ тіло відповіді у файл + друкує статус і заголовки.

Після запуску відкрийте response_body.html у браузері (просто подвійний клік
по файлу) і подивіться, що там: капча/"Ласкаво просимо, підтвердіть, що ви
не робот", звичайна сторінка з оголошеннями, чи щось третє.
"""

import httpx

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "DNT": "1",
}

# Підставте реальний search URL з вашого watch (той, що зараз віддає 403 /
# 0 ads) — беріть прямо з логів чи з БД watches.
SEARCH_URL = "https://www.kleinanzeigen.de/s-suche/k0"


def main() -> None:
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as client:
        print("=== Крок 1: warmup (головна сторінка) ===")
        warmup = client.get("https://www.kleinanzeigen.de/")
        print("Status:", warmup.status_code)
        print("Set-Cookie:", warmup.headers.get("set-cookie", "(немає)"))
        print("Server:", warmup.headers.get("server", "(немає)"))
        print()

        print("=== Крок 2: реальний пошуковий запит ===")
        response = client.get(SEARCH_URL)
        print("Status:", response.status_code)
        print("Content-Length:", len(response.text))
        print("Усі заголовки відповіді:")
        for key, value in response.headers.items():
            print(f"  {key}: {value}")
        print()

        with open("response_body.html", "w", encoding="utf-8") as f:
            f.write(response.text)
        print("Повне тіло відповіді збережено у response_body.html")

        lowered = response.text.lower()
        print()
        print("=== Автовизначення типу сторінки ===")
        if "captcha" in lowered or "hcaptcha" in lowered or "recaptcha" in lowered:
            print("-> Схоже на CAPTCHA-виклик")
        elif "sind sie ein mensch" in lowered or "bot" in lowered and "verification" in lowered:
            print("-> Схоже на бот-верифікацію / JS challenge")
        elif "aditem" in lowered or "data-adid" in lowered:
            print("-> Схоже на нормальну сторінку з оголошеннями (парсер мав би знайти ads!)")
        else:
            print("-> Незрозуміло автоматично — дивіться response_body.html вручну")


if __name__ == "__main__":
    main()
