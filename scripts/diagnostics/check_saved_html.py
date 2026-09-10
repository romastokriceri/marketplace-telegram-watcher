from bs4 import BeautifulSoup

with open("response_body.html", encoding="utf-8") as f:
    html = f.read()

print("Розмір файлу:", len(html), "символів")
print("Входжень 'aditem':", html.count("aditem"))
print("Входжень 'data-adid':", html.count("data-adid"))
print("Входжень 'captcha'/'recaptcha':", html.lower().count("captcha"))
print()

soup = BeautifulSoup(html, "html.parser")
elements = soup.select("article.aditem, li.aditem")
if not elements:
    elements = soup.select("[data-adid]")
print("Скільки елементів знаходять поточні селектори парсера:", len(elements))

if elements:
    print()
    print("Приклад першого знайденого оголошення:")
    first = elements[0]
    title_el = first.select_one(".ellipsis, .aditem-main--middle--headline, h2 a")
    print("  Заголовок:", title_el.get_text(strip=True) if title_el else "(не знайдено)")
