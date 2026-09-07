from bs4 import BeautifulSoup

with open("response_body.html", encoding="utf-8") as f:
    html = f.read()

soup = BeautifulSoup(html, "html.parser")
elements = soup.select("[data-adid]")
print(f"Знайдено {len(elements)} елементів з data-adid\n")

if elements:
    first = elements[0]
    print("=== outerHTML першого елемента (обрізано до 3000 символів) ===")
    print(str(first)[:3000])
