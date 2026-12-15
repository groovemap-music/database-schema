"""Real-engine proof that schema init does not queue behind a long rarity transaction.

The rarity writer holds one transaction open for 1.4-1.8 h on lux. `CREATE INDEX IF NOT EXISTS`
takes SHARE on the table before it finds the index exists, and `ADD COLUMN IF NOT EXISTS` takes
ACCESS EXCLUSIVE before it finds the column, so a schema init during that window waited for the
writer to commit and, once an ALTER was queued, every later reader of the table waited behind it.
Each test gets its own database and starts the writer's transaction as the real job does: an open
transaction holding a row lock on `insights.release_rarity`.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer, postgres
from groovemap_schema.postgres import (
    _apply_pg_stat_statements,
    _apply_vector_schema,
    _execute_schema_statements,
    _schema_statements,
    create_postgres_schema,
)


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.timeout(300)]

HOLD_S = 6.0
LOCK_TIMEOUT_MS = 500
ATTEMPTS = 2
_ADD_COLUMN = "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS label_ids BIGINT[]"
_CREATE_INDEX = "CREATE INDEX IF NOT EXISTS idx_release_rarity_tier_score ON insights.release_rarity (tier, rarity_score DESC, release_id)"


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
    name = f"init_lock_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
            async with conn.cursor() as cursor:
                _success, failures = await _execute_schema_statements(cursor, _schema_statements())
            assert failures == 0
            await conn.execute("INSERT INTO insights.release_rarity (release_id, rarity_score, tier) VALUES (1, 1.0, 'common')")
        yield name
    finally:
        async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@asynccontextmanager
async def _rarity_writer(name: str) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
    """Hold what the rarity job holds: an open transaction that has written the table."""
    async with await psycopg.AsyncConnection.connect(**_params(name)) as writer:
        await writer.execute("UPDATE insights.release_rarity SET rarity_score = rarity_score + 1 WHERE release_id = 1")
        try:
            yield writer
        finally:
            await writer.rollback()


async def _reader_latencies(name: str, stop: asyncio.Event) -> list[float]:
    """Read the table every 50 ms the way catalog-api does, recording each read's latency."""
    latencies: list[float] = []
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as reader:
        while not stop.is_set():
            start = time.perf_counter()
            await reader.execute("SELECT count(*) FROM insights.release_rarity WHERE tier = 'common'")
            latencies.append(time.perf_counter() - start)
            await asyncio.sleep(0.05)
    return latencies


async def test_before_an_unbounded_alter_blocks_the_writer_and_every_reader(dbname: str) -> None:
    """The old behaviour: the statement waits for the writer and the readers queue behind it."""
    async with _rarity_writer(dbname):
        stop = asyncio.Event()
        reader = asyncio.create_task(_reader_latencies(dbname, stop))
        await asyncio.sleep(0.3)

        async def old_init_statement() -> None:
            async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
                await conn.execute(_ADD_COLUMN)

        init = asyncio.create_task(old_init_statement())
        await asyncio.sleep(3.0)
        still_waiting = not init.done()
        blocked_for = 3.0
    # The writer has ended: the queued ALTER finishes and the readers behind it are released.
    await init
    stop.set()
    latencies = await reader
    assert still_waiting, "the no-op ADD COLUMN returned while the writer held its transaction"
    assert max(latencies) >= blocked_for - 0.5, f"readers were not stalled: {max(latencies):.2f}s"
    print(f"\nBEFORE: init waiting after {blocked_for:.0f}s (no bound); slowest reader {max(latencies):.2f}s")


async def test_after_a_finished_schema_takes_no_lock_during_a_held_transaction(dbname: str) -> None:
    """Re-running init against a complete schema skips every no-op and never touches the table's lock."""
    async with _rarity_writer(dbname):
        stop = asyncio.Event()
        reader = asyncio.create_task(_reader_latencies(dbname, stop))
        await asyncio.sleep(0.3)
        start = time.perf_counter()
        failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS)
        elapsed = time.perf_counter() - start
        stop.set()
        latencies = await reader
    assert failures == 0
    assert elapsed < HOLD_S / 2, f"init took {elapsed:.2f}s with the writer holding its transaction"
    assert max(latencies) < 0.5, f"readers stalled {max(latencies):.2f}s"
    print(f"\nAFTER (schema complete): init {elapsed:.2f}s, failures {failures}, slowest reader {max(latencies) * 1000:.0f} ms")


# The four Discogs entity tables. A backup or a slow report holds a read on them, and the loader
# holds a write, for as long as it runs; a re-run of the init must not queue behind either.
_DISCOGS_TABLES = ("artists", "labels", "masters", "releases")


