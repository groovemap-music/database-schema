"""Real-engine proof that a credit of any length can be stored whole.

PostgreSQL refuses a btree entry over 2704 bytes after compression, and a Discogs credit name
past that limit stopped the first SQL load on `person_pkey` on 2026-11-04. Every test here writes
through the statements the loaders run: named columns under a target-less `ON CONFLICT DO NOTHING`.
Each one gets its own database, so the upgrade test can stand up the shape a deployed database has.

The tests at the end cover the two keys that stay btrees, `provider_aliases.external_id` and
`musicbrainz.external_links.url`. They hold the sizes docs/architecture/graph-keys.md measured to the engine.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from common.credit_roles import categorize_role
from neo4j import AsyncGraphDatabase
from psycopg import sql
from psycopg.types.json import Jsonb

from groovemap_schema import initializer
from groovemap_schema.neo4j import SCHEMA_STATEMENTS
from groovemap_schema.postgres import (
    _FREE_TEXT_KEYS,
    _RETIRED_BTREE_INDEXES,
    _execute_schema_statements,
    _schema_statements,
)


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# A btree limit that counts compressed bytes is not reached by a long repetitive string, so the
# values are random: 1200 CJK characters are 3600 bytes that pglz cannot shrink. The upgrade test
# proves that against the old key rather than assuming it.
LIMIT_BYTES = 2704


def incompressible(seed: int, characters: int = 1200) -> str:
    """Return multi-byte text pglz cannot compress under the btree limit."""
    generator = random.Random(seed)  # noqa: S311 -- reproducible test data, not a secret
    return "".join(chr(generator.randrange(0x4E00, 0x9FFF)) for _ in range(characters))


LONG_NAME = incompressible(1)
LONG_ROLE = "Featuring [" + incompressible(2) + "]"
# A second person who differs from the first only past the limit, where a prefix key would stop.
SHARED_PREFIX_NAME = LONG_NAME + incompressible(3, characters=4)

# Sized from the dumps docs/architecture/graph-keys.md measured, as incompressible text so the engine has to
# take them at full size: the longest matrix value is 758 bytes, and the longest real URL stores at
# 2252. The service name is the 40 bytes docs/architecture/graph-keys.md measured the link key's room with.
LARGEST_ALIAS = incompressible(4, characters=253)
LARGEST_URL = "https://example.org/#" + incompressible(5, characters=744)
LONG_SERVICE = "s" * 40
# Past the limit raw and under it once compressed, the shape of the 3046-byte URL MusicBrainz holds.
COMPRESSIBLE_URL = "https://example.org/#" + "beepbox" * 450
TOO_LONG = incompressible(6, characters=1001)

# The statements `common.identity` and `brainztableinator._persistence` run today.
_WRITE_ALIAS = """
INSERT INTO provider_aliases (provider, entity_kind, external_id, native_id, source, confidence)
SELECT candidate.provider, candidate.entity_kind, candidate.external_id, candidate.native_id, 'catalog', 1.0
FROM unnest(%s::text[], %s::text[], %s::text[], %s::uuid[]) AS candidate(provider, entity_kind, external_id, native_id)
ON CONFLICT (provider, entity_kind, external_id) WHERE valid_to IS NULL DO NOTHING
"""
_WRITE_LINK = """
INSERT INTO musicbrainz.external_links (mbid, entity_type, url, service_name)
VALUES ('00000000-0000-0000-0000-000000000001', 'release-group', %s, %s)
ON CONFLICT (mbid, entity_type, service_name, url) DO UPDATE SET url = EXCLUDED.url, updated_at = NOW()
"""


def _params(dbname: str) -> dict[str, Any]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


async def _rows(dbname: str, query: Any, parameters: Any = None) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection:
        cursor = await connection.execute(query, parameters)
        return await cursor.fetchall() if cursor.description else []


async def _apply_schema(dbname: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection, connection.cursor() as cursor:
        _success, failures = await _execute_schema_statements(cursor, _schema_statements())
    assert failures == 0


@pytest_asyncio.fixture
async def database() -> AsyncIterator[str]:
    """Create one disposable database with the current schema applied."""
    dbname = f"free_text_keys_{uuid4().hex[:12]}"
    await _rows("postgres", sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    try:
        await _apply_schema(dbname)
        yield dbname
    finally:
        await _rows("postgres", sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))


async def _write_credit(dbname: str, name: str, role: str, release_id: str = "111", artist_id: str = "7") -> None:
    """Write one credit the way `tableinator.graph_writer` does, vertex first."""
    for statement, row in (
        ("INSERT INTO graph.person (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,)),
        ("INSERT INTO graph.credited_on (person_name, release_id, role) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (name, release_id, role)),
        ("INSERT INTO graph.same_as (person_name, artist_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (name, artist_id)),
        (
            "INSERT INTO graph.track_credited_on (person_name, release_id, track_ordinal, sub_track_ordinal, track_position, role) "
            "VALUES (%s, %s, 1, 0, 'A1', %s) ON CONFLICT DO NOTHING",
            (name, release_id, role),
        ),
    ):
        await _rows(dbname, statement, row)


async def test_a_credit_past_the_btree_limit_is_stored_whole(database: str) -> None:
    assert len(LONG_NAME.encode()) > LIMIT_BYTES
    assert len(LONG_ROLE.encode()) > LIMIT_BYTES

    await _write_credit(database, LONG_NAME, LONG_ROLE)

    assert await _rows(database, "SELECT name FROM graph.person") == [(LONG_NAME,)]
    assert await _rows(database, "SELECT person_name, release_id, role FROM graph.credited_on") == [(LONG_NAME, "111", LONG_ROLE)]
    assert await _rows(database, "SELECT person_name, artist_id FROM graph.same_as") == [(LONG_NAME, "7")]
    assert await _rows(database, "SELECT person_name, role FROM graph.track_credited_on") == [(LONG_NAME, LONG_ROLE)]


async def test_the_key_is_the_whole_value_not_a_prefix(database: str) -> None:
    await _write_credit(database, LONG_NAME, "Producer")
    await _write_credit(database, SHARED_PREFIX_NAME, "Producer")
    await _write_credit(database, LONG_NAME, LONG_ROLE)
    await _write_credit(database, LONG_NAME, LONG_ROLE + "x")

    assert await _rows(database, "SELECT count(*) FROM graph.person") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.same_as") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(4,)]
    assert await _rows(database, "SELECT count(*) FROM graph.track_credited_on") == [(4,)]


async def test_a_person_and_role_that_concatenate_alike_stay_two_credits(database: str) -> None:
    """One hash over both values must not move the boundary between them."""
    moved = LONG_ROLE[0]
    for name, role in (("ab", "c"), ("a", "bc"), ("1:a", "b"), (LONG_NAME, LONG_ROLE), (LONG_NAME + moved, LONG_ROLE[1:])):
        await _write_credit(database, name, role)

    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(5,)]
    assert await _rows(database, "SELECT count(*) FROM graph.track_credited_on") == [(5,)]


async def test_the_credit_key_hashes_the_length_prefixed_text_and_inlines(database: str) -> None:
    assert await _rows(database, "SELECT graph.credit_key('ab', 'c') = sha256(convert_to('2:abc', 'UTF8'))") == [(True,)]
    assert await _rows(database, "SELECT graph.credit_key(NULL, 'c') IS NULL, graph.credit_key('a', NULL) IS NULL") == [(True, True)]
    plan = await _rows(database, "EXPLAIN VERBOSE SELECT graph.credit_key(person_name, role) FROM graph.credited_on")
    assert "credit_key" not in "\n".join(line for (line,) in plan)


async def test_the_same_credit_still_deduplicates_to_one_row(database: str) -> None:
    for _ in range(2):
        await _write_credit(database, LONG_NAME, LONG_ROLE)
        await _write_credit(database, "Alice", "Producer")

    assert await _rows(database, "SELECT count(*) FROM graph.person") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.same_as") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.track_credited_on") == [(2,)]


async def test_a_duplicate_without_on_conflict_is_still_a_unique_violation(database: str) -> None:
    await _rows(database, "INSERT INTO graph.person (name) VALUES (%s)", (LONG_NAME,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        await _rows(database, "INSERT INTO graph.person (name) VALUES (%s)", (LONG_NAME,))
    with pytest.raises(psycopg.errors.NotNullViolation):
        await _rows(database, "INSERT INTO graph.person (name) VALUES (NULL)")


async def test_a_long_derived_company_id_is_stored_whole(database: str) -> None:
    company_id = "name:" + LONG_NAME
    for _ in range(2):
        await _rows(database, "INSERT INTO graph.company (company_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING", (company_id, LONG_NAME))
        await _rows(
            database,
            "INSERT INTO graph.credited_to (release_id, company_id, role, role_category, source) "
            "VALUES ('111', %s, 'Pressed By', 'manufacturing', 'discogs') ON CONFLICT DO NOTHING",
            (company_id,),
        )

    assert await _rows(database, "SELECT company_id FROM graph.company") == [(company_id,)]
    assert await _rows(database, "SELECT company_id, role, source FROM graph.credited_to") == [(company_id, "Pressed By", "discogs")]


async def test_long_names_and_titles_load_into_the_entity_tables(database: str) -> None:
    """The entity row is written on the same transaction as the credits it carries."""
    title = incompressible(4)
    for table, field, value in (
        ("artists", "name", LONG_NAME),
        ("labels", "name", LONG_NAME),
        ("masters", "title", title),
        ("releases", "title", title),
    ):
        await _rows(
            database,
            sql.SQL("INSERT INTO {} (data_id, hash, data) VALUES ('1', 'h', %s)").format(sql.Identifier(table)),
            (Jsonb({field: value}),),
        )
    for table, parameters in (
        ("artists", ("00000000-0000-7000-8000-000000000001", LONG_NAME)),
        ("labels", ("00000000-0000-7000-8000-000000000002", LONG_NAME)),
    ):
        await _rows(database, sql.SQL("INSERT INTO musicbrainz.{} (mbid, name) VALUES (%s, %s)").format(sql.Identifier(table)), parameters)

    assert await _rows(database, "SELECT data->>'name' FROM artists WHERE data->>'name' = %s", (LONG_NAME,)) == [(LONG_NAME,)]
    assert await _rows(database, "SELECT data->>'title' FROM releases WHERE data->>'title' = %s", (title,)) == [(title,)]
    assert await _rows(database, "SELECT name FROM musicbrainz.artists WHERE name = %s", (LONG_NAME,)) == [(LONG_NAME,)]


async def test_the_bootstrap_fill_carries_a_long_credit(database: str) -> None:
    document = {
        "title": "Long Credits",
        "extraartists": [{"name": LONG_NAME, "role": LONG_ROLE, "id": "7"}, {"name": SHARED_PREFIX_NAME, "role": "Producer", "id": "8"}],
    }
    await _rows(database, "INSERT INTO releases (data_id, hash, data) VALUES ('111', 'h', %s)", (Jsonb(document),))

    await _rows(database, "SELECT * FROM graph.bootstrap_fill()")

    assert sorted(await _rows(database, "SELECT name FROM graph.person")) == sorted([(LONG_NAME,), (SHARED_PREFIX_NAME,)])
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(2,)]
    assert await _rows(database, "SELECT artist_id FROM graph.same_as WHERE person_name = %s", (LONG_NAME,)) == [("7",)]


async def _plan(dbname: str, query: str, *, setting: str | None = None) -> str:
    async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection:
        if setting:
            await connection.execute(setting)  # type: ignore[arg-type]
        cursor = await connection.execute(f"EXPLAIN {query}")  # type: ignore[arg-type]
        return "\n".join(row[0] for row in await cursor.fetchall())


async def test_lookups_by_name_stay_on_an_index(database: str) -> None:
    """A consumer's query names the column; nothing has to hash its parameter.

    `same_as` is the one relation a consumer reads by its free-text column. The person, company and
    credited_to lookups are retired (gm-database-schema-ntr5), and a fresh database never builds them.
    """
    await _rows(
        database,
        """
        INSERT INTO graph.person (name) SELECT 'Person ' || i FROM generate_series(1, 5000) AS i
        """,
    )
    await _rows(
        database,
        """
        INSERT INTO graph.credited_on (person_name, release_id, role)
        SELECT 'Person ' || i, (i % 1000)::text, 'Producer' FROM generate_series(1, 5000) AS i
        """,
    )
    await _rows(
        database,
        "INSERT INTO graph.same_as (person_name, artist_id) SELECT 'Person ' || i, i::text FROM generate_series(1, 5000) AS i",
    )
    await _rows(database, "INSERT INTO graph.person (name) VALUES (%s)", (LONG_NAME,))
    await _rows(database, "ANALYZE graph.person")
    await _rows(database, "ANALYZE graph.credited_on")
    await _rows(database, "ANALYZE graph.same_as")

    for retired in ("person_name_hash", "person_name_trgm", "company_company_id_hash", "credited_to_company_id_hash"):
        assert await _rows(database, "SELECT to_regclass(%s)", (f"graph.{retired}",)) == [(None,)], retired
    assert "person_key" in await _plan(database, "SELECT name FROM graph.person WHERE graph.text_key(name) = graph.text_key('Person 42')")
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_person_name_hash')") == [(None,)]
    assert await _rows(database, "SELECT to_regclass('graph.track_credited_on_person_name_hash')") == [(None,)]
    assert "same_as_person_name_hash" in await _plan(database, "SELECT artist_id FROM graph.same_as WHERE person_name = 'Person 42'")
    assert "credited_on_key" in await _plan(database, "SELECT person_name FROM graph.credited_on WHERE release_id = '7'")
    assert "same_as_key" in await _plan(database, "SELECT person_name FROM graph.same_as WHERE artist_id = '7'")
    # With no trigram index a substring match is a scan, and still finds the whole long name.
    assert await _rows(database, "SELECT count(*) FROM graph.person WHERE name ILIKE %s", (f"%{LONG_NAME[-40:]}%",)) == [(1,)]


# The six relations and six indexes as v0.6.0 declares them, which is what a deployed database holds.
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


async def _key_shape(dbname: str) -> list[tuple[Any, ...]]:
    return await _rows(
        dbname,
        """
        SELECT schemaname, tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname IN ('graph', 'public', 'musicbrainz')
          AND (tablename = ANY(%s) OR indexname = ANY(%s))
        ORDER BY 1, 2, 3
        """,
        (list(_FREE_TEXT_KEYS), [name.rsplit(".", 1)[-1] for name in _RETIRED_BTREE_INDEXES]),
    )


CREDIT_KEY = "CREATE UNIQUE INDEX credited_on_key ON graph.credited_on USING btree (release_id, graph.credit_key(person_name, role))"

# What v0.6.1 and v0.6.2 built for the two credit relations, on today's shape of everything else.
_TWO_HASH_SHAPE = """
DROP INDEX graph.credited_on_key, graph.track_credited_on_key;
DROP FUNCTION graph.credit_key(text, text);
CREATE UNIQUE INDEX credited_on_key ON graph.credited_on (release_id, graph.text_key(person_name), graph.text_key(role));
CREATE INDEX credited_on_person_name_hash ON graph.credited_on USING hash (person_name);
CREATE UNIQUE INDEX track_credited_on_key ON graph.track_credited_on
    (release_id, track_ordinal, sub_track_ordinal, graph.text_key(person_name), graph.text_key(role));
