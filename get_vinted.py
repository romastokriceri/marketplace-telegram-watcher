import asyncio

from vinted_parser import VintedParser


async def main():
    p = VintedParser()
    items = await p.fetch(keywords=["nike"], domain="de")
    print("count:", len(items))
    for item in items[:5]:
        print(f"- {item.item_id} | {item.price} {item.currency} | {item.title[:60]}")
        print(f"  {item.url}")
    await p.aclose()


asyncio.run(main())
