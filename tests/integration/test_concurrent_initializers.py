"""Real-engine proof that initializers started together all succeed and build one correct schema.

Found by the ship-readiness judge (gm-database-schema-pngu): three `database-schema` processes
started at once. Against a missing database one created it and the other two exited 1 at "Failed
to ensure PostgreSQL database exists"; against an empty one all three exited 1 with 230-254
failed statements each (`pg_type_typname_nsp_index`, `pg_class_relname_nsp_index`, `tuple
concurrently updated`). A restart loop or two replicas turned a first deploy into red runs.

These tests start real initializer processes, exactly as deployment does, and require the right
result rather than merely no error: every process exits 0, every one reports 0 failed PostgreSQL
statements, and the catalog they leave is identical to the one a single, uncontended run builds.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.neo4j import SCHEMA_STATEMENTS


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(900)]

INITIALIZERS = 3
_COMPLETION_RE = re.compile(r"PostgreSQL schema creation complete: (\d+) succeeded, (\d+) failed")

# Everything the schema defines, by name and definition, outside the system schemas. Object ids and
# the database name never appear, so two databases built by the same statements compare equal.
# Every system schema starts with `pg_` (pg_catalog, pg_toast, pg_temp_N) or is information_schema.
_FINGERPRINT_QUERIES = {
    "schemas": "SELECT n.nspname FROM pg_namespace n WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1",
    "extensions": "SELECT extname FROM pg_extension ORDER BY 1",
    "relations": (
        "SELECT n.nspname, c.relname, c.relkind, c.relpersistence FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2"
    ),
    "columns": (
        "SELECT n.nspname, c.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, "
        "pg_catalog.pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE a.attnum > 0 AND NOT a.attisdropped AND n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2, 3"
    ),
    "indexes": "SELECT n.nspname, c.relname, pg_catalog.pg_get_indexdef(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('i', 'I') AND n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2",
    "constraints": (
        "SELECT n.nspname, c.relname, k.conname, pg_catalog.pg_get_constraintdef(k.oid) FROM pg_constraint k "
        "JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2, 3"
    ),
    "functions": (
        "SELECT n.nspname, p.proname, pg_catalog.pg_get_function_identity_arguments(p.oid), pg_catalog.md5(p.prosrc), "
        "p.prosecdef, p.proconfig FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2, 3"
    ),
    "triggers": (
        "SELECT n.nspname, c.relname, t.tgname, pg_catalog.pg_get_triggerdef(t.oid) FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE NOT t.tgisinternal AND n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2, 3"
    ),
    "views": (
        "SELECT n.nspname, c.relname, pg_catalog.md5(pg_catalog.pg_get_viewdef(c.oid)) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('v', 'm') AND n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2"
    ),
    "types": (
        "SELECT n.nspname, t.typname, t.typtype FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2"
    ),
    "grants": (
        "SELECT n.nspname, c.relname, c.relacl::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname !~ '^(pg_|information_schema$)' ORDER BY 1, 2"
    ),
}


def _params(dbname: str) -> dict[str, Any]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


async def _database_exists(name: str) -> bool:
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        cursor = await admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        return await cursor.fetchone() is not None


async def _create_database(name: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


async def _drop_database(name: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _fingerprint(name: str) -> dict[str, list[tuple[Any, ...]]]:
    result: dict[str, list[tuple[Any, ...]]] = {}
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        for key, query in _FINGERPRINT_QUERIES.items():
            cursor = await conn.execute(query)  # type: ignore[arg-type]
            result[key] = await cursor.fetchall()
    return result


async def _run_initializers(database: str, count: int) -> list[tuple[int, str]]:
    """Start `count` real initializer processes at once against `database`; return (exit code, output)."""
    env = {**os.environ, "POSTGRES_DATABASE": database, "OTEL_SDK_DISABLED": "true"}
    processes = [
        await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "groovemap_schema.initializer",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        for _ in range(count)
    ]
    outputs = await asyncio.gather(*(process.communicate() for process in processes))
    return [
        (process.returncode if process.returncode is not None else -1, out.decode(errors="replace"))
        for process, (out, _err) in zip(processes, outputs, strict=True)
    ]


_NEO4J_COMPLETION_RE = re.compile(r"Neo4j schema creation complete: (\d+) succeeded, (\d+) failed")


async def _neo4j_schema_names() -> set[str]:
    driver = AsyncGraphDatabase.driver(initializer.NEO4J_URI, auth=(initializer.NEO4J_USERNAME, initializer.NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            names: set[str] = set()
            for query in ("SHOW CONSTRAINTS YIELD name", "SHOW INDEXES YIELD name"):
                result = await session.run(query)
                names.update([record["name"] async for record in result])
            return names
    finally:
        await driver.close()


async def _drop_neo4j_schema() -> None:
    """Drop every constraint and index the initializer declares, so the next runs create them from scratch."""
    driver = AsyncGraphDatabase.driver(initializer.NEO4J_URI, auth=(initializer.NEO4J_USERNAME, initializer.NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            for name, cypher in SCHEMA_STATEMENTS:
                kind = "CONSTRAINT" if cypher.lstrip().upper().startswith("CREATE CONSTRAINT") else "INDEX"
                result = await session.run(f"DROP {kind} {name} IF EXISTS")  # type: ignore[arg-type]
                await result.consume()
    finally:
        await driver.close()


def _assert_every_run_succeeded(runs: list[tuple[int, str]]) -> None:
    for index, (code, output) in enumerate(runs):
        completions = _COMPLETION_RE.findall(output)
        failed_lines = [line for line in output.splitlines() if "Failed" in line or "❌" in line]
        assert code == 0, f"initializer {index} exited {code}; failures:\n" + "\n".join(failed_lines[:40])
        assert completions, f"initializer {index} never reported a PostgreSQL completion:\n{output[-4000:]}"
        succeeded, failed = (int(value) for value in completions[-1])
        assert failed == 0, f"initializer {index}: {succeeded} succeeded, {failed} failed"
        assert succeeded > 0


@pytest_asyncio.fixture
async def reference_fingerprint() -> AsyncIterator[dict[str, list[tuple[Any, ...]]]]:
    """The catalog one uncontended initializer builds in a fresh database."""
    name = f"init_single_{uuid4().hex[:12]}"
    try:
        _assert_every_run_succeeded(await _run_initializers(name, 1))
        yield await _fingerprint(name)
    finally:
        await _drop_database(name)


@pytest_asyncio.fixture
async def database_name() -> AsyncIterator[str]:
    name = f"init_race_{uuid4().hex[:12]}"
    try:
        yield name
    finally:
        await _drop_database(name)


async def test_initializers_started_together_on_a_missing_database_all_succeed(
    database_name: str, reference_fingerprint: dict[str, list[tuple[Any, ...]]]
) -> None:
    assert not await _database_exists(database_name)

    runs = await _run_initializers(database_name, INITIALIZERS)

    _assert_every_run_succeeded(runs)
    assert await _database_exists(database_name)
    assert await _fingerprint(database_name) == reference_fingerprint


async def test_initializers_started_together_on_an_empty_database_all_succeed(
    database_name: str, reference_fingerprint: dict[str, list[tuple[Any, ...]]]
) -> None:
    await _create_database(database_name)

    runs = await _run_initializers(database_name, INITIALIZERS)

    _assert_every_run_succeeded(runs)
    # The lock serialized them: one did the work, the others waited and then found every object present.
    waited = sum("another initializer is applying the schema" in output for _code, output in runs)
    assert waited >= 1
    assert await _fingerprint(database_name) == reference_fingerprint
    # And the result stays correct: one more run afterwards is a clean no-op.
    _assert_every_run_succeeded(await _run_initializers(database_name, 1))
    assert await _fingerprint(database_name) == reference_fingerprint


async def test_the_schema_init_lock_is_free_after_the_runs(database_name: str) -> None:
    """No initializer leaves the lock behind: a later session can take it at once."""
    await _create_database(database_name)
    _assert_every_run_succeeded(await _run_initializers(database_name, 2))

    async with await psycopg.AsyncConnection.connect(**_params(database_name), autocommit=True) as conn:
        cursor = await conn.execute("SELECT pg_catalog.pg_try_advisory_lock(pg_catalog.hashtextextended(%s, 0))", ("groovemap:schema-init",))
        row = await cursor.fetchone()
        assert row == (True,)
        await conn.execute("SELECT pg_catalog.pg_advisory_unlock_all()")


async def test_initializers_started_together_on_an_empty_neo4j_all_succeed(database_name: str) -> None:
    """The Neo4j half races too: from no constraints or indexes, every initializer must still exit 0."""
    await _drop_neo4j_schema()
    assert not ({name for name, _cypher in SCHEMA_STATEMENTS} & await _neo4j_schema_names())

    runs = await _run_initializers(database_name, INITIALIZERS)

    _assert_every_run_succeeded(runs)
    for index, (_code, output) in enumerate(runs):
        completions = _NEO4J_COMPLETION_RE.findall(output)
        assert completions, f"initializer {index} never reported a Neo4j completion"
        assert completions[-1][1] == "0", f"initializer {index}: Neo4j {completions[-1][0]} succeeded, {completions[-1][1]} failed"
    assert {name for name, _cypher in SCHEMA_STATEMENTS} <= await _neo4j_schema_names()
