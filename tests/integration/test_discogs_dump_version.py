"""Real-engine proof for `dump_version` on the Discogs entity tables (gm-database-schema-af5t)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.postgres import _execute_schema_statements_bounded, _schema_statements


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]

_TABLES = ("artists", "labels", "masters", "releases")
# attnum is included so a dropped and re-added column would show up as a change.
_COLUMNS = """
    SELECT c.relname, a.attnum, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, a.atthasdef
    FROM pg_catalog.pg_attribute a
    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname IN ('artists', 'labels', 'masters', 'releases')
      AND a.attname = 'dump_version' AND NOT a.attisdropped
    ORDER BY c.relname
"""


async def _connect(dbname: str) -> psycopg.AsyncConnection[Any]:
    return await psycopg.AsyncConnection.connect(**{**initializer._postgres_connection_params(), "dbname": dbname}, autocommit=True)


async def _run(dbname: str, statements: list[tuple[str, Any]]) -> None:
    """Run statements the way the initializer does: under a lock timeout, skipping no-ops."""
    async with await _connect(dbname) as conn, conn.cursor() as cursor:
        await cursor.execute("SET lock_timeout = '2s'")
        _success, failures = await _execute_schema_statements_bounded(cursor, statements, lock_timeout_ms=2000, attempts=1, retry_pause_s=0)
        assert failures == 0


async def _rows(conn: psycopg.AsyncConnection[Any], query: str) -> list[tuple[Any, ...]]:
    return await (await conn.execute(query)).fetchall()


@pytest_asyncio.fixture
async def dbname() -> AsyncIterator[str]:
    name = f"discogs_dump_version_{uuid4().hex[:12]}"
    async with await _connect("postgres") as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        async with await _connect("postgres") as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def _assert_nullable_text(columns: list[tuple[Any, ...]]) -> None:
    assert [(table, kind, notnull, default) for table, _attnum, kind, notnull, default in columns] == [
        (table, "text", False, False) for table in _TABLES
    ]


async def test_an_empty_database_gets_the_column(dbname: str) -> None:
    await _run(dbname, list(_schema_statements()))
    async with await _connect(dbname) as conn:
        _assert_nullable_text(await _rows(conn, _COLUMNS))


async def test_a_populated_database_gains_the_column_without_backfill_and_a_rerun_changes_nothing(dbname: str) -> None:
    await _run(dbname, list(_schema_statements()))
    async with await _connect(dbname) as conn:
        # The shape before this column existed, with a row already in each table.
        for table in _TABLES:
            relation = sql.Identifier(table)
            await conn.execute(sql.SQL("ALTER TABLE {} DROP COLUMN dump_version").format(relation))
            await conn.execute(sql.SQL("INSERT INTO {} (data_id, hash, data) VALUES ('1', 'before', '{{}}')").format(relation))

        await _run(dbname, list(_schema_statements()))
        upgraded = await _rows(conn, _COLUMNS)
        _assert_nullable_text(upgraded)
        for table in _TABLES:
            query = sql.SQL("SELECT data_id, dump_version FROM {}").format(sql.Identifier(table))
            assert await (await conn.execute(query)).fetchall() == [("1", None)]

        await _run(dbname, list(_schema_statements()))
        assert await _rows(conn, _COLUMNS) == upgraded

        # A reader holds ACCESS SHARE on all four tables: a column statement that was sent would time out.
        added = [(name, statement) for name, statement in _schema_statements() if name.endswith(" add dump_version column")]
        assert len(added) == len(_TABLES)
        async with await _connect(dbname) as reader, reader.transaction():
            for table in _TABLES:
                await reader.execute(sql.SQL("SELECT 1 FROM {}").format(sql.Identifier(table)))
            await _run(dbname, added)
