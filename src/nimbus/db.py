"""Пул asyncpg и применение схемы (идемпотентные CREATE ... IF NOT EXISTS)."""
import json
from pathlib import Path

import asyncpg

SQL_DIR = Path(__file__).parent / "sql"


async def _init_conn(conn: asyncpg.Connection) -> None:
    # jsonb <-> dict прозрачно
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str, min_size: int = 1, max_size: int = 10) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, init=_init_conn, command_timeout=30)


async def apply_schema(pool: asyncpg.Pool, name: str) -> None:
    sql = (SQL_DIR / name).read_text(encoding="utf-8")
    async with pool.acquire() as conn:
        # Advisory lock: несколько процессов не применяют схему одновременно
        await conn.execute("SELECT pg_advisory_lock(727001)")
        try:
            await conn.execute(sql)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(727001)")
