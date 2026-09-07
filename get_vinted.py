import asyncio, json
from vinted_parser import VintedParser

async def main():
    p = VintedParser()
    p._bootstrap_session("de", force=True)
    session = p._get_session("de")
    params = p._params(["nike"])
    resp = session.get("https://www.vinted.de/api/v2/catalog/items", params=params, timeout=20)
    data = resp.json()
    items = data.get("items", [])
    print("status:", resp.status_code, "count:", len(items))
    if items:
        print(json.dumps(items[0].get("photo"), indent=2, ensure_ascii=False))
    await p.aclose()

asyncio.run(main())
