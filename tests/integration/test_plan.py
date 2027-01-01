"""Real-engine proof that `database-schema --plan` reports what a run would do and writes nothing.

A fresh database lists everything it would create, an up-to-date one lists nothing, and a database
holding the previous release's shape lists the drops that bring it forward. A catalog snapshot taken
before and after each plan proves it never wrote.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.plan import PLAN_EXIT_DROPS, plan_postgres_schema
from groovemap_schema.postgres import _execute_schema_statements, _schema_statements


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# What the previous release left behind and this one retires, in its original form.
_PREVIOUS_RELEASE = (
    "CREATE INDEX idx_artists_hash ON public.artists (hash)",
    "CREATE INDEX idx_releases_year ON public.releases ((data->>'year'))",
    "CREATE INDEX person_name_hash ON graph.person USING hash (name)",
)
_RETIRED_INDEXES = ("public.idx_artists_hash", "public.idx_releases_year", "graph.person_name_hash")

# Every relation, column, index, constraint, function, trigger and extension, plus row counts of the
# tables a plan must not touch: if a plan wrote anything, this changes.
_CATALOG_SNAPSHOT = """
SELECT 'class', n.nspname || '.' || c.relname || ':' || c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
UNION ALL SELECT 'attribute', attrelid::regclass::text || '.' || attname || ':' || atttypid::regtype::text
  FROM pg_attribute WHERE attnum > 0 AND NOT attisdropped
  AND attrelid IN (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast'))
UNION ALL SELECT 'proc', p.oid::regprocedure::text || ':' || md5(pg_get_functiondef(p.oid)) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND p.prokind = 'f'
UNION ALL SELECT 'trigger', tgrelid::regclass::text || '.' || tgname FROM pg_trigger WHERE NOT tgisinternal
UNION ALL SELECT 'constraint', conrelid::regclass::text || '.' || conname FROM pg_constraint WHERE connamespace NOT IN ('pg_catalog'::regnamespace)
UNION ALL SELECT 'extension', extname FROM pg_extension
UNION ALL SELECT 'schema', nspname FROM pg_namespace
UNION ALL SELECT 'index', indexrelid::regclass::text || ':' || pg_get_indexdef(indexrelid) FROM pg_index
ORDER BY 1, 2
"""


def _params(dbname: str) -> dict[str, Any]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


@pytest_asyncio.fixture
async def database() -> AsyncIterator[str]:
    name = f"plan_{uuid4().hex[:12]}"
    admin = {**_params("postgres"), "autocommit": True}
    async with await psycopg.AsyncConnection.connect(**admin) as connection:
        await connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        async with await psycopg.AsyncConnection.connect(**admin) as connection:
            await connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _run(dbname: str, statements: Any) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection, connection.cursor() as cursor:
        _success, failures = await _execute_schema_statements(cursor, statements)
    assert failures == 0


async def _snapshot(dbname: str) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection:
        cursor = await connection.execute(_CATALOG_SNAPSHOT)
        return await cursor.fetchall()


async def _plan(dbname: str) -> initializer.SchemaPlan:
    return await initializer._plan_postgres(_params(dbname))


async def test_fresh_database_lists_everything_it_would_create(database: str) -> None:
    plan = await _plan(database)
    created = {item.name for item in plan.statements}
    # Every table and index the schema declares is missing, so every one is listed ...
    assert len(plan.statements) > 150
    assert "pg_trgm extension" in created
    assert any(name.endswith(" table") for name in created)
    # ... and a database with nothing in it has nothing to drop.
    assert plan.drops == []
    assert plan.blocked == []


async def test_up_to_date_database_lists_nothing(database: str) -> None:
    await _run(database, _schema_statements())
    plan = await _plan(database)
    assert [(item.name, item.reason) for item in plan.statements] == []
    assert plan.already_present > 100
    assert plan.redeclared > 0
    assert plan.drops == []


async def test_trigram_blocks_without_pg_trgm_are_not_listed(database: str) -> None:
    # A preprovisioned run never creates pg_trgm, so on a database without it the trigram blocks'
    # guard skips the index. The apply path can skip a block whose index exists
    # (gm-database-schema-zi7z); the plan must still ask the guard, not list an index it won't build.
    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute("DROP EXTENSION pg_trgm CASCADE")
    async with await psycopg.AsyncConnection.connect(**_params(database)) as connection:
        await connection.set_read_only(True)
        async with connection.cursor() as cursor:
            plan = await plan_postgres_schema(cursor, preprovisioned=True)
        await connection.rollback()
    listed = {item.name for item in plan.statements}
    assert not listed & {"graph.genre_name_trgm index", "graph.style_name_trgm index"}


async def test_previous_release_lists_the_drops(database: str) -> None:
    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        for statement in _PREVIOUS_RELEASE:
            await connection.execute(statement)
        await connection.execute("CREATE TABLE public.queue_metrics (id int)")
    plan = await _plan(database)
    dropped = {item.name for item in plan.drops}
    assert {"idx_artists_hash", "idx_releases_year", "graph.person_name_hash retirement", "queue_metrics table retired"} <= dropped
    assert {item.destructive for item in plan.drops} == {"DROP"}
    assert len(plan.statements) == len(plan.drops)


async def test_a_retired_table_that_holds_rows_is_blocked_not_dropped(database: str) -> None:
    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute("CREATE TABLE public.queue_metrics (id int)")
        await connection.execute("INSERT INTO public.queue_metrics VALUES (1)")
    plan = await _plan(database)
    assert [item.name for item in plan.blocked] == ["queue_metrics table retired"]
    assert plan.drops == []


async def test_plan_never_writes(database: str) -> None:
    # Once on a database that is missing everything, once on one that holds retired objects.
    before_fresh = await _snapshot(database)
    fresh = await _plan(database)
    assert fresh.statements
    assert await _snapshot(database) == before_fresh

    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        for statement in _PREVIOUS_RELEASE:
            await connection.execute(statement)
        await connection.execute("CREATE TABLE public.queue_metrics (id int)")
        await connection.execute("INSERT INTO public.queue_metrics VALUES (1), (2)")
    before_old = await _snapshot(database)
    old = await _plan(database)
    assert old.blocked
    assert await _snapshot(database) == before_old
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        rows = await (await connection.execute("SELECT count(*) FROM public.queue_metrics")).fetchone()
        assert rows == (2,)
        for index in _RETIRED_INDEXES:
            found = await (await connection.execute("SELECT to_regclass(%s) IS NOT NULL", (index,))).fetchone()
            assert found == (True,)


async def test_the_server_refuses_a_write_from_the_plan_transaction(database: str) -> None:
    # The guarantee is the server's, not this code's: the transaction the plan runs in cannot write.
    async with await psycopg.AsyncConnection.connect(**_params(database)) as connection:
        await connection.set_read_only(True)
        async with connection.cursor() as cursor:
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                await cursor.execute("CREATE TABLE public.must_not_exist (id int)")
        await connection.rollback()


async def test_planning_on_a_writable_transaction_is_refused(database: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(database)) as connection, connection.cursor() as cursor:
        with pytest.raises(RuntimeError, match="read-only"):
            await plan_postgres_schema(cursor)
        await connection.rollback()


async def test_cli_exit_status_gates_on_drops(database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(initializer, "POSTGRES_DATABASE", database)
    await _run(database, _schema_statements())
    assert await initializer.plan_main() == 0
    assert "0 drop(s)" in capsys.readouterr().out

    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute(_PREVIOUS_RELEASE[0])
    assert await initializer.plan_main() == PLAN_EXIT_DROPS
    out = capsys.readouterr().out
    assert "[!! DROP] idx_artists_hash" in out
    assert "DROP INDEX IF EXISTS public.idx_artists_hash" in out


async def test_a_trigger_the_run_recreates_is_a_replace_not_a_drop(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The routine upgrade recreates capture triggers; that loses nothing, so it must not gate a script."""
    monkeypatch.setattr(initializer, "POSTGRES_DATABASE", database)
    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute("COMMENT ON TRIGGER identity_ledger_capture_insert ON public.provider_aliases IS NULL")
    plan = await _plan(database)
    assert plan.drops == []
    replaced = [item for item in plan.statements if item.replaces]
    assert replaced
    assert all("DROP TRIGGER" in item.statement for item in replaced)
    assert await initializer.plan_main() == 0


async def test_column_drift_fails_the_plan_as_it_fails_the_run(
    database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(initializer, "POSTGRES_DATABASE", database)
    assert (await _plan(database)).drift == []  # a database with nothing in it: the run creates every column
    await _run(database, _schema_statements())
    assert await initializer.plan_main() == 0
    capsys.readouterr()
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute("ALTER TABLE public.users ALTER COLUMN email TYPE text")
    plan = await _plan(database)
    assert any(line.startswith("public.users.email: type is text") for line in plan.drift)
    assert await initializer.plan_main() == 1
    assert "schema drift: public.users.email" in capsys.readouterr().out


# The old shape of a column one of the migrations repairs: the statements, put back the way an older release left it.
_OLD_SHAPES = {
    "type": (
        "DROP VIEW IF EXISTS graph.mb_artist CASCADE",
        "ALTER TABLE musicbrainz.artists ALTER COLUMN discogs_artist_id TYPE integer",
    ),
    "drop not null": ("ALTER TABLE insights.data_completeness ALTER COLUMN completeness_pct SET NOT NULL",),
    "set not null": ("ALTER TABLE graph.person ADD PRIMARY KEY (name)",),
}


@pytest.mark.parametrize("kind", list(_OLD_SHAPES))
async def test_drift_a_listed_migration_repairs_is_not_reported_and_the_run_succeeds(database: str, kind: str) -> None:
    """A plan that lists the migration must not also say the run would fail on the column it changes."""
    await _run(database, _schema_statements())
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        for statement in _OLD_SHAPES[kind]:
            await connection.execute(statement)
        # Drift nobody repairs, on the same database: it must still be reported.
        await connection.execute("ALTER TABLE public.users ALTER COLUMN email TYPE text")
    plan = await _plan(database)
    fragment = {"type": "TYPE BIGINT", "drop not null": "DROP NOT NULL", "set not null": "SET NOT NULL"}[kind]
    assert any(fragment in item.statement for item in plan.statements), kind
    assert [line.split(":")[0] for line in plan.drift] == ["public.users.email"]

    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute("ALTER TABLE public.users ALTER COLUMN email TYPE character varying(255)")
    assert (await _plan(database)).drift == []
    await _run(database, _schema_statements())
    assert (await _plan(database)).drift == []
