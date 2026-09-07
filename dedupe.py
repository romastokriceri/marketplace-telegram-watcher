import aiosqlite

from base import Item


class Dedupe:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def _connect(self):
        # timeout: чекати на звільнення блокування замість миттєвого
        # "database is locked" при паралельних watch-циклах
        return aiosqlite.connect(self.db_path, timeout=10)

    async def _configure(self, conn: aiosqlite.Connection) -> None:
        # WAL дозволяє одночасні читання під час запису — усуває
        # більшість конфліктів блокування між паралельними _watch_loop
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=10000")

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
        """Залишено для сумісності (напр. якщо десь ще викликається окремо),
        але для реального постингу використовуй try_claim() — is_new сама
        по собі схильна до check-then-act гонки між паралельними циклами."""
        async with self._connect() as conn:
            await self._configure(conn)
            cursor = await conn.execute(
                "SELECT 1 FROM posted_items WHERE platform = ? AND item_id = ?",
                (item.platform, item.item_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return row is None

    async def try_claim(self, item: Item) -> bool:
        """Атомарно 'застовбовує' item як posted, спираючись на
        PRIMARY KEY (platform, item_id). Повертає True лише якщо це
        справді перший claim (INSERT відбувся) — тоді можна постити.
        Повертає False, якщо інший паралельний watch-цикл вже застовбив
        цей item раніше — навіть на мілісекунди. Це замінює окрему пару
        is_new() + mark_posted(), між якими був часовий проміжок
        (мережевий запит до Telegram), що й спричиняло дублі постів."""
        async with self._connect() as conn:
            await self._configure(conn)
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO posted_items (platform, item_id) VALUES (?, ?)",
                (item.platform, item.item_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def unclaim(self, item: Item) -> None:
        """Відкатує claim, якщо постинг у Telegram все ж не вдався (напр.
        всі owner'и watch group виявились неактивні) — щоб item спробували
        запостити знову наступного циклу, а не втратили назавжди."""
        async with self._connect() as conn:
            await self._configure(conn)
            await conn.execute(
                "DELETE FROM posted_items WHERE platform = ? AND item_id = ?",
                (item.platform, item.item_id),
            )
            await conn.commit()

    async def mark_posted(self, item: Item) -> None:
        """Залишено для сумісності зі старим кодом — еквівалентно
        try_claim(), але без повернення результату гонки."""
        await self.try_claim(item)