"""Real-engine proof that exit 0 means the database matches the declared columns (gm-database-schema-b7rw).

Found by the ship-readiness judge: on a fully applied database it made `users.hashed_password`
nullable, retyped `users.email` to `text`, dropped `artists.updated_at`'s default and dropped the
`extraction_history_source_check` constraint. The rerun reported "495 succeeded, 0 failed" and
exited 0. Only the check constraint came back; the type, the NOT NULL and the default stayed
wrong, unreported. Nor did the database record which package version had applied it.

These tests hold the initializer to the right result: the rerun fails and names each column; a
clean apply records the package version; and the packaged `declared_columns.json` is exactly what
a fresh apply builds, so the declaration cannot drift from the statements.

Regenerate the snapshot after a schema change with

    UPDATE_DECLARED_COLUMNS=1 INTEGRATION_TESTS=tests/integration/test_declared_columns.py just test-integration

On an engine without pgvector the snapshot keeps its existing entries for the vector-gated tables.
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import __version__, initializer
from groovemap_schema.declared_columns import (
    DeclaredRelation,
    load_declared_columns,
    parse_declared_columns,
    read_catalog_columns,
    read_installed_extensions,
    render_declared_columns,
)
from groovemap_schema.postgres import _VECTOR_SCHEMA_STATEMENTS, SCHEMA_VERSION_TABLE, VECTOR_EXTENSION, create_postgres_schema


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]

SNAPSHOT = Path(__file__).resolve().parents[2] / "src" / "groovemap_schema" / "declared_columns.json"
UPDATE = os.environ.get("UPDATE_DECLARED_COLUMNS", "").strip().lower() in {"1", "true", "yes", "on"}

# The tables only a server with pgvector gets; elsewhere the init skips them with a logged reason.
VECTOR_GATED = {
    (name if "." in name else f"public.{name}")
    for _label, statement in _VECTOR_SCHEMA_STATEMENTS
    for name in re.findall(r"CREATE TABLE IF NOT EXISTS ([\w.]+)", statement)
}

# The finding's evidence, verbatim.
_HAND_ALTERATIONS = (
    "ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL",
    "ALTER TABLE users ALTER COLUMN email TYPE text",
    "ALTER TABLE artists ALTER COLUMN updated_at DROP DEFAULT",
    "ALTER TABLE extraction_history DROP CONSTRAINT extraction_history_source_check",
)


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
    name = f"declared_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _execute(name: str, *statements: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        for statement in statements:
            await conn.execute(statement)  # type: ignore[arg-type]


async def _rows(name: str, query: str) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        cursor = await conn.execute(query)  # type: ignore[arg-type]
        return await cursor.fetchall()


async def _built_catalog(name: str) -> tuple[dict[str, DeclaredRelation], set[str]]:
    """Every table the apply built, in every non-system schema, and the installed extensions."""
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn, conn.cursor() as cursor:
        await cursor.execute("SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname !~ '^(pg_|information_schema$)'")
        schemas = sorted(str(row[0]) for row in await cursor.fetchall())
        catalog = await read_catalog_columns(cursor, schemas)
        installed = await read_installed_extensions(cursor)
    built = {relation: DeclaredRelation(columns, VECTOR_EXTENSION if relation in VECTOR_GATED else None) for relation, columns in catalog.items()}
    return built, installed


async def test_a_fresh_apply_builds_exactly_the_declared_columns(dbname: str) -> None:
    """The snapshot is the declaration: every table and column a fresh apply builds, and nothing else."""
    failures = await create_postgres_schema(_Pool(dbname))
    built, installed = await _built_catalog(dbname)
    vector_present = VECTOR_EXTENSION in installed

    if UPDATE:
        previous = parse_declared_columns(json.loads(SNAPSHOT.read_text())) if SNAPSHOT.exists() else {}
        if not vector_present:
            # Keep what an engine with pgvector recorded; this one cannot build those tables.
            built.update({name: relation for name, relation in previous.items() if name in VECTOR_GATED})
        SNAPSHOT.write_text(render_declared_columns(built))
        pytest.skip(f"rewrote {SNAPSHOT.name} ({len(built)} tables; pgvector {'present' if vector_present else 'absent, gated tables kept'})")

    assert failures == 0
    declared = dict(load_declared_columns())
    assert declared.keys() >= VECTOR_GATED, "the snapshot must declare the vector-gated tables; regenerate it on an engine with pgvector"
    for name in VECTOR_GATED:
        assert declared[name].requires_extension == VECTOR_EXTENSION
    if not vector_present:
        declared = {name: relation for name, relation in declared.items() if name not in VECTOR_GATED}
    assert sorted(built) == sorted(declared), "tables built and tables declared differ; regenerate declared_columns.json"
    for name, relation in declared.items():
        assert built[name].columns == relation.columns, f"{name}: built and declared columns differ; regenerate declared_columns.json"


async def test_hand_altered_columns_fail_the_rerun_and_each_is_named(dbname: str, caplog: pytest.LogCaptureFixture) -> None:
    """The finding's scenario: the rerun used to exit 0 with the type, NOT NULL and default still wrong."""
    assert await create_postgres_schema(_Pool(dbname)) == 0
    (applied_before,) = await _rows(dbname, f"SELECT applied_at FROM {SCHEMA_VERSION_TABLE}")  # noqa: S608
    await _execute(dbname, *_HAND_ALTERATIONS)

    with caplog.at_level(logging.ERROR):
        failures = await create_postgres_schema(_Pool(dbname))

    drift = sorted(record.getMessage() for record in caplog.records if record.getMessage().startswith("❌ Schema drift: "))
    assert drift == [
        "❌ Schema drift: public.artists.updated_at: has no default, declared DEFAULT now()",
        "❌ Schema drift: public.users.email: type is text, declared character varying(255)",
        "❌ Schema drift: public.users.hashed_password: is nullable, declared NOT NULL",
    ]
    assert failures == 3
    # The constraint is a statement the init re-runs, so it is restored, not reported.
    constraint = await _rows(dbname, "SELECT 1 FROM pg_constraint WHERE conname = 'extraction_history_source_check'")
    assert constraint == [(1,)]
    # A failed apply does not claim the database: the recorded apply is still the clean one.
    assert await _rows(dbname, f"SELECT applied_at FROM {SCHEMA_VERSION_TABLE}") == [applied_before]  # noqa: S608

    # Restored by hand, the database matches again and the rerun succeeds.
    await _execute(
        dbname,
        "ALTER TABLE users ALTER COLUMN hashed_password SET NOT NULL",
        "ALTER TABLE users ALTER COLUMN email TYPE VARCHAR(255)",
        "ALTER TABLE artists ALTER COLUMN updated_at SET DEFAULT NOW()",
    )
    assert await create_postgres_schema(_Pool(dbname)) == 0


