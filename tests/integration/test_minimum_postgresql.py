"""The supported minimum: the schema applies twice to a server without pgvector and matches its declaration.

`scripts/test-minimum-postgres.sh` starts the digest-pinned official PostgreSQL 18 Alpine image, which has
no pgvector, and runs only this file. The PostgreSQL 19 tier with pgvector does not run it (`minimum_engine`).
The test asserts the server's major version against `POSTGRES_EXPECTED_MAJOR`, so a run that reaches another
version fails instead of passing as the minimum.

The declared columns, keys and indexes are compared in the form `key_shape` and `index_shape` reduce them to,
so a definition that PostgreSQL 18 and 19 print differently but mean the same does not fail. Nothing is
skipped: a real difference in a column, key or index fails.
"""

from __future__ import annotations

import os
import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.declared_columns import (
    DeclaredRelation,
    load_declared_columns,
    read_catalog_shape,
    read_installed_extensions,
)
from groovemap_schema.postgres import _VECTOR_SCHEMA_STATEMENTS, VECTOR_EXTENSION, create_postgres_schema


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.minimum_engine, pytest.mark.asyncio, pytest.mark.timeout(600)]

# Every object a second apply could change, in a form that does not depend on object ids: relations
# and columns, index, key, trigger and view definitions, and the source of every function the schema
# owns. Tables and columns the initializer owns only; extension members are left to their extension.
_FINGERPRINT = """
SELECT 'class', n.nspname || '.' || c.relname || ':' || c.relkind::text || ':' || c.relpersistence::text
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'column', n.nspname || '.' || c.relname || '.' || a.attname || ':' || pg_catalog.format_type(a.atttypid, a.atttypmod)
    || ':' || a.attnotnull::text || ':' || coalesce(pg_catalog.pg_get_expr(d.adbin, d.adrelid), '')
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm') AND n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'index', pg_catalog.pg_get_indexdef(i.indexrelid)
FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'constraint', n.nspname || '.' || k.conname || ':' || pg_catalog.pg_get_constraintdef(k.oid)
FROM pg_catalog.pg_constraint k JOIN pg_catalog.pg_namespace n ON n.oid = k.connamespace
WHERE n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'trigger', pg_catalog.pg_get_triggerdef(t.oid)
FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE NOT t.tgisinternal AND n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'view', n.nspname || '.' || c.relname || ':' || pg_catalog.pg_get_viewdef(c.oid)
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm') AND n.nspname !~ '^(pg_|information_schema$)'
UNION ALL
SELECT 'function', pg_catalog.pg_get_functiondef(p.oid)
FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
WHERE p.prokind IN ('f', 'p') AND n.nspname !~ '^(pg_|information_schema$)'
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend e WHERE e.objid = p.oid AND e.deptype = 'e')
ORDER BY 1, 2
"""

VECTOR_GATED = {
    (name if "." in name else f"public.{name}")
    for _label, statement in _VECTOR_SCHEMA_STATEMENTS
    for name in re.findall(r"CREATE TABLE IF NOT EXISTS ([\w.]+)", statement)
}


def _params(dbname: str) -> dict[str, Any]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


class _Pool:
    """The slice of the resilient pool `create_postgres_schema` uses: `connection()`."""

    def __init__(self, dbname: str) -> None:
        self._dbname = dbname

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        async with await psycopg.AsyncConnection.connect(**_params(self._dbname)) as conn:
            yield conn


@pytest_asyncio.fixture
async def dbname() -> AsyncIterator[str]:
    name = f"minimum_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _fingerprint(name: str) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        cursor = await conn.execute(_FINGERPRINT)  # type: ignore[arg-type]
        return await cursor.fetchall()


async def test_the_engine_is_the_declared_minimum_without_pgvector() -> None:
    expected = os.environ.get("POSTGRES_EXPECTED_MAJOR")
    assert expected, "POSTGRES_EXPECTED_MAJOR is not set: run this through `just test-integration-minimum`"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as conn:
        version_num = int((await (await conn.execute("SHOW server_version_num")).fetchone())[0])  # type: ignore[index]
        available = await (await conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).fetchall()
    assert version_num // 10000 == int(expected), f"the server is PostgreSQL {version_num // 10000}, not the expected {expected}"
    assert not available, "this tier must run without pgvector, but the server offers the vector extension"


async def test_applying_twice_has_no_failures_and_the_second_run_changes_nothing(dbname: str) -> None:
    assert await create_postgres_schema(_Pool(dbname)) == 0
    after_first = await _fingerprint(dbname)
    assert len(after_first) > 1000, "the fingerprint is suspiciously small"

    assert await create_postgres_schema(_Pool(dbname)) == 0
    after_second = await _fingerprint(dbname)

    assert after_second == after_first, "the second apply changed the catalog"


async def test_the_applied_schema_matches_the_declared_columns_keys_and_indexes(dbname: str) -> None:
    """The same comparison the initializer's own drift check makes, spelled out so a difference names itself."""
    assert await create_postgres_schema(_Pool(dbname)) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname !~ '^(pg_|information_schema$)'")
        schemas = sorted(str(row[0]) for row in await cursor.fetchall())
        catalog, keys, indexes = await read_catalog_shape(cursor, schemas)
        installed = await read_installed_extensions(cursor)
    assert VECTOR_EXTENSION not in installed

    built = {
        relation: DeclaredRelation(columns, None, tuple(sorted(keys.get(relation, []))), dict(sorted(indexes.get(relation, {}).items())))
        for relation, columns in catalog.items()
    }
    declared = {name: relation for name, relation in load_declared_columns().items() if name not in VECTOR_GATED}

    assert sorted(built) == sorted(declared), "tables built and tables declared differ"
    for name, relation in declared.items():
        assert built[name].columns == relation.columns, f"{name}: built and declared columns differ"
        assert built[name].keys == relation.keys, f"{name}: built and declared keys differ"
        assert built[name].indexes == relation.indexes, f"{name}: built and declared indexes differ"