@asynccontextmanager
async def _discogs_transaction(name: str, kind: str) -> AsyncIterator[None]:
    """Hold an open transaction that has read (ACCESS SHARE) or written (ROW EXCLUSIVE) all four tables."""
    async with await psycopg.AsyncConnection.connect(**_params(name)) as holder:
        for table in _DISCOGS_TABLES:
            relation = sql.Identifier("public", table)
            if kind == "reader":
                await holder.execute(sql.SQL("SELECT count(*) FROM {}").format(relation))
            else:
                await holder.execute(
                    sql.SQL("INSERT INTO {} (data_id, hash, data) VALUES ('held', 'h', '{{}}') ON CONFLICT DO NOTHING").format(relation)
                )
        try:
            yield
        finally:
            await holder.rollback()


@pytest.mark.parametrize("kind", ["reader", "writer"])
async def test_a_finished_schema_reruns_while_a_transaction_holds_the_discogs_tables(
    dbname: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """gm-database-schema-3o3j: the entity tables' index and column statements are skipped too.

    They were built as `psycopg.sql` compositions, which the no-op probe does not read, so every
    re-run sent them. With a reader open, `ADD COLUMN IF NOT EXISTS gm_item_id` queued for ACCESS
    EXCLUSIVE and the init stopped there; with a writer open, `CREATE INDEX IF NOT EXISTS
    idx_artists_updated_at` queued for SHARE. Either way the deployment saw a failed init.
    """
    async with _discogs_transaction(dbname, kind):
        with caplog.at_level("INFO"):
            failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS)
    # Not one statement waited on the held transaction, not even for a single lock_timeout.
    assert "could not get its lock" not in caplog.text
    assert "Schema init stopped at" not in caplog.text
    assert failures == 0
    for table in _DISCOGS_TABLES:
        for name in (f"idx_{table}_updated_at", f"{table} add gm_item_id column", f"idx_{table}_gm_item_id", f"{table} add dump_version column"):
            assert f"Schema: {name} (already present, not re-sent)" in caplog.text, name


@pytest.mark.parametrize("kind", ["reader", "writer"])
async def test_a_finished_schema_reruns_while_a_transaction_holds_graph_genre_and_style(
    dbname: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """gm-database-schema-zi7z: the trigram index DO blocks are skipped when their index exists.

    `CREATE INDEX IF NOT EXISTS` inside the DO block took SHARE on graph.genre / graph.style before
    finding the index, so a writer (ROW EXCLUSIVE) on either table queued the rerun.
    """
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as holder:
        for table in ("genre", "style"):
            relation = sql.Identifier("graph", table)
            if kind == "reader":
                await holder.execute(sql.SQL("SELECT count(*) FROM {}").format(relation))
            else:
                await holder.execute(sql.SQL("INSERT INTO {} (name) VALUES ('held') ON CONFLICT DO NOTHING").format(relation))
        try:
            with caplog.at_level("INFO"):
                failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS)
        finally:
            await holder.rollback()
    assert "could not get its lock" not in caplog.text
    assert "Schema init stopped at" not in caplog.text
    assert failures == 0
    for index in ("genre_name_trgm", "style_name_trgm"):
        assert f"Schema: graph.{index} index (already present, not re-sent)" in caplog.text, index


@pytest.mark.parametrize("kind", ["reader", "writer"])
async def test_a_finished_schema_reruns_while_a_transaction_holds_the_musicbrainz_entity_seen_lists(
    dbname: str, kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    """gm-database-schema-6w1k: the four MusicBrainz entity seen lists take no lock on a rerun.

    A loader appending to a list, or a purge reading it, holds the list (and the entity table). The
    rerun only checks `to_regclass` before creating a list, so it must not queue behind either.
    """
    kinds = ("artists", "labels", "release_groups", "releases")
    async with await psycopg.AsyncConnection.connect(**_params(dbname)) as holder:
        for table in kinds:
            for relation in (sql.Identifier("musicbrainz", table), sql.Identifier("loader_seen", f"musicbrainz_{table}")):
                if kind == "reader":
                    await holder.execute(sql.SQL("SELECT count(*) FROM {}").format(relation))
                elif relation.strings[0] == "loader_seen":
                    await holder.execute(sql.SQL("INSERT INTO {} (seen_key) VALUES (gen_random_uuid())").format(relation))
                else:
                    await holder.execute(sql.SQL("INSERT INTO {} (mbid, name) VALUES (gen_random_uuid(), 'held')").format(relation))
        try:
            with caplog.at_level("INFO"):
                failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS)
        finally:
            await holder.rollback()
    assert "could not get its lock" not in caplog.text
    assert "Schema init stopped at" not in caplog.text
    assert failures == 0


