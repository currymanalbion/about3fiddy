"""Shared helpers for the database tests. They run against a real, THROWAWAY PostgreSQL given in TEST_DATABASE_URL
(every test wipes it), e.g.  TEST_DATABASE_URL=postgresql://test@127.0.0.1:55432/bottest
Without it (or without asyncpg / discord.py) those tests are skipped. Never point it at the bot's real database."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

URL = os.getenv("TEST_DATABASE_URL", "")
try:
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None

SKIP = (not URL or asyncpg is None), "set TEST_DATABASE_URL to a throwaway PostgreSQL (and install asyncpg) to run"


async def fresh_pool():
    """A pool on an empty public schema with the bot's tables."""
    import ledger
    conn = await asyncpg.connect(URL)
    try:
        await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(URL, min_size=1, max_size=4)
    async with pool.acquire() as c:
        await ledger.ensure_schema(c)
    return pool


async def balances(pool):
    async with pool.acquire() as c:
        return {r["user_id"]: r["balance"] for r in await c.fetch("SELECT user_id, balance FROM balances")}


async def pending(pool):
    async with pool.acquire() as c:
        return {(r["user_id"], r["content"]): r["amount"] for r in await c.fetch("SELECT user_id, content, amount FROM balance_pending WHERE amount > 0")}
