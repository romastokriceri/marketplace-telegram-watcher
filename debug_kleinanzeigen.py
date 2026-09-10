"""
Дебаг-скрипт: чому Kleinanzeigen watches не постять.

НІЧОГО не пише в posted_items (dedupe.is_new() лише читає, claim не
викликається) і нічого не постить у Telegram — безпечно ганяти на проді
скільки завгодно разів.

Що робить:
  1. Бере всі АКТИВНІ watches з platform == "kleinanzeigen" (та сама
     get_active_watches, якою користується сам scheduler).
  2. Для кожного watch двічі викликає KleinanzeigenParser.fetch() з
     паузою між викликами (за замовчуванням 70с, трохи більше за
     KLEINANZEIGEN_POLL_SECONDS) — щоб побачити, чи взагалі МІНЯЄТЬСЯ
     набір item_id між циклами, чи сторінка видає той самий застиглий
     список.
  3. Для кожного item з обох фетчів звіряє dedupe.is_new() — скільки з
     них уже "застовбовані" в posted_items і чому.
  4. Перевіряє access.get_user(owner_chat_id) — чи не деактивований
     власник watch (тоді пости тихо скіпаються в _owner_can_receive).
  5. Друкує все людською мовою: якщо два фетчі дали ІДЕНТИЧНИЙ набір
     item_id І dedupe каже "не нові" — це означає, що на сайті просто
     нема нових оголошень (не баг). Якщо набори РІЗНІ, а dedupe все
     одно каже "не нові" для нових id — ось тут реальна проблема.

Запуск (з кореня проєкту, у тому ж venv, де стоять всі залежності):
    python debug_kleinanzeigen.py
    python debug_kleinanzeigen.py --interval 90 --rounds 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("debug_kleinanzeigen")

try:
    import access
    from config import load_config
    from db import get_active_watches
    from dedupe import Dedupe
    from kleinanzeigen_parser import KleinanzeigenParser
except ImportError as exc:
    print(
        f"Не вдалось імпортувати модулі проєкту ({exc}). "
        "Запускай скрипт з кореня репозиторію (там, де лежать config.py/db.py/"
        "dedupe.py/kleinanzeigen_parser.py/access.py), у venv з requirements.txt.",
        file=sys.stderr,
    )
    raise


def _fmt_item(item) -> str:
    return f"{item.item_id} | {item.price:.2f}{item.currency} | {item.title[:60]!r}"


async def _fetch_once(parser: KleinanzeigenParser, params: dict):
    try:
        return await parser.fetch(**params)
    except Exception:
        logger.exception("parser.fetch(**%r) впав з винятком", params)
        return []


async def check_watch(watch, parser: KleinanzeigenParser, dedupe: Dedupe, config, interval: float, rounds: int) -> None:
    params = json.loads(watch.params_json or "{}")
    print("\n" + "=" * 90)
    print(f"Watch #{watch.id}  owner_chat_id={watch.owner_chat_id}  tag={watch.tag!r}")
    print(f"params: {params}")

    # 1. Чи не деактивований власник (тихий скіп у _owner_can_receive)
    user = access.get_user(watch.owner_chat_id, config.access_db_path)
    if user is None:
        print(f"⚠️  access.get_user({watch.owner_chat_id}) -> None (юзера взагалі нема в access.db)")
    elif not user.active:
        print(f"🔴 ВЛАСНИК ДЕАКТИВОВАНИЙ (active=False) — саме тому пости скіпаються в _owner_can_receive!")
    else:
        print(f"✅ owner active=True, role={user.role}")

    snapshots: list[set[str]] = []
    all_items_by_id: dict[str, object] = {}

    for round_no in range(1, rounds + 1):
        items = await _fetch_once(parser, params)
        ids = {it.item_id for it in items}
        snapshots.append(ids)
        for it in items:
            all_items_by_id[it.item_id] = it

        print(f"\n--- Round {round_no}/{rounds}: fetch() повернув {len(items)} items ---")
        for it in items[:25]:
            new = await dedupe.is_new(it)
            mark = "🆕 NEW (dedupe.is_new=True)" if new else "· вже в posted_items"
            print(f"  {mark:30s} {_fmt_item(it)}")
        if len(items) > 25:
            print(f"  ... ще {len(items) - 25} items (не друкую, щоб не засмічувати вивід)")

        if round_no < rounds:
            print(f"(чекаю {interval:.0f}с до наступного round...)")
            await asyncio.sleep(interval)

    # Порівняння снапшотів між раундами
    if len(snapshots) >= 2:
        print("\n--- Порівняння наборів item_id між раундами ---")
        for i in range(1, len(snapshots)):
            added = snapshots[i] - snapshots[i - 1]
            removed = snapshots[i - 1] - snapshots[i]
            if not added and not removed:
                print(f"  Round {i} -> {i+1}: набір ІДЕНТИЧНИЙ ({len(snapshots[i])} items) — сторінка не змінилась.")
            else:
                print(
                    f"  Round {i} -> {i+1}: +{len(added)} нових id, -{len(removed)} зниклих "
                    f"(з {len(snapshots[i-1])} -> {len(snapshots[i])})"
                )
                for aid in list(added)[:10]:
                    print(f"      + {_fmt_item(all_items_by_id[aid])}")

    new_count = sum(1 for iid in all_items_by_id if await dedupe.is_new(all_items_by_id[iid]))
    total = len(all_items_by_id)
    print(f"\nПідсумок по watch #{watch.id}: унікальних item_id за всі раунди = {total}, з них 'нових' за dedupe = {new_count}")
    if total > 0 and new_count == 0:
        # усі снапшоти однакові за складом і жоден не new -> реально немає нового товару
        if len(set(map(frozenset, snapshots))) == 1:
            print("=> ВИСНОВОК: набір оголошень стабільний і всі вже запощені раніше — на сайті просто немає нового товару. Це НЕ баг.")
        else:
            print("=> ВИСНОВОК: набір оголошень МІНЯЄТЬСЯ між раундами, але dedupe все одно каже 'не нове' для всіх — ось це вже підозріло, дивись item_id уважно (можливо колізія/стабільно неправильний id).")


async def main() -> None:
    parser_args = argparse.ArgumentParser(description=__doc__)
    parser_args.add_argument("--interval", type=float, default=70.0, help="Пауза між раундами fetch(), секунди (default 70)")
    parser_args.add_argument("--rounds", type=int, default=2, help="Скільки разів фетчити кожен watch (default 2)")
    args = parser_args.parse_args()

    config = load_config()
    watches = await get_active_watches(config.db_path)
    ka_watches = [w for w in watches if w.platform == "kleinanzeigen"]

    print(f"Активних kleinanzeigen watches: {len(ka_watches)} (з {len(watches)} усіх активних watches)")
    if not ka_watches:
        print("Немає жодного активного kleinanzeigen watch — перевір /list в боті, чи watch справді active=1 в watches.db.")
        return

    parser = KleinanzeigenParser()
    dedupe = Dedupe(db_path=config.dedupe_db_path)
    await dedupe.init_db()

    for watch in ka_watches:
        await check_watch(watch, parser, dedupe, config, args.interval, args.rounds)


if __name__ == "__main__":
    asyncio.run(main())