async def test_after_a_needed_statement_fails_fast_and_readers_stall_at_most_the_timeout(
    dbname: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A statement that really needs the lock gives up within a stated bound, and a re-run converges."""
    monkeypatch.setattr(postgres, "SCHEMA_INIT_LOCK_RETRY_PAUSE_S", 0.2)
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        await conn.execute("ALTER TABLE insights.release_rarity DROP COLUMN label_ids")

    async with _rarity_writer(dbname):
        stop = asyncio.Event()
        reader = asyncio.create_task(_reader_latencies(dbname, stop))
        await asyncio.sleep(0.3)
        start = time.perf_counter()
        with caplog.at_level("ERROR"):
            failures = await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS)
        elapsed = time.perf_counter() - start
        stop.set()
        latencies = await reader

    bound = LOCK_TIMEOUT_MS / 1000 * ATTEMPTS + 0.2 * (ATTEMPTS - 1)
    assert failures > 0
    assert elapsed < bound + 3.0, f"init took {elapsed:.2f}s against a bound of about {bound:.1f}s"
    assert elapsed < HOLD_S, "init waited for the writer"
    assert "Schema init stopped at" in caplog.text
    assert "rarity job" in caplog.text
    assert max(latencies) < LOCK_TIMEOUT_MS / 1000 + 0.5, f"a reader stalled {max(latencies):.2f}s"
    print(
        f"\nAFTER (column missing): init gave up in {elapsed:.2f}s (bound ~{bound:.1f}s), "
        f"failures {failures}, slowest reader {max(latencies) * 1000:.0f} ms"
    )

    # The writer has ended. The same init now finishes and the column is back.
    assert await create_postgres_schema(_Pool(dbname), lock_timeout_ms=LOCK_TIMEOUT_MS, lock_attempts=ATTEMPTS) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = 'insights' AND table_name = 'release_rarity' AND column_name = 'label_ids'"
        )
        assert await cursor.fetchone() is not None


async def test_the_session_timeout_does_not_leak_back_into_the_pool(dbname: str) -> None:
    """The connection goes back to the pool: it must not carry the init's lock_timeout."""
    seen: list[str] = []

    class _Recording(_Pool):
        @asynccontextmanager
        async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
            async with super().connection() as conn:
                yield conn
                cursor = await conn.execute("SHOW lock_timeout")
                row = await cursor.fetchone()
                assert row is not None
                seen.append(str(row[0]))

    assert await create_postgres_schema(_Recording(dbname)) == 0
    assert seen == ["0"]


async def test_no_op_statements_are_the_only_ones_skipped(dbname: str) -> None:
    """The skip applies to an existing index or column and nothing else: a missing one is still sent."""
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        await conn.execute("DROP INDEX insights.idx_release_rarity_tier_score")
        await conn.execute("ALTER TABLE insights.release_rarity DROP COLUMN label_ids")
    assert await create_postgres_schema(_Pool(dbname)) == 0
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as conn:
        index = await (await conn.execute("SELECT to_regclass('insights.idx_release_rarity_tier_score')")).fetchone()
        column = await (
            await conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = 'insights' AND table_name = 'release_rarity' AND column_name = 'label_ids'"
            )
        ).fetchone()
    assert index is not None
    assert index[0] is not None
    assert column is not None


