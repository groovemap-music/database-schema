"""Real-engine proof that a rerun with nothing to do takes no blocking lock, and neither does `--plan`.

`CREATE OR REPLACE VIEW` takes ACCESS EXCLUSIVE and `CREATE OR REPLACE TRIGGER` SHARE ROW
EXCLUSIVE even when the definition is identical, and `ALTER COLUMN ... SET (n_distinct)` takes
SHARE UPDATE EXCLUSIVE, so one open reader of a graph view, one open writer, or a manual ANALYZE
stopped a redeploy with exit 1, and a deployment reads that as "not ready" (gm-database-schema-j748).
Each test gets its own database, applied once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.postgres import _execute_schema_statements, _schema_statements, create_postgres_schema


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]

_WRITTEN_TABLES = (
    "activity.events",
    "activity.events_default",
    "activity.impressions",
    "activity.impressions_default",
    "activity.event_idempotency",
    "activity.user_subjects",
    "public.artist_similar_artists",
    "public.artist_embedding_releases",
)
_N_DISTINCT_TABLES = ("graph.credited_on", "graph.track_credited_on")


def _params(dbname: str) -> dict[str, Any]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


class _Pool:
    """The slice of the resilient pool `create_postgres_schema` uses: `connection()`."""

    def __init__(self, dbname: str) -> None:
        self._dbname = dbname

    def connection(self) -> Any:
        return _Connection(self._dbname)


class _Connection:
    def __init__(self, dbname: str) -> None:
        self._dbname = dbname
        self._connection: psycopg.AsyncConnection[Any] | None = None

    async def __aenter__(self) -> psycopg.AsyncConnection[Any]:
        self._connection = await psycopg.AsyncConnection.connect(**_params(self._dbname))
        return self._connection

    async def __aexit__(self, *_exc: object) -> None:
        assert self._connection is not None
        await self._connection.close()


@pytest_asyncio.fixture
async def dbname() -> AsyncIterator[str]:
    name = f"rerun_lock_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn, conn.cursor() as cursor:
            _success, failures = await _execute_schema_statements(cursor, _schema_statements())
        assert failures == 0
        yield name
    finally:
        async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _graph_views(dbname: str) -> list[str]:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        cursor = await conn.execute("SELECT schemaname || '.' || viewname FROM pg_views WHERE schemaname LIKE 'graph%' ORDER BY 1")
        return [row[0] for row in await cursor.fetchall()]


async def test_a_rerun_passes_while_every_view_is_read_and_every_table_written(dbname: str) -> None:
    views = await _graph_views(dbname)
    assert len(views) >= 37
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as holder:
        for view in views:
            await holder.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.SQL(view)))
        for table in _WRITTEN_TABLES:
            await holder.execute(sql.SQL("DELETE FROM {} WHERE false").format(sql.SQL(table)))
        for table in _N_DISTINCT_TABLES:
            # What a manual VACUUM or ANALYZE holds, and what `n_distinct` needs.
            await holder.execute(sql.SQL("LOCK TABLE {} IN SHARE UPDATE EXCLUSIVE MODE").format(sql.SQL(table)))
        failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=300, lock_attempts=1)
        await holder.rollback()
    assert failures == 0


async def test_a_database_without_stamps_is_stamped_once_then_left_alone(dbname: str) -> None:
    """A database from before this guard carries no stamp: the first run sends each, the next none."""
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        await conn.execute("COMMENT ON VIEW graph.release_degree IS NULL")
        await conn.execute("COMMENT ON TRIGGER activity_events_reject_mutation ON activity.events IS NULL")
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as holder:
        await holder.execute("SELECT count(*) FROM graph.release_degree")
        # The unstamped view must be re-sent, and it cannot get its lock: the run stops there.
        assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=200, lock_attempts=1) != 0
        await holder.rollback()
    assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=200, lock_attempts=1) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as holder:
        await holder.execute("SELECT count(*) FROM graph.release_degree")
        assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=200, lock_attempts=1) == 0
        await holder.rollback()


async def test_a_changed_view_definition_is_sent_again(dbname: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        await conn.execute("COMMENT ON VIEW graph.release_degree IS 'gm-view:0000000000000000'")
        await conn.execute("ALTER TABLE graph.credited_on ALTER COLUMN release_id SET (n_distinct = -0.5)")
        await conn.execute("DROP TRIGGER activity_events_release_idempotency_key ON activity.events")
    assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=2000, lock_attempts=1) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        cursor = await conn.execute(
            "SELECT (SELECT obj_description('graph.release_degree'::regclass, 'pg_class') <> 'gm-view:0000000000000000'), "
            "(SELECT attoptions FROM pg_attribute WHERE attrelid = 'graph.credited_on'::regclass AND attname = 'release_id'), "
            "(SELECT count(*) FROM pg_trigger WHERE tgname = 'activity_events_release_idempotency_key' AND tgrelid = 'activity.events'::regclass)"
        )
        restamped, options, trigger = (await cursor.fetchone()) or (None, None, None)
    assert restamped is True
    assert options is not None and "n_distinct=-0.145" in options
    assert trigger == 1


async def test_the_plan_ends_holding_nothing_stronger_than_access_share(dbname: str) -> None:
    """`--plan` is read-only: a writer of `activity.events` is not held up by it (it was, for 1.2 s)."""
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as connection:
        await connection.set_read_only(True)
        async with connection.cursor() as cursor:
            await initializer.plan_postgres_schema(cursor)
            await cursor.execute("SELECT DISTINCT mode FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'relation'")
            modes = {row[0] for row in await cursor.fetchall()}
        await connection.rollback()
    assert modes <= {"AccessShareLock"}, modes


@pytest.mark.parametrize(
    ("table", "trigger"),
    [
        ("activity.events", "activity_events_reject_mutation"),
        ("activity.events", "activity_events_claim_idempotency_key"),
        ("public.provider_aliases", "identity_ledger_capture_insert"),
    ],
)
async def test_a_trigger_disabled_by_hand_is_enabled_again_by_a_rerun(dbname: str, table: str, trigger: str) -> None:
    """A stamp that matches is not enough: a disabled trigger is sent again, as `CREATE OR REPLACE` did."""
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        await conn.execute(sql.SQL("ALTER TABLE {} DISABLE TRIGGER {}").format(sql.SQL(table), sql.Identifier(trigger)))
    assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=2000, lock_attempts=1) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        cursor = await conn.execute(
            "SELECT tgenabled FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = %s AND NOT tgisinternal", (table, trigger)
        )
        row = await cursor.fetchone()
    assert row is not None and row[0] in {"O", "A"}
