"""Інтерактивна/CLI перевірка живих селекторів Vinted (каталог → пост → продавець).

Запуск:
    python check_vinted_selectors.py --domain de --query nike --limit 2
    python check_vinted_selectors.py --domain de --query "my little pony" --playwright
"""

from __future__ import annotations

import argparse
import sys

from seller_filters import seller_filter_reason, should_skip_seller
import vinted_dom_selectors as dom_sel
from vinted_parser import VintedParser


def run_check(
    *,
    domain: str = "de",
    query: str = "nike",
    limit: int = 2,
    use_playwright: bool = False,
) -> int:
    parser = VintedParser()
    keywords = [w for w in query.split() if w.strip()] or ["nike"]
    host = parser._host_for(domain)

    print(f"=== 1. Відкриваємо каталог Vinted ({host}, query={keywords}, playwright={use_playwright}) ===")
    catalog_html = parser.fetch_catalog_html_for_diagnostics_sync(
        domain=domain, keywords=keywords, use_playwright=use_playwright
    )
    if not catalog_html:
        print("FAIL: Не вдалося отримати HTML каталогу (перевір проксі/Datadome або спробуй --playwright).")
        return 1

    cat_rows = dom_sel.verify_catalog_html_selectors(catalog_html)
    for row in cat_rows:
        status = "OK" if row.ok else "FAIL"
        print(f"  [{status}] {row.field:<16} selector={row.matched_selector} value={row.sample_value!r}")

    parsed_items = parser.parse_catalog_html(catalog_html, host=host, domain=domain)
    if not parsed_items:
        parsed_items = parser.extract_embedded_catalog_items(catalog_html)
    if not parsed_items:
        print("FAIL: Каталог відкрився, але жоден лот не розпарсився.")
        return 1

    print(f"\nЗнайдено лотів у каталозі: {len(parsed_items)}. Перевіряємо перші {min(limit, len(parsed_items))} поста:\n")

    item_htmls: list[str] = []
    any_fail = any(not r.ok for r in cat_rows)

    for raw in parsed_items[: max(1, limit)]:
        url = str(raw.get("url") or "")
        if url.startswith("/"):
            url = f"https://www.{host}{url}"
        print(f"=== 2. Відкриваємо пост: {url} ===")
        item_html = parser.fetch_item_html_for_diagnostics_sync(
            url, domain=domain, use_playwright=use_playwright
        )
        if not item_html:
            print("  FAIL: Не вдалося завантажити HTML сторінки поста.")
            any_fail = True
            continue
        item_htmls.append(item_html)

        rows = dom_sel.verify_item_seller_html_selectors(item_html)
        for row in rows:
            status = "OK" if row.ok else "FAIL"
            if not row.ok:
                any_fail = True
            print(f"  [{status}] {row.field:<26} selector={row.matched_selector} value={row.sample_value!r}")

        patch = parser._enrichment_from_item_html(item_html)
        user_meta = patch.get("user") or {}
        reason = seller_filter_reason("vinted", user_meta)
        skipped = should_skip_seller("vinted", user_meta)
        print(
            f"  Витягнуті метадані: published_ts={patch.get('created_at_ts')} | "
            f"seller={user_meta} | filter_skip={skipped} ({reason or 'PASS'})"
        )

    if item_htmls and any_fail:
        print("\n=== 3. Спроба автодіагностики зламаних селекторів ===")
        for field_name in (
            "item_seller_link",
            "item_seller_username",
            "item_seller_rating",
            "item_seller_feedback_count",
        ):
            fails = [h for h in item_htmls if dom_sel.extract_seller_field(h, field_name) is None]
            if len(fails) == len(item_htmls):
                diag = dom_sel.diagnose_item_seller_selector(field_name, fails)
                print(
                    f"  {field_name}: candidate={diag.new_selector!r}, samples={diag.sample_values}"
                )

    return 0 if not any_fail else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live check of Vinted catalog & item seller selectors")
    ap.add_argument("--domain", default="de", help="Vinted domain code (de, fr, uk, pl, es, it, us)")
    ap.add_argument("--query", default="nike", help="Search query")
    ap.add_argument("--limit", type=int, default=2, help="How many item pages to inspect")
    ap.add_argument("--playwright", action="store_true", help="Use Playwright browser instead of curl_cffi")
    args = ap.parse_args(argv)
    return run_check(
        domain=args.domain,
        query=args.query,
        limit=args.limit,
        use_playwright=args.playwright,
    )


if __name__ == "__main__":
    sys.exit(main())