# The state of a database deployed before the hash-index and free-text-key migrations, the same
# statements tests/integration/test_free_text_keys.py upgrades from. Applying it to a database that
# has the current schema leaves 20 index statements whose CREATE depends on an earlier DROP.
_OLD_SHAPE = """
DROP TABLE graph.person, graph.company, graph.credited_on, graph.same_as, graph.track_credited_on, graph.credited_to CASCADE;
CREATE TABLE graph.person (name text PRIMARY KEY);
CREATE TABLE graph.company (company_id text PRIMARY KEY, name text, discogs_label_id text);
CREATE TABLE graph.credited_on (
    person_name   text NOT NULL,
    release_id    text NOT NULL,
    role          text NOT NULL,
    role_category text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED,
    PRIMARY KEY (person_name, release_id, role)
);
CREATE INDEX credited_on_reverse ON graph.credited_on (release_id, person_name);
CREATE INDEX credited_on_role_category ON graph.credited_on (role_category, person_name);
CREATE TABLE graph.same_as (person_name text NOT NULL, artist_id text NOT NULL, PRIMARY KEY (person_name, artist_id));
CREATE INDEX same_as_reverse ON graph.same_as (artist_id);
CREATE TABLE graph.track_credited_on (
    person_name       text NOT NULL,
    release_id        text NOT NULL,
    track_ordinal     bigint NOT NULL,
    sub_track_ordinal bigint NOT NULL,
    track_position    text,
    role              text NOT NULL,
    role_category     text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED,
    PRIMARY KEY (person_name, release_id, track_ordinal, sub_track_ordinal, role)
);
CREATE INDEX track_credited_on_reverse ON graph.track_credited_on (release_id, track_ordinal, sub_track_ordinal, person_name);
CREATE TABLE graph.credited_to (
    release_id    text NOT NULL,
    company_id    text NOT NULL,
    role          text NOT NULL,
    role_category text NOT NULL DEFAULT 'other',
    source        text NOT NULL,
    PRIMARY KEY (release_id, company_id, role, source)
);
CREATE INDEX credited_to_reverse ON graph.credited_to (company_id, release_id);
-- A fresh init no longer builds these six (gm-database-schema-zd7u), so the drop is IF EXISTS.
DROP INDEX IF EXISTS public.idx_artists_name, public.idx_labels_name, public.idx_masters_title, public.idx_releases_title;
DROP INDEX IF EXISTS musicbrainz.idx_mb_artists_name, musicbrainz.idx_mb_labels_name;
CREATE INDEX idx_artists_name ON public.artists ((data->>'name'));
CREATE INDEX idx_labels_name ON public.labels ((data->>'name'));
CREATE INDEX idx_masters_title ON public.masters ((data->>'title'));
CREATE INDEX idx_releases_title ON public.releases ((data->>'title'));
CREATE INDEX idx_mb_artists_name ON musicbrainz.artists (name);
CREATE INDEX idx_mb_labels_name ON musicbrainz.labels (name);
"""


_FINGERPRINT = (
    "SELECT 'index', schemaname || '.' || indexname, indexdef FROM pg_indexes "
    "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') "
    "UNION ALL SELECT 'column', table_schema || '.' || table_name || '.' || column_name, data_type || coalesce(column_default, '') "
    "FROM information_schema.columns WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
    "UNION ALL SELECT 'constraint', conrelid::regclass::text || '.' || conname, pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE connamespace::regnamespace::text NOT IN ('pg_catalog', 'information_schema') "
    "ORDER BY 1, 2"
)


async def _create_database(prefix: str) -> str:
    name = f"{prefix}_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        async with conn.cursor() as cursor:
            _success, failures = await _execute_schema_statements(cursor, _schema_statements())
        assert failures == 0
        await conn.execute(_OLD_SHAPE)
    return name


async def _drop_database(name: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


async def _fingerprint(name: str) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(**_params(name), autocommit=True) as conn:
        return await (await conn.execute(_FINGERPRINT)).fetchall()


async def test_a_recreate_after_a_drop_in_the_same_init_is_not_skipped() -> None:
    """The reproduced defect: a migration drops an index and a later CREATE INDEX IF NOT EXISTS must rebuild it.

    The skip decision is made right before each statement, so an index a migration dropped is built
    again by the statement that follows, exactly as with the unguarded statement list. The six name
    and title indexes this once exercised are retired (gm-database-schema-zd7u), so the proof is the
    free-text keys the migrations replace, and that a retired index stays gone in both runs.
    """
    plain, guarded = await _create_database("init_plain"), await _create_database("init_guard")
    try:
        async with await psycopg.AsyncConnection.connect(**_params(plain), autocommit=True) as conn:
            async with conn.cursor() as cursor:
                _success, failures = await _execute_schema_statements(cursor, _schema_statements())
                # `create_postgres_schema` also applies the pgvector and pg_stat_statements schema
                # whenever the server has them (ADR 0013), so the unguarded baseline must too, or
                # the fingerprints differ on a pgvector image for a reason unrelated to the skip.
                failures += await _apply_vector_schema(cursor)
                failures += await _apply_pg_stat_statements(cursor)
            assert failures == 0
        assert await create_postgres_schema(_Pool(guarded)) == 0

        async with await psycopg.AsyncConnection.connect(**_params(guarded), autocommit=True) as conn:
            retired = await (await conn.execute("SELECT to_regclass('public.idx_artists_name')")).fetchone()
            keys = [
                (await (await conn.execute("SELECT to_regclass(%s)", (name,))).fetchone())[0]  # type: ignore[index]
                for name in ("graph.credited_on_key", "graph.track_credited_on_key", "graph.person_key")
            ]
        assert retired == (None,), f"idx_artists_name is {retired}"
        assert all(key is not None for key in keys), keys
        assert await _fingerprint(guarded) == await _fingerprint(plain)
    finally:
        await _drop_database(plain)
        await _drop_database(guarded)
