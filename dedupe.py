import aiosqlite

from base import Item


class Dedupe:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def init_db(self) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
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
        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM posted_items WHERE platform = ? AND item_id = ?",
                (item.platform, item.item_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return row is None

    async def mark_posted(self, item: Item) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO posted_items (platform, item_id) VALUES (?, ?)",
                (item.platform, item.item_id),
            )
            await conn.commit()
