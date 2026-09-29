import asyncio
import logging
import sqlite3

import aiosqlite

from base import Item

logger = logging.getLogger(__name__)

_BUSY_TIMEOUT_MS = 30_000
_CONNECT_TIMEOUT_S = 30.0
_MAX_WRITE_ATTEMPTS = 6


def _is_locked(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class Dedupe:
    def __init__(self, db_path: str):
        self.db_path = db_path
        # Один процес — серіалізація записів прибирає більшість WAL-конфліктів
        # між паралельними watch-групами (startup seed × N доменів).
        self._write_lock = asyncio.Lock()

    def _connect(self):
        return aiosqlite.connect(self.db_path, timeout=_CONNECT_TIMEOUT_S)

    async def _configure(self, conn: aiosqlite.Connection) -> None:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")

    async def init_db(self) -> None:
        async with self._connect() as conn:
            await self._configure(conn)
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS posted_items (
                    platform TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    posted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (platform, item_id)
                )
                """
            )
            await conn.commit()

    async def is_new(self, item: Item) -> bool:
        """Залишено для сумісності. Для постингу краще try_claim()."""
        for attempt in range(_MAX_WRITE_ATTEMPTS):
            try:
                async with self._connect() as conn:
                    await self._configure(conn)
                    cursor = await conn.execute(
                        "SELECT 1 FROM posted_items WHERE platform = ? AND item_id = ?",
                        (item.platform, item.item_id),
                    )
                    row = await cursor.fetchone()
                    await cursor.close()
                    return row is None
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
                if _is_locked(exc) and attempt < _MAX_WRITE_ATTEMPTS - 1:
                    await asyncio.sleep(0.05 * (2**attempt))
                    continue
                raise
        return True

    async def try_claim(self, item: Item) -> bool:
        """Атомарно застовбує item. True = перший claim (можна постити)."""
        async with self._write_lock:
            return await self._try_claim_unlocked(item)

    async def _try_claim_unlocked(self, item: Item) -> bool:
        for attempt in range(_MAX_WRITE_ATTEMPTS):
            try:
                async with self._connect() as conn:
                    await self._configure(conn)
                    await conn.execute("BEGIN IMMEDIATE")
                    cursor = await conn.execute(
                        "INSERT OR IGNORE INTO posted_items (platform, item_id) "
                        "VALUES (?, ?)",
                        (item.platform, item.item_id),
                    )
                    await conn.commit()
                    return cursor.rowcount > 0
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
                if _is_locked(exc) and attempt < _MAX_WRITE_ATTEMPTS - 1:
                    delay = 0.05 * (2**attempt)
                    logger.warning(
                        "dedupe locked on claim %s:%s (attempt %s/%s), retry in %.2fs",
                        item.platform,
                        item.item_id,
                        attempt + 1,
                        _MAX_WRITE_ATTEMPTS,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
        return False

    async def unclaim(self, item: Item) -> None:
        async with self._write_lock:
            for attempt in range(_MAX_WRITE_ATTEMPTS):
                try:
                    async with self._connect() as conn:
                        await self._configure(conn)
                        await conn.execute("BEGIN IMMEDIATE")
                        await conn.execute(
                            "DELETE FROM posted_items WHERE platform = ? AND item_id = ?",
                            (item.platform, item.item_id),
                        )
                        await conn.commit()
                        return
                except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
                    if _is_locked(exc) and attempt < _MAX_WRITE_ATTEMPTS - 1:
                        await asyncio.sleep(0.05 * (2**attempt))
                        continue
                    raise

    async def mark_posted(self, item: Item) -> None:
        await self.try_claim(item)

    async def mark_posted_many(self, items: list[Item]) -> int:
        """Батч INSERT OR IGNORE для startup/morning/reseed seed."""
        if not items:
            return 0
        rows = [(it.platform, it.item_id) for it in items if it.item_id]
        if not rows:
            return 0
        async with self._write_lock:
            for attempt in range(_MAX_WRITE_ATTEMPTS):
                try:
                    async with self._connect() as conn:
                        await self._configure(conn)
                        await conn.execute("BEGIN IMMEDIATE")
                        await conn.executemany(
                            "INSERT OR IGNORE INTO posted_items (platform, item_id) "
                            "VALUES (?, ?)",
                            rows,
                        )
                        await conn.commit()
                        return len(rows)
                except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
                    if _is_locked(exc) and attempt < _MAX_WRITE_ATTEMPTS - 1:
                        delay = 0.05 * (2**attempt)
                        logger.warning(
                            "dedupe locked on batch mark (%d rows, attempt %s/%s), "
                            "retry in %.2fs",
                            len(rows),
                            attempt + 1,
                            _MAX_WRITE_ATTEMPTS,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise
        return 0