async def test_a_clean_apply_records_the_package_version_in_one_row(dbname: str) -> None:
    assert await create_postgres_schema(_Pool(dbname)) == 0
    first = await _rows(dbname, f"SELECT package_version, newest_package_version, applied_at FROM {SCHEMA_VERSION_TABLE}")  # noqa: S608
    assert [row[:2] for row in first] == [(__version__, __version__)]

    assert await create_postgres_schema(_Pool(dbname)) == 0
    second = await _rows(dbname, f"SELECT package_version, newest_package_version, applied_at FROM {SCHEMA_VERSION_TABLE}")  # noqa: S608
    assert len(second) == 1
    assert second[0][:2] == (__version__, __version__)
    assert second[0][2] > first[0][2]

    with pytest.raises(psycopg.errors.CheckViolation):
        await _execute(dbname, f"INSERT INTO {SCHEMA_VERSION_TABLE} (singleton, package_version, newest_package_version) VALUES (FALSE, 'x', 'x')")  # noqa: S608


async def test_after_a_rollback_to_an_older_package_drift_is_reported_not_failed(dbname: str, caplog: pytest.LogCaptureFixture) -> None:
    """An older image cannot judge a column a newer version changed, and must still be able to start."""
    assert await create_postgres_schema(_Pool(dbname)) == 0
    await _execute(
        dbname,
        f"UPDATE {SCHEMA_VERSION_TABLE} SET newest_package_version = '999.0.0'",  # noqa: S608
        "ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL",
    )

    with caplog.at_level(logging.WARNING):
        assert await create_postgres_schema(_Pool(dbname)) == 0

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("public.users.hashed_password: is nullable, declared NOT NULL" in message and "999.0.0" in message for message in warnings)
    assert await _rows(dbname, f"SELECT package_version, newest_package_version FROM {SCHEMA_VERSION_TABLE}") == [(__version__, "999.0.0")]  # noqa: S608


async def test_undeclared_columns_and_tables_are_reported_not_failed(dbname: str, caplog: pytest.LogCaptureFixture) -> None:
    """Additive changes stay compatible: a column or table this version does not declare fails nothing."""
    assert await create_postgres_schema(_Pool(dbname)) == 0
    await _execute(
        dbname,
        "ALTER TABLE users ADD COLUMN added_by_a_newer_version TEXT",
        "CREATE TABLE public.owned_by_another_service (id INT)",
    )

    with caplog.at_level(logging.WARNING):
        assert await create_postgres_schema(_Pool(dbname)) == 0

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert "⚠️ Schema drift: public.users.added_by_a_newer_version: column is not declared by this schema version" in warnings
    assert not any("owned_by_another_service" in message for message in warnings)


async def test_a_dropped_declared_column_is_restored_and_a_dropped_table_is_recreated(dbname: str) -> None:
    """The statements still repair what they can; the comparison runs after them, on the result."""
    assert await create_postgres_schema(_Pool(dbname)) == 0
    await _execute(dbname, "ALTER TABLE artists DROP COLUMN dump_version", "DROP TABLE public.database_schema_version")

    assert await create_postgres_schema(_Pool(dbname)) == 0
    assert await _rows(dbname, f"SELECT package_version FROM {SCHEMA_VERSION_TABLE}") == [(__version__,)]  # noqa: S608