CREATE INDEX track_credited_on_person_name_hash ON graph.track_credited_on USING hash (person_name);
"""


async def _key_definition(dbname: str, index: str) -> str:
    rows = await _rows(dbname, "SELECT indexdef FROM pg_indexes WHERE schemaname = 'graph' AND indexname = %s", (index,))
    return str(rows[0][0])


async def test_an_existing_database_upgrades_in_place_and_converges(database: str) -> None:
    fresh = await _key_shape(database)
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute(_OLD_SHAPE)  # type: ignore[arg-type]

    # A partly loaded database: rows already in place, and the value that stopped the load.
    await _write_credit(database, "Alice", "Producer")
    await _rows(database, "INSERT INTO graph.company (company_id, name) VALUES ('9', 'Pressing Plant')")
    await _rows(
        database,
        "INSERT INTO graph.credited_to (release_id, company_id, role, role_category, source) VALUES ('111', '9', 'Pressed By', 'manufacturing', 'discogs')",
    )
    with pytest.raises(psycopg.errors.ProgramLimitExceeded, match="person_pkey"):
        await _rows(database, "INSERT INTO graph.person (name) VALUES (%s) ON CONFLICT DO NOTHING", (LONG_NAME,))
    heap_file = await _rows(database, "SELECT pg_relation_filenode('graph.credited_on')")

    await _apply_schema(database)

    # The same indexes a fresh database has, and no table rewrite to get them.
    assert await _key_shape(database) == fresh
    assert await _rows(database, "SELECT pg_relation_filenode('graph.credited_on')") == heap_file
    # The v0.6.0 btree name and title indexes are gone, not converted: they are retired indexes now
    # (gm-database-schema-zd7u), and the hash migration that once rebuilt them only clears the way.
    for index in _RETIRED_BTREE_INDEXES:
        assert await _rows(database, "SELECT to_regclass(%s)", (index,)) == [(None,)], index
    for relation in _FREE_TEXT_KEYS:
        primary_keys = await _rows(database, "SELECT 1 FROM pg_constraint WHERE conrelid = to_regclass(%s) AND contype = 'p'", (f"graph.{relation}",))
        assert primary_keys == [], relation
    # Each column that was NOT NULL through the primary key has it back, and none of them a lookup
    # index: the migration restores the constraint without building the retired index.
    for relation, entry in _FREE_TEXT_KEYS.items():
        if entry.not_null is None:
            continue
        required = await _rows(
            database,
            "SELECT attnotnull FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attname = %s",
            (f"graph.{relation}", entry.not_null),
        )
        assert required == [(True,)], relation
        lookup = await _rows(database, "SELECT to_regclass(%s)", (f"graph.{relation}_{entry.not_null}_hash",))
        assert (lookup != [(None,)]) == (entry.lookup is not None), relation
    with pytest.raises(psycopg.errors.NotNullViolation):
        await _rows(database, "INSERT INTO graph.person (name) VALUES (NULL)")
    with pytest.raises(psycopg.errors.NotNullViolation):
        await _rows(database, "INSERT INTO graph.company (company_id) VALUES (NULL)")
    credit_columns = await _rows(
        database,
        "SELECT bool_and(attnotnull) FROM pg_attribute WHERE attrelid IN ('graph.credited_on'::regclass, 'graph.track_credited_on'::regclass) "
        "AND attname IN ('person_name', 'role', 'release_id')",
    )
    assert credit_columns == [(True,)]
    assert await _key_definition(database, "credited_on_key") == CREDIT_KEY
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_person_name_hash')") == [(None,)]

    # Everything already loaded survived, and is still the key it was.
    assert await _rows(database, "SELECT name FROM graph.person") == [("Alice",)]
    assert await _rows(database, "SELECT person_name, role_category FROM graph.credited_on") == [("Alice", "production")]
    await _write_credit(database, "Alice", "Producer")
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(1,)]

    # And the record that stopped the load now goes through.
    await _write_credit(database, LONG_NAME, LONG_ROLE)
    assert await _rows(database, "SELECT count(*) FROM graph.person") == [(2,)]

    # A second apply finds nothing left to do.
    await _apply_schema(database)
    assert await _key_shape(database) == fresh
    # The unique keys themselves are what they were before the lookups were retired.
    for relation in ("person", "company", "credited_to"):
        assert await _key_definition(database, f"{relation}_key") == (
            f"CREATE UNIQUE INDEX {relation}_key ON graph.{relation} USING btree ({_FREE_TEXT_KEYS[relation].key})"
        ), relation
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(2,)]


async def test_a_two_hash_database_upgrades_in_place_and_converges(database: str) -> None:
    fresh = await _key_shape(database)
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute(_TWO_HASH_SHAPE)  # type: ignore[arg-type]
    await _write_credit(database, "Alice", "Producer")
    await _write_credit(database, LONG_NAME, LONG_ROLE)
    heap_files = await _rows(database, "SELECT pg_relation_filenode('graph.credited_on'), pg_relation_filenode('graph.track_credited_on')")

    await _apply_schema(database)

    # The same indexes a fresh database has, and no table rewrite to get them.
    assert await _key_shape(database) == fresh
    assert await _rows(database, "SELECT pg_relation_filenode('graph.credited_on'), pg_relation_filenode('graph.track_credited_on')") == heap_files

    # Everything already loaded survived, and is still the key it was.
    await _write_credit(database, "Alice", "Producer")
    await _write_credit(database, LONG_NAME, LONG_ROLE)
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(2,)]
    assert await _rows(database, "SELECT count(*) FROM graph.track_credited_on") == [(2,)]
    with pytest.raises(psycopg.errors.UniqueViolation):
        await _rows(database, "INSERT INTO graph.credited_on (person_name, release_id, role) VALUES ('Alice', '111', 'Producer')")

    # A second apply finds nothing left to do, down to the key's own file.
    keys = await _rows(database, "SELECT pg_relation_filenode('graph.credited_on_key'), pg_relation_filenode('graph.track_credited_on_key')")
    await _apply_schema(database)
    assert await _key_shape(database) == fresh
    assert await _rows(database, "SELECT pg_relation_filenode('graph.credited_on_key'), pg_relation_filenode('graph.track_credited_on_key')") == keys


@pytest.mark.parametrize(
    "step",
    [
        "DROP INDEX graph.credited_on_key;",
        "ALTER INDEX graph.credited_on_key_combined RENAME TO credited_on_key;",
        "DROP INDEX IF EXISTS graph.credited_on_person_name_hash;",
    ],
)
async def test_an_interrupted_two_hash_upgrade_leaves_the_old_key_whole(database: str, step: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute(_TWO_HASH_SHAPE)  # type: ignore[arg-type]
    await _rows(database, dict(_schema_statements())["graph.credit_key function"])
    await _write_credit(database, "Alice", "Producer")
    old_key = await _key_definition(database, "credited_on_key")
    migration = dict(_schema_statements())["graph.credited_on two-hash key migration"]
    failing = migration.replace(step, "RAISE EXCEPTION 'interrupted';")
    assert failing != migration

    with pytest.raises(psycopg.errors.RaiseException):
        await _rows(database, failing)

    assert await _key_definition(database, "credited_on_key") == old_key
    assert "text_key(role)" in old_key
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_key_combined')") == [(None,)]
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_person_name_hash')") == [("graph.credited_on_person_name_hash",)]
    await _write_credit(database, "Alice", "Producer")
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(1,)]

    # The next run finishes the move.
    await _apply_schema(database)
    assert await _key_definition(database, "credited_on_key") == CREDIT_KEY
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_person_name_hash')") == [(None,)]
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(1,)]


_LEGACY_ROLE_CATEGORY = """
CREATE OR REPLACE FUNCTION graph.credit_role_category(raw_role text)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE RETURNS NULL ON NULL INPUT
AS $f$ SELECT CASE WHEN normalized.role = 'producer' THEN 'legacy-stale' ELSE 'other' END
FROM (SELECT btrim(lower(raw_role)) AS role) AS normalized $f$
"""


async def test_the_role_category_function_upgrades_under_a_generated_column(database: str) -> None:
    """Replacing the SQL function with PL/pgSQL neither rewrites nor recomputes stored rows."""
    language = (
        "SELECT (SELECT lanname FROM pg_language WHERE oid = prolang) FROM pg_proc WHERE oid = 'graph.credit_role_category(text)'::regprocedure"
    )
    definition = "SELECT pg_get_functiondef('graph.credit_role_category(text)'::regprocedure)"

    # A deployed database: the SQL-language function, and rows its column already stored.
    await _rows(database, _LEGACY_ROLE_CATEGORY)
    assert await _rows(database, language) == [("sql",)]
    await _write_credit(database, "Alice", "Producer")
    stored = "SELECT xmin::text, ctid::text, role_category FROM graph.credited_on UNION ALL SELECT xmin::text, ctid::text, role_category FROM graph.track_credited_on ORDER BY 1"
    before = await _rows(database, stored)
    assert {row[2] for row in before} == {"legacy-stale"}
    heap_files = await _rows(database, "SELECT pg_relation_filenode('graph.credited_on'), pg_relation_filenode('graph.track_credited_on')")

    await _apply_schema(database)

    # The function is the PL/pgSQL one, and the rows are the very tuples that were there.
    assert await _rows(database, language) == [("plpgsql",)]
    assert await _rows(database, stored) == before
    assert await _rows(database, "SELECT pg_relation_filenode('graph.credited_on'), pg_relation_filenode('graph.track_credited_on')") == heap_files

    # A new row takes the new function's answer, so the column is still live.
    await _write_credit(database, "Bob", "Recorded By, Mastering Engineer", release_id="222")
    assert await _rows(database, "SELECT role_category FROM graph.credited_on WHERE person_name = 'Bob'") == [
        (categorize_role("Recorded By, Mastering Engineer"),)
    ]

    # A second apply is a no-op.
    installed = await _rows(database, definition)
    await _apply_schema(database)
    assert await _rows(database, definition) == installed
    assert await _rows(database, "SELECT pg_relation_filenode('graph.credited_on'), pg_relation_filenode('graph.track_credited_on')") == heap_files


async def test_an_interrupted_upgrade_leaves_the_old_key_whole(database: str) -> None:
    async with await psycopg.AsyncConnection.connect(**_params(database), autocommit=True) as connection:
        await connection.execute(_OLD_SHAPE)  # type: ignore[arg-type]
    await _write_credit(database, "Alice", "Producer")
    migration = dict(_schema_statements())["graph.credited_on free-text key migration"]
    failing = migration.replace("DROP INDEX IF EXISTS graph.credited_on_reverse;", "RAISE EXCEPTION 'interrupted';")
    assert failing != migration

    with pytest.raises(psycopg.errors.RaiseException):
        await _rows(database, failing)

    assert await _rows(database, "SELECT conname FROM pg_constraint WHERE conrelid = 'graph.credited_on'::regclass AND contype = 'p'") == [
        ("credited_on_pkey",)
    ]
    assert await _rows(database, "SELECT to_regclass('graph.credited_on_key')") == [(None,)]
    await _apply_schema(database)
    assert await _rows(database, "SELECT count(*) FROM graph.credited_on") == [(1,)]
    assert await _rows(database, "SELECT conname FROM pg_constraint WHERE conrelid = 'graph.credited_on'::regclass AND contype = 'p'") == []
    assert await _key_definition(database, "credited_on_key") == CREDIT_KEY


async def test_the_mirrored_neo4j_key_takes_the_same_long_name() -> None:
    """`Person.name` keys the same value in the other store, under its own index limit."""
    driver = AsyncGraphDatabase.driver(initializer.NEO4J_URI, auth=(initializer.NEO4J_USERNAME, initializer.NEO4J_PASSWORD))
    constraint = dict(SCHEMA_STATEMENTS)["person_name"]
    try:
        async with driver.session(database="neo4j") as session:
            await (await session.run(constraint)).consume()
            for _ in range(2):
                await (await session.run("MERGE (:Person {name: $name})", name=LONG_NAME)).consume()
            result = await session.run("MATCH (person:Person {name: $name}) RETURN count(person) AS people", name=LONG_NAME)
            record = await result.single()
            assert record is not None
            assert record["people"] == 1
            await (await session.run("MATCH (person:Person {name: $name}) DELETE person", name=LONG_NAME)).consume()
    finally:
        await driver.close()


async def _write_alias(dbname: str, external_id: str) -> None:
    await _rows(dbname, _WRITE_ALIAS, (["matrix"], ["release"], [external_id], [uuid4()]))


async def test_the_largest_measured_alias_is_stored_and_keyed_on_the_whole_value(database: str) -> None:
    assert len(LARGEST_ALIAS.encode()) >= 758

    for _ in range(2):
        await _write_alias(database, LARGEST_ALIAS)
    await _write_alias(database, LARGEST_ALIAS + "x")

    stored = await _rows(database, "SELECT external_id FROM provider_aliases ORDER BY length(external_id)")
    assert stored == [(LARGEST_ALIAS,), (LARGEST_ALIAS + "x",)]


async def test_the_largest_measured_url_is_stored_and_keyed_on_the_whole_value(database: str) -> None:
    assert len(LARGEST_URL.encode()) >= 2252

    for _ in range(2):
        await _rows(database, _WRITE_LINK, (LARGEST_URL, LONG_SERVICE))
    await _rows(database, _WRITE_LINK, (LARGEST_URL + "x", LONG_SERVICE))

    stored = await _rows(database, "SELECT url FROM musicbrainz.external_links ORDER BY length(url)")
    assert stored == [(LARGEST_URL,), (LARGEST_URL + "x",)]


async def test_a_url_past_the_limit_that_compresses_is_stored_whole(database: str) -> None:
    assert len(COMPRESSIBLE_URL.encode()) > LIMIT_BYTES

    await _rows(database, _WRITE_LINK, (COMPRESSIBLE_URL, LONG_SERVICE))

    assert await _rows(database, "SELECT url FROM musicbrainz.external_links") == [(COMPRESSIBLE_URL,)]


async def test_musicbrainz_cannot_hold_a_url_its_own_index_refuses(database: str) -> None:
    """`url_idx_url` is why an incompressible 3000-byte URL never reaches the link key."""
    assert len(TOO_LONG.encode()) > 3000
    await _rows(database, "CREATE TABLE url (url TEXT NOT NULL)")
    await _rows(database, "CREATE UNIQUE INDEX url_idx_url ON url (url)")

    with pytest.raises(psycopg.errors.ProgramLimitExceeded):
        await _rows(database, "INSERT INTO url (url) VALUES (%s)", (TOO_LONG,))


async def test_the_measured_keys_still_refuse_a_value_past_the_limit(database: str) -> None:
    """Pins the limit the measurement relies on: moving either key must revisit its section."""
    with pytest.raises(psycopg.errors.ProgramLimitExceeded):
        await _write_alias(database, TOO_LONG)
    with pytest.raises(psycopg.errors.ProgramLimitExceeded):
        await _rows(database, _WRITE_LINK, (TOO_LONG, LONG_SERVICE))
