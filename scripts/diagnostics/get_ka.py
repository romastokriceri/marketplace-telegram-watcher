import asyncio
import json

from kleinanzeigen_parser import KleinanzeigenParser
from bs4 import BeautifulSoup


def _extract_json_ld_image(soup: BeautifulSoup) -> str | None:
    """Третій фолбек з _extract_image_url (parser.py) — не перевірявся в
    оригінальному скрипті. Найімовірніший кандидат, якщо перші два (og:image
    і .galleryimage-element) обидва зараз повертають None після зміни
    розмітки Kleinanzeigen."""
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        if not script.string:
            continue
        try:
            data = json.loads(script.string)
        except (json.JSONDecodeError, TypeError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for entry in candidates:
            image = entry.get("image") if isinstance(entry, dict) else None
            if isinstance(image, str):
                return image
            if isinstance(image, list) and image:
                return image[0]
    return None


async def main() -> None:
    p = KleinanzeigenParser()
    try:
        items = await p.fetch(keywords=["fahrrad"])
        print("count:", len(items))
        if not items:
            return

        item = items[0]
        print("list image_url:", item.image_url)

        # p.client — назва не підтверджена (клас парсера не переглядався);
        # якщо впаде з AttributeError, найімовірніша альтернатива — p._client
        client = getattr(p, "client", None) or getattr(p, "_client", None)
        if client is None:
            print("Не знайшов http-клієнт на парсері (ні .client, ні ._client) — "
                  "звір з полями KleinanzeigenParser.__init__ вручну.")
            return

        resp = await client.get(item.url)
        soup = BeautifulSoup(resp.text, "html.parser")

        og = soup.find("meta", attrs={"property": "og:image"})
        print("og:image:", og.get("content") if og else None)

        gallery = soup.select("div.galleryimage-element img")
        for g in gallery[:5]:
            print("gallery img:", g.get("src") or g.get("data-src"))

        print("json-ld image:", _extract_json_ld_image(soup))
    finally:
        aclose = getattr(p, "aclose", None)
        if aclose is not None:
            await aclose()


if __name__ == "__main__":
    asyncio.run(main())