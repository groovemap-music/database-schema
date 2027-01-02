"""Tests for the PostgreSQL schema definitions."""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from groovemap_schema import declared_columns
from groovemap_schema.postgres import (
    _ACTIVITY_STATEMENTS,
    _APPLY_TRY_LOCK_QUERY,
    _APPLY_UNLOCK_QUERY,
    _ARTIST_EMBEDDING_RELEASES_CLEAR_CURRENT_SQL,
    _ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX,
    _ARTIST_EMBEDDING_RELEASES_IS_CURRENT_QUERY,
    _ARTIST_EMBEDDING_RELEASES_STATEMENT,
    _ARTIST_EMBEDDING_RELEASES_VERSION_DELETE_SQL,
    _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT,
    _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT,
    _ARTIST_EMBEDDINGS_STATEMENT,
    _ARTIST_EMBEDDINGS_VERSION_DELETE_SQL,
    _ARTIST_SIMILAR_ARTISTS_STATEMENT,
    _ARTIST_SIMILAR_ARTISTS_VERSION_DELETE_SQL,
    _ARTIST_SIMILARITY_SEQUENCE_GRANT,
    _ARTIST_SIMILARITY_STATEMENTS,
    _ARTIST_SIMILARITY_TABLES_GRANT,
    _COLUMN_EXISTS_QUERY,
    _EMBEDDINGS_TABLE_GRANT,
    _ENTITY_TABLES,
    _GRAPH_STATEMENTS,
    _HNSW_BUILD_MAINTENANCE_WORK_MEM,
    _IDENTITY_LEDGER_STATEMENTS,
    _INDEX_EXISTS_QUERY,
    _INSIGHTS_TABLES,
    _IS_SUPERUSER_QUERY,
    _MASTER_SEARCH_STATEMENTS,
    _MUSICBRAINZ_INDEXES,
    _MUSICBRAINZ_RETIRED_INDEXES,
    _MUSICBRAINZ_TABLES,
    _PIPELINE_ROLE_STATEMENTS,
    _RELEASE_SEARCH_STATEMENTS,
    _RESET_MAINTENANCE_WORK_MEM,
    _RETIRED_BTREE_INDEXES,
    _SCHEMA_VERSION_QUERY,
    _SEEN_LIST_STATEMENTS,
    _SPECIFIC_INDEXES,
    _UNREAD_INDEX_DROPS,
    _USER_TABLES,
    _VECTOR_EXTENSION_INSTALLED_QUERY,
    _VECTOR_SCHEMA_STATEMENTS,
    ARTIST_EMBEDDINGS_HNSW_INDEX_NAME,
    EMBEDDING_PIPELINE_ROLE,
    VECTOR_EXTENSION,
    _apply_vector_schema,
    _artist_embeddings_version_index_create_statement,
    _artist_embeddings_version_index_drop_statement,
    _connection_is_autocommit,
    _noop_probe,
    _schema_statements,
    _set_maintenance_work_mem_statement,
    _sql_string_literal,
    _valid_index_name,
    _valid_maintenance_work_mem,
    _valid_model_version,
    _vector_schema_skip_reasons,
    build_artist_embeddings_index,
    build_artist_embeddings_version_index,
    create_artist_embedding_release,
    create_postgres_schema,
    publish_artist_embedding_release,
    retire_artist_embeddings_version,
    retire_artist_similar_artists_version,
)
from tests.declared_catalog import VERIFY_AND_RECORD_CALLS, matching_fetchall


_PROBED_STATEMENTS = sum(1 for _name, statement in _schema_statements() if _noop_probe(statement) is not None)


# The reads of the column comparison after the apply; a test that fails statements leaves these alone.
_DRIFT_CHECK_QUERIES = {
    _SCHEMA_VERSION_QUERY,
    declared_columns._CURRENT_SEARCH_PATH_QUERY,
    declared_columns._SET_SEARCH_PATH_QUERY,
    declared_columns.CATALOG_COLUMNS_QUERY,
    declared_columns.CATALOG_KEYS_QUERY,
    declared_columns.CATALOG_INDEXES_QUERY,
    declared_columns.INSTALLED_EXTENSIONS_QUERY,
}


def _fixture_fetchone(cursor: Any) -> tuple[bool]:
    """Answer the last query the way a lone initializer's session would.

    The schema-init advisory lock is free, so trying it and releasing it both read True; every
    other probe reads the fixture's closed default, False. Looks the query up at call time, so a
    test that swaps in its own `execute` still gets the lock.
    """
    return (_last_query(cursor) in {_APPLY_TRY_LOCK_QUERY, _APPLY_UNLOCK_QUERY},)


def _last_query(cursor: Any) -> str:
    awaited = cursor.execute.await_args
    return str(awaited.args[0]) if awaited and awaited.args else ""


@pytest.fixture
def mock_pool() -> MagicMock:
    """Mock AsyncPostgreSQLPool with async context manager support."""
    pool = MagicMock()
    mock_conn = AsyncMock()
    mock_cursor = AsyncMock()
    mock_cursor.__aenter__ = AsyncMock(return_value=mock_cursor)
    mock_cursor.__aexit__ = AsyncMock(return_value=False)
    mock_cursor.execute = AsyncMock()
    # Closed by default, like the property graph switch being off: the vector
    # extension and CREATEROLE probes both read a falsy first column, so
    # `_apply_vector_schema` skips its statements unless a test overrides this.
    mock_cursor.fetchone = AsyncMock(side_effect=lambda: _fixture_fetchone(mock_cursor))
    # A healthy database: the catalog read after the apply finds every declared column as declared.
    mock_cursor.fetchall = AsyncMock(side_effect=lambda: matching_fetchall(_last_query(mock_cursor)))
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    # cursor() is synchronous in psycopg (returns an async context manager, not a coroutine)
    mock_conn.cursor = MagicMock(return_value=mock_cursor)
    pool.connection.return_value = mock_conn
    return pool


class TestEntityTables:
    """Verify the entity table list is correct."""

    def test_all_four_tables_present(self) -> None:
        assert set(_ENTITY_TABLES) == {"artists", "labels", "masters", "releases"}

    def test_table_order_is_stable(self) -> None:
        assert _ENTITY_TABLES == ["artists", "labels", "masters", "releases"]


class TestSpecificIndexes:
    """Verify the per-table index definitions."""

    def test_not_empty(self) -> None:
        assert len(_SPECIFIC_INDEXES) > 0

    def test_each_entry_is_name_sql_pair(self) -> None:
        for entry in _SPECIFIC_INDEXES:
            assert len(entry) == 2, f"Expected (name, sql) pair, got: {entry!r}"
            name, stmt = entry
            assert isinstance(name, str) and name
            assert isinstance(stmt, str) and stmt

    def test_all_indexes_use_if_not_exists(self) -> None:
        for name, stmt in _SPECIFIC_INDEXES:
            assert "IF NOT EXISTS" in stmt or stmt == f"DROP INDEX IF EXISTS {stmt.rsplit(' ', 1)[-1]}", f"Index '{name}' is missing IF NOT EXISTS"

    def test_only_a_retired_index_is_dropped(self) -> None:
        """A DROP is allowed only as the guarded drop of an index on `_UNREAD_INDEX_DROPS`."""
        for name, stmt in _SPECIFIC_INDEXES:
            if "DROP" in stmt.upper():
                assert stmt.startswith("DROP INDEX IF EXISTS "), name
                assert stmt.removeprefix("DROP INDEX IF EXISTS ") in _UNREAD_INDEX_DROPS, name

    def test_covers_all_entity_tables(self) -> None:
        # _SPECIFIC_INDEXES also carries the "releases add media column" ALTER
        # (it must run before the media GIN index below it), which has no
        # "ON <table>" clause — only CREATE INDEX statements name a table that way.
        index_tables = {stmt.split("ON ")[1].split(" ")[0] for _, stmt in _SPECIFIC_INDEXES if "CREATE INDEX" in stmt.upper()}
        for table in _ENTITY_TABLES:
            assert table in index_tables, f"No specific indexes for table '{table}'"

    def test_releases_keeps_only_its_full_text_gin_index(self) -> None:
        """The genre and media GIN indexes are retired (gm-database-schema-ntr5); the search reads `release_search`."""
        release_gin = [n for n, s in _SPECIFIC_INDEXES if "releases" in s and "GIN" in s]
        assert release_gin == ["idx_releases_fts"]

    def test_fts_gin_indexes_defined(self) -> None:
        """All four entity tables must have a GIN FTS index."""
        fts_names = {name for name, _ in _SPECIFIC_INDEXES if name.startswith("idx_") and "_fts" in name}
        assert fts_names == {
            "idx_artists_fts",
            "idx_labels_fts",
            "idx_masters_fts",
            "idx_releases_fts",
        }

    def test_fts_indexes_use_gin(self) -> None:
        """FTS indexes must use USING GIN with to_tsvector."""
        fts = {name: stmt for name, stmt in _SPECIFIC_INDEXES if "_fts" in name}
        for name, stmt in fts.items():
            assert "USING GIN" in stmt, f"{name} missing USING GIN"
            assert "to_tsvector" in stmt, f"{name} missing to_tsvector"
            assert "english" in stmt, f"{name} missing language 'english'"

    def test_identifiers_and_companies_gin_indexes_are_retired(self) -> None:
        """No reader ever used them (docs/audits/2026-11-14-unread-index-drops.md): exact
        identifier lookups resolve through provider_aliases, so the statements only drop them."""
        indexes = dict(_SPECIFIC_INDEXES)
        assert indexes["idx_releases_identifiers"] == "DROP INDEX IF EXISTS public.idx_releases_identifiers"
        assert indexes["idx_releases_companies"] == "DROP INDEX IF EXISTS public.idx_releases_companies"


class TestInsightsSchema:
    """Tests for insights schema tables."""

    def test_insights_tables_are_defined(self) -> None:
        """Verify the _INSIGHTS_TABLES list contains all insight tables."""
        table_names = [name for name, _stmt in _INSIGHTS_TABLES]
        assert "insights schema" in table_names
        assert "insights.artist_centrality table" in table_names
        assert "insights.genre_trends table" in table_names
        assert "insights.label_longevity table" in table_names
        assert "insights.monthly_anniversaries table" in table_names
        assert "insights.data_completeness table" in table_names
        assert "insights.computation_log table" in table_names
        assert "insights.style_year_counts table" in table_names
        assert "insights.genre_year_counts table" in table_names
        assert "insights.style_parents table" in table_names
        assert "insights.genre_atlas_sectors table" in table_names
        assert "insights.style_atlas_layout table" in table_names
        assert "insights.style_landmark_masters table" in table_names
        assert "insights.style_cotags table" in table_names


class TestAppTokensTable:
    """Schema-shape tests for the app_tokens third-party auth table."""

    def _user_tables_dict(self) -> dict[str, str]:
        return dict(_USER_TABLES)

    def test_app_tokens_table_defined(self) -> None:
        assert "app_tokens table" in self._user_tables_dict()

    def test_app_tokens_required_columns(self) -> None:
        stmt = self._user_tables_dict()["app_tokens table"]
        for column in (
            "id",
            "user_id",
            "name",
            "scope",
            "token_hash",
            "created_at",
            "last_used_at",
            "revoked_at",
        ):
            assert column in stmt, f"Missing column '{column}' in app_tokens schema"

    def test_app_tokens_token_hash_is_sha256_sized(self) -> None:
        """SHA-256 hex digests are exactly 64 chars; VARCHAR(64) prevents accidental other-algorithm storage."""
        stmt = self._user_tables_dict()["app_tokens table"]
        assert "token_hash   VARCHAR(64)" in stmt or "token_hash VARCHAR(64)" in stmt

    def test_app_tokens_cascade_on_user_delete(self) -> None:
        stmt = self._user_tables_dict()["app_tokens table"]
        assert "REFERENCES users(id) ON DELETE CASCADE" in stmt

    def test_app_tokens_scope_is_text_array(self) -> None:
        stmt = self._user_tables_dict()["app_tokens table"]
        assert "scope        TEXT[] NOT NULL" in stmt or "scope TEXT[] NOT NULL" in stmt

    def test_app_tokens_partial_indexes_defined(self) -> None:
        names = {name for name, _ in _USER_TABLES}
        assert "idx_app_tokens_user_active" in names
        assert "idx_app_tokens_token_lookup" in names

    def test_app_tokens_indexes_are_partial_on_active_rows(self) -> None:
        """Both indexes must skip revoked rows to keep lookups fast as tombstones accumulate."""
        idx_stmts = {name: stmt for name, stmt in _USER_TABLES if name.startswith("idx_app_tokens_")}
        for name, stmt in idx_stmts.items():
            assert "WHERE revoked_at IS NULL" in stmt, f"{name} is not a partial index on active rows"

    def test_app_tokens_token_lookup_index_keyed_by_hash(self) -> None:
        """The lookup index must be on token_hash — this is the hot path for require_app_token."""
        stmt = dict(_USER_TABLES)["idx_app_tokens_token_lookup"]
        assert "ON app_tokens (token_hash)" in stmt

    def test_app_tokens_user_active_index_keyed_by_user_id(self) -> None:
        """The user-active index serves the settings page list view."""
        stmt = dict(_USER_TABLES)["idx_app_tokens_user_active"]
        assert "ON app_tokens (user_id)" in stmt

    def test_app_tokens_no_drop_in_schema(self) -> None:
        """Tombstone semantics: revoked rows are NEVER deleted; the schema must never drop the table."""
        stmt = self._user_tables_dict()["app_tokens table"]
        assert "DROP" not in stmt.upper()


class TestExtractionLatchTable:
    """The loader family's durable extraction latch (bead gm-database-schema-fyl).

    The name (`public.loader_extraction_latch`, the only relation discogs-sql-loader
    probes) and the required columns' types are pinned to what
    `tableinator/extraction_latch.py`'s `REQUIRED_COLUMNS` and startup probe
    demand, so a relation this schema declares is never silently declined by
    the loader. The `loader` discriminator is itself required by
    `REQUIRED_COLUMNS`, and its `PRIMARY KEY (loader, version)` is what the
    probe verifies via `pg_constraint` (a PRIMARY KEY or UNIQUE constraint
    spanning exactly those two columns; a bare unique index is declined)
    before it scopes every statement to `loader = 'discogs'`.
    """

    def _user_tables_dict(self) -> dict[str, str]:
        return dict(_USER_TABLES)

    def test_table_defined(self) -> None:
        assert "loader_extraction_latch table" in self._user_tables_dict()

    def test_required_columns(self) -> None:
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        for column in ("loader", "version", "signals", "created_at", "updated_at", "refreshed_at"):
            assert column in stmt, f"Missing column '{column}' in loader_extraction_latch schema"

    def test_loader_and_version_are_not_null(self) -> None:
        """Both key columns must be populated; `PRIMARY KEY (loader, version)` also implies this."""
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "loader       TEXT NOT NULL" in stmt or "loader TEXT NOT NULL" in stmt
        assert "version      TEXT NOT NULL" in stmt or "version TEXT NOT NULL" in stmt

    def test_primary_key_is_loader_and_version(self) -> None:
        """Matches the loader's `_key_columns()` and its `ON CONFLICT (loader, version)` upsert."""
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "PRIMARY KEY (loader, version)" in stmt
        assert "CONSTRAINT loader_extraction_latch_pkey" in stmt

    def test_signals_is_a_text_array_defaulting_empty(self) -> None:
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "signals      TEXT[] NOT NULL DEFAULT '{}'" in stmt or "signals TEXT[] NOT NULL DEFAULT '{}'" in stmt

    def test_refreshed_at_is_nullable(self) -> None:
        """Unset until the derived-relation pass completes for the extraction."""
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "refreshed_at TIMESTAMPTZ,\n" in stmt

    def test_no_drop_in_schema(self) -> None:
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "DROP" not in stmt.upper()

    def test_is_idempotent(self) -> None:
        stmt = self._user_tables_dict()["loader_extraction_latch table"]
        assert "IF NOT EXISTS" in stmt.upper()


class TestDurableDerivedRefreshJob:
    """The schema owns job DDL while the current loader stays inline."""

    def test_additive_latch_generation_and_cursor(self) -> None:
        statements = dict(_USER_TABLES)
        assert "ADD COLUMN IF NOT EXISTS generation BIGINT" in statements["loader_extraction_latch generation column"]
        assert "ADD COLUMN IF NOT EXISTS purge_vetoed TEXT[] NOT NULL DEFAULT '{}'" in statements["loader_extraction_latch purge_vetoed column"]
        assert "(loader, generation) WHERE generation IS NOT NULL" in statements["idx_loader_extraction_latch_generation"]
        cursor = statements["loader_derived_refresh_cursor table"]
        assert "loader             TEXT PRIMARY KEY" in cursor
        assert "generation         BIGINT NOT NULL DEFAULT 0" in cursor
        assert "version            TEXT" in cursor
        assert "loader_derived_refresh_cursor_version_check" in cursor

    def test_job_has_durable_claim_and_fence_fields(self) -> None:
        statements = dict(_USER_TABLES)
        job = statements["loader_derived_refresh_job table"]
        for field in (
            "state",
            "attempt_count",
            "next_attempt_at",
            "lease_owner",
            "lease_token",
            "lease_epoch",
            "lease_expires_at",
            "last_error",
            "created_at",
            "updated_at",
            "started_at",
            "completed_at",
            "superseded_at",
        ):
            assert field in job
        assert "PRIMARY KEY (loader, version)" in job
        assert "UNIQUE (loader, generation)" in job
        assert "FOREIGN KEY (loader, version, generation) REFERENCES loader_extraction_latch (loader, version, generation)" in job
        assert "char_length(last_error) <= 1024" in job
        assert "loader_derived_refresh_job_lease_check" in job
        assert "loader_derived_refresh_job_due_check" in job
        assert "WHERE state IN ('pending', 'retry')" in statements["idx_loader_derived_refresh_job_due"]
        assert "WHERE state = 'leased'" in statements["idx_loader_derived_refresh_job_lease_expiry"]


class TestCreatePostgresSchema:
    """Test create_postgres_schema with a mock pool."""

    @pytest.mark.asyncio
    async def test_runs_all_statements(self, mock_pool: MagicMock) -> None:
        await create_postgres_schema(mock_pool)

        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        # 6 statements per entity table (CREATE TABLE + hash index + updated_at
        # index + the additive gm_item_id column and its index + dump_version)
        # + specific indexes + user tables + insights tables + activity statements
        # + musicbrainz tables/indexes
        expected_calls = (
            len(_ENTITY_TABLES) * 6
            + len(_RETIRED_BTREE_INDEXES)
            + len(_SPECIFIC_INDEXES)
            + len(_RELEASE_SEARCH_STATEMENTS)
            + len(_MASTER_SEARCH_STATEMENTS)
            + len(_USER_TABLES)
            + len(_INSIGHTS_TABLES)
            + len(_ACTIVITY_STATEMENTS)
            + len(_MUSICBRAINZ_TABLES)
            + len(_MUSICBRAINZ_INDEXES)
            + len(_MUSICBRAINZ_RETIRED_INDEXES)
            + len(_SEEN_LIST_STATEMENTS)
            + len(_ARTIST_SIMILARITY_STATEMENTS)
            + len(_GRAPH_STATEMENTS)
            + len(_IDENTITY_LEDGER_STATEMENTS)
            # The applied-version table.
            + 1
            # The retired-table guard probes `to_regclass` once per DROP TABLE (three: two metrics tables and the ledger day rollup); the fixture's
            # (False,) reads as absent, so no count query follows and every drop stays.
            + 3
            # The SECURITY DEFINER EXECUTE sweep: one statement, last in `_schema_statements()`.
            + 1
            # `_apply_vector_schema` always probes pg_extension and pg_roles
            # (CREATEROLE); with the shared fixture's default (False), the
            # extension gate also probes pg_available_extensions before
            # closing, since it is not yet installed.
            + 3
            # `_apply_pg_stat_statements`: the installed probe and the shared_preload_libraries
            # probe, then a skip, since the fixture's first column is falsy (not preloaded)
            + 2
            # set_config lock_timeout, RESET lock_timeout, and one lock-free probe before each
            # index or column statement that could be skipped as a no-op
            + 2
            + _PROBED_STATEMENTS
            # The schema-init advisory lock: the try (free, so taken at once) and the release
            + 2
            # The column comparison finds the declared catalog and records the package version.
            + VERIFY_AND_RECORD_CALLS
        )
        assert cursor.execute.await_count == expected_calls

    @pytest.mark.asyncio
    async def test_continues_after_individual_failure(self, mock_pool: MagicMock) -> None:
        """A failing statement must not abort the rest."""
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        call_count = 0

        async def flaky(*args: Any, **kwargs: Any) -> None:  # noqa: ARG001
            nonlocal call_count
            call_count += 1
            bookkeeping = (
                str(args[0]).lstrip().startswith(("SELECT set_config", "RESET", "SELECT EXISTS", "SELECT to_regclass", "SELECT pg_catalog.pg_"))
                or args[0] in _DRIFT_CHECK_QUERIES
            )
            if call_count % 4 == 0 and not bookkeeping:
                raise Exception("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=flaky)

        # Must not raise
        await create_postgres_schema(mock_pool)

        expected_calls = (
            len(_ENTITY_TABLES) * 6
            + len(_RETIRED_BTREE_INDEXES)
            + len(_SPECIFIC_INDEXES)
            + len(_RELEASE_SEARCH_STATEMENTS)
            + len(_MASTER_SEARCH_STATEMENTS)
            + len(_USER_TABLES)
            + len(_INSIGHTS_TABLES)
            + len(_ACTIVITY_STATEMENTS)
            + len(_MUSICBRAINZ_TABLES)
            + len(_MUSICBRAINZ_INDEXES)
            + len(_MUSICBRAINZ_RETIRED_INDEXES)
            + len(_SEEN_LIST_STATEMENTS)
            + len(_ARTIST_SIMILARITY_STATEMENTS)
            + len(_GRAPH_STATEMENTS)
            + len(_IDENTITY_LEDGER_STATEMENTS)
            # The applied-version table.
            + 1
            # The retired-table guard probes `to_regclass` once per DROP TABLE (three: two metrics tables and the ledger day rollup); the fixture's
            # (False,) reads as absent, so no count query follows and every drop stays.
            + 3
            # The SECURITY DEFINER EXECUTE sweep: one statement, last in `_schema_statements()`.
            + 1
            # `_apply_vector_schema` always probes pg_extension and pg_roles
            # (CREATEROLE); with the shared fixture's default (False), the
            # extension gate also probes pg_available_extensions before
            # closing, since it is not yet installed.
            + 3
            # `_apply_pg_stat_statements`: the installed probe and the shared_preload_libraries
            # probe, then a skip, since the fixture's first column is falsy (not preloaded)
            + 2
            # set_config lock_timeout, RESET lock_timeout, and one lock-free probe before each
            # index or column statement that could be skipped as a no-op
            + 2
            + _PROBED_STATEMENTS
            # The schema-init advisory lock: the try (free, so taken at once) and the release
            + 2
            # The column comparison still runs after failed statements; the version is not recorded.
            + VERIFY_AND_RECORD_CALLS
            - 1
        )
        assert cursor.execute.await_count == expected_calls

    @pytest.mark.asyncio
    async def test_all_statements_create_if_not_exists(self, mock_pool: MagicMock) -> None:
        """All statements sent to PostgreSQL must be idempotent."""
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        captured: list[str] = []

        async def capture(stmt: Any, *_: Any, **__: Any) -> None:
            # Handle both psycopg sql.SQL objects and plain strings
            captured.append(str(stmt))

        cursor.execute = AsyncMock(side_effect=capture)
        await create_postgres_schema(mock_pool)

        for stmt in captured:
            upper = stmt.upper()
            # ALTER COLUMN ... TYPE is inherently idempotent (re-applying the same
            # target type is a no-op), and CREATE OR REPLACE is the idempotency
            # form PostgreSQL offers for a function or a trigger, neither of which
            # has an IF NOT EXISTS spelling. Both still have to clear the DROP
            # guard below.
            # A DO block is idempotent by its own guard rather than by an
            # IF NOT EXISTS clause: it reads the catalog and acts only when the
            # state it is migrating from is still there, so a second apply is a
            # no-op. Every one of them is checked below instead.
            # Matched after stripping, since a multi-line statement may open with a newline.
            guarded_block = upper.strip().startswith("DO $")
            # A read-only probe (the vector-extension and CREATEROLE gates) has
            # no state to reapply and is trivially idempotent by never writing
            # anything.
            read_only = upper.strip().startswith("SELECT")
            # Session settings around the apply: a lock timeout set and reset on the connection.
            session_setting = upper.startswith(("SET LOCK_TIMEOUT", "RESET LOCK_TIMEOUT"))
            # A retirement is `DROP TABLE IF EXISTS`: the guard makes it a no-op
            # once the table is gone, which the DROP guard below also checks.
            retirement = upper.startswith(("DROP TABLE IF EXISTS ", "DROP INDEX IF EXISTS "))
            # A column storage option: setting the same value again changes nothing.
            statistics_option = "ALTER COLUMN" in upper and " SET (N_DISTINCT = " in upper
            # The applied-version record is a one-row upsert: a rerun overwrites the same row.
            version_record = upper.strip().startswith("INSERT INTO PUBLIC.DATABASE_SCHEMA_VERSION") and "ON CONFLICT (SINGLETON) DO UPDATE" in upper
            exempt = (
                ("ALTER COLUMN" in upper and "TYPE " in upper)
                or version_record
                or "CREATE OR REPLACE" in upper
                or guarded_block
                or read_only
                or retirement
                or statistics_option
                or session_setting
            )
            if not exempt:
                assert "IF NOT EXISTS" in upper, f"Statement is not idempotent: {stmt[:80]}..."
            if guarded_block:
                assert "END IF;" in upper, f"Unguarded DO block: {stmt[:80]}..."
            # A multi-statement blob could still hide an un-guarded DROP that would
            # not be idempotent — any DROP must be guarded, either by IF EXISTS or
            # by the catalog probe of the DO block that wraps it.
            if "DROP " in upper:
                assert "IF EXISTS" in upper, f"Statement contains an un-guarded DROP: {stmt[:80]}..."

    @pytest.mark.asyncio
    async def test_all_fail_gracefully(self, mock_pool: MagicMock) -> None:
        """All statements failing should not raise — schema init is best-effort once it holds the lock."""
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value

        async def fail_all_but_the_lock(stmt: Any, *_: Any, **__: Any) -> None:
            if stmt not in {_APPLY_TRY_LOCK_QUERY, _APPLY_UNLOCK_QUERY}:
                raise Exception("PostgreSQL unavailable")

        cursor.execute = AsyncMock(side_effect=fail_all_but_the_lock)

        # Must not raise
        failures = await create_postgres_schema(mock_pool)
        assert failures > 0

        expected_calls = (
            len(_ENTITY_TABLES) * 6
            + len(_RETIRED_BTREE_INDEXES)
            + len(_SPECIFIC_INDEXES)
            + len(_RELEASE_SEARCH_STATEMENTS)
            + len(_MASTER_SEARCH_STATEMENTS)
            + len(_USER_TABLES)
            + len(_INSIGHTS_TABLES)
            + len(_ACTIVITY_STATEMENTS)
            + len(_MUSICBRAINZ_TABLES)
            + len(_MUSICBRAINZ_INDEXES)
            + len(_MUSICBRAINZ_RETIRED_INDEXES)
            + len(_SEEN_LIST_STATEMENTS)
            + len(_ARTIST_SIMILARITY_STATEMENTS)
            + len(_GRAPH_STATEMENTS)
            + len(_IDENTITY_LEDGER_STATEMENTS)
            # The applied-version table.
            + 1
            # The SECURITY DEFINER EXECUTE sweep: one statement, last in `_schema_statements()`.
            + 1
            # `_apply_vector_schema` always probes pg_extension and pg_roles
            # (CREATEROLE); with the shared fixture's default (False), the
            # extension gate also probes pg_available_extensions before
            # closing, since it is not yet installed.
            + 3
            # `_apply_pg_stat_statements`: the installed probe and the shared_preload_libraries
            # probe, then a skip, since the fixture's first column is falsy (not preloaded)
            + 2
            # set_config lock_timeout, RESET lock_timeout, and one lock-free probe before each
            # index or column statement that could be skipped as a no-op
            + 2
            + _PROBED_STATEMENTS
            # The schema-init advisory lock: the try (free, so taken at once) and the release
            + 2
            # The newest-version read and the search_path read, which fails, so the comparison stops there.
            + 2
        )
        assert cursor.execute.await_count == expected_calls

    @pytest.mark.asyncio
    async def test_creates_tables_before_indexes(self, mock_pool: MagicMock) -> None:
        """Tables must be created before their indexes."""
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        call_order: list[str] = []

        async def track(stmt: Any, *_: Any, **__: Any) -> None:
            call_order.append(str(stmt))

        cursor.execute = AsyncMock(side_effect=track)
        await create_postgres_schema(mock_pool)

        # Find positions of CREATE TABLE vs CREATE INDEX calls
        table_positions = [i for i, s in enumerate(call_order) if "CREATE TABLE" in s]
        index_positions = [i for i, s in enumerate(call_order) if "CREATE INDEX" in s]

        assert table_positions, "No CREATE TABLE statements found"
        assert index_positions, "No CREATE INDEX statements found"

        # Each table's CREATE TABLE must appear before its first index
        assert min(table_positions) < max(index_positions)

    @pytest.mark.asyncio
    async def test_pool_connection_used(self, mock_pool: MagicMock) -> None:
        await create_postgres_schema(mock_pool)
        mock_pool.connection.assert_called_once()


class TestVectorSchemaSkipReasons:
    """The three-state extension gate, the independent role gate, and the one grant that needs both."""

    def test_already_installed_ignores_availability_and_superuser(self) -> None:
        """Once installed, nothing else about the extension gate matters."""
        reasons = _vector_schema_skip_reasons(vector_installed=True, vector_available=False, is_superuser=False, can_create_role=True)
        assert reasons["extension"] is None

    def test_unavailable_is_the_first_extension_reason(self) -> None:
        reasons = _vector_schema_skip_reasons(vector_installed=False, vector_available=False, is_superuser=False, can_create_role=True)
        assert reasons["extension"] == f"{VECTOR_EXTENSION} extension is not available on this server"
        assert reasons["role"] is None
        assert reasons["embedding_grant"] == reasons["extension"]

    def test_available_but_not_superuser_is_the_second_extension_reason(self) -> None:
        """`vector` carries no `trusted = true`, unlike `pg_trgm`."""
        reasons = _vector_schema_skip_reasons(vector_installed=False, vector_available=True, is_superuser=False, can_create_role=True)
        assert reasons["extension"] is not None
        assert "not a superuser" in reasons["extension"]
        assert reasons["embedding_grant"] == reasons["extension"]

    def test_available_and_superuser_installs_it(self) -> None:
        reasons = _vector_schema_skip_reasons(vector_installed=False, vector_available=True, is_superuser=True, can_create_role=True)
        assert reasons["extension"] is None

    def test_missing_createrole_is_the_role_reason(self) -> None:
        reasons = _vector_schema_skip_reasons(vector_installed=True, vector_available=True, is_superuser=True, can_create_role=False)
        assert reasons["extension"] is None
        assert reasons["role"] == "connecting role lacks CREATEROLE"
        assert reasons["embedding_grant"] == reasons["role"]

    def test_both_gates_closed_reports_the_extension_reason_on_the_shared_grant(self) -> None:
        reasons = _vector_schema_skip_reasons(vector_installed=False, vector_available=False, is_superuser=False, can_create_role=False)
        assert reasons["extension"] is not None
        assert reasons["role"] is not None
        assert reasons["embedding_grant"] == reasons["extension"]

    def test_both_gates_open_creates_everything(self) -> None:
        reasons = _vector_schema_skip_reasons(vector_installed=True, vector_available=True, is_superuser=True, can_create_role=True)
        assert reasons == {"extension": None, "role": None, "embedding_grant": None}


class TestArtistEmbeddingsStatement:
    """Static shape checks over the declared table, independent of any engine."""

    def test_the_table_declares_a_halfvec_128_column(self) -> None:
        assert "halfvec(128)" in _ARTIST_EMBEDDINGS_STATEMENT[1]

    def test_the_primary_key_is_artist_and_model_version(self) -> None:
        assert "PRIMARY KEY (artist_id, model_version)" in _ARTIST_EMBEDDINGS_STATEMENT[1]

    def test_every_column_is_not_null(self) -> None:
        body = _ARTIST_EMBEDDINGS_STATEMENT[1]
        for column in ("artist_id", "model_version", "embedding", "source_dump_id", "source_dump_date", "computed_at"):
            assert f"{column}" in body
        assert body.count("NOT NULL") == 6

    def test_the_statement_is_idempotent(self) -> None:
        assert "CREATE TABLE IF NOT EXISTS" in _ARTIST_EMBEDDINGS_STATEMENT[1]

    def test_the_pipeline_grant_holds_exactly_the_adr_amendment_privileges(self) -> None:
        assert _EMBEDDINGS_TABLE_GRANT[1] == (f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.artist_embeddings TO {EMBEDDING_PIPELINE_ROLE}")

    def test_the_role_holds_no_privilege_outside_graph_and_its_own_table(self) -> None:
        statements = " ".join(statement for _name, statement in _PIPELINE_ROLE_STATEMENTS)
        # `public` appears as the schema-level USAGE gate and the one read-only
        # latch grant; no other table or sequence privilege on `public` lives in
        # this list (those are the separate `_EMBEDDINGS_TABLE_GRANT` and
        # similarity grants).
        assert f"GRANT USAGE ON SCHEMA public TO {EMBEDDING_PIPELINE_ROLE}" in statements
        assert statements.count("public") == 2
        assert "insights" not in statements
        assert "musicbrainz" not in statements

    def test_the_latch_grant_is_select_only_on_the_latch_and_nothing_more(self) -> None:
        grants = [statement for name, statement in _PIPELINE_ROLE_STATEMENTS if "loader extraction latch" in name]
        assert grants == [f"GRANT SELECT ON public.loader_extraction_latch TO {EMBEDDING_PIPELINE_ROLE}"]

    def test_the_latch_grant_is_rendered_after_the_role_exists(self) -> None:
        names = [name for name, _statement in _PIPELINE_ROLE_STATEMENTS]
        assert names.index(f"{EMBEDDING_PIPELINE_ROLE} role") < names.index(f"{EMBEDDING_PIPELINE_ROLE} loader extraction latch select grant")

    def test_the_latch_grant_follows_the_latch_table_in_the_schema(self) -> None:
        # The grant only works once the latch table exists; `_schema_statements()`
        # creates it before `_apply_vector_schema` runs `_PIPELINE_ROLE_STATEMENTS`.
        from groovemap_schema.postgres import _schema_statements

        names = [name for name, _statement in _schema_statements()]
        assert names.index("loader_extraction_latch table") < names.index("loader_extraction_latch generation column")

    def test_the_role_gets_usage_on_public_before_the_table_grants_that_need_it(self) -> None:
        names = [name for name, _statement in _PIPELINE_ROLE_STATEMENTS]
        assert names.index(f"{EMBEDDING_PIPELINE_ROLE} public schema usage grant") < names.index(
            f"{EMBEDDING_PIPELINE_ROLE} graph tables select grant"
        )

    def test_the_role_is_nologin(self) -> None:
        assert f"CREATE ROLE {EMBEDDING_PIPELINE_ROLE} NOLOGIN" in _PIPELINE_ROLE_STATEMENTS[0][1]


class TestArtistSimilarityStatements:
    """Static shape checks over the two D-serving-mode tables, independent of any engine."""

    def test_neither_table_mentions_vector_or_halfvec(self) -> None:
        """Neither table may require the pgvector extension."""
        for _name, statement in _ARTIST_SIMILARITY_STATEMENTS:
            assert "vector" not in statement.lower()

    def test_artist_lists_are_keyed_by_release_and_artist(self) -> None:
        assert "PRIMARY KEY (release_id, artist_id)" in _ARTIST_SIMILAR_ARTISTS_STATEMENT[1]
        assert "similar_artist_ids TEXT[] NOT NULL" in _ARTIST_SIMILAR_ARTISTS_STATEMENT[1]
        assert "scores             REAL[] NOT NULL" in _ARTIST_SIMILAR_ARTISTS_STATEMENT[1]
        assert "cardinality(similar_artist_ids) = cardinality(scores)" in _ARTIST_SIMILAR_ARTISTS_STATEMENT[1]
        assert "ON DELETE CASCADE" in _ARTIST_SIMILAR_ARTISTS_STATEMENT[1]

    def test_releases_have_generated_ids_and_unique_models(self) -> None:
        assert "GENERATED ALWAYS AS IDENTITY PRIMARY KEY" in _ARTIST_EMBEDDING_RELEASES_STATEMENT[1]
        assert "model_version    TEXT UNIQUE NOT NULL" in _ARTIST_EMBEDDING_RELEASES_STATEMENT[1]

    def test_artist_embedding_releases_statement_is_idempotent(self) -> None:
        assert "CREATE TABLE IF NOT EXISTS" in _ARTIST_EMBEDDING_RELEASES_STATEMENT[1]

    def test_at_most_one_current_release_is_a_partial_unique_index(self) -> None:
        assert "CREATE UNIQUE INDEX IF NOT EXISTS" in _ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX[1]
        assert "WHERE is_current" in _ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX[1]

    def test_the_pipeline_grant_holds_read_and_write_on_both_tables(self) -> None:
        assert _ARTIST_SIMILARITY_TABLES_GRANT[1] == (
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.artist_similar_artists, public.artist_embedding_releases TO {EMBEDDING_PIPELINE_ROLE}"
        )

    def test_the_statements_are_reachable_from_schema_statements(self) -> None:
        from groovemap_schema.postgres import _schema_statements

        names = [name for name, _statement in _schema_statements()]
        assert "public.artist_similar_artists table" in names
        assert "public.artist_embedding_releases table" in names


def release_cursor(row: Any = (7, False)) -> AsyncMock:
    cursor = AsyncMock()
    cursor.fetchone = AsyncMock(return_value=row)
    cursor.connection.transaction = MagicMock(return_value=AsyncMock())
    return cursor


class TestCreateArtistEmbeddingRelease:
    @pytest.mark.asyncio
    async def test_generated_id_is_returned(self) -> None:
        cursor = release_cursor((7, "dump", date(2026, 9, 1), 50))
        assert await create_artist_embedding_release(cursor, "model", source_dump_id="dump", source_dump_date=date(2026, 9, 1), k=50) == 7
        assert "RETURNING release_id" in cursor.execute.await_args.args[0]

    @pytest.mark.asyncio
    async def test_blank_version_and_conflicting_lineage_fail(self) -> None:
        cursor = release_cursor((7, "different", date(2026, 9, 1), 50))
        assert await create_artist_embedding_release(cursor, " ", source_dump_id="dump", source_dump_date=date(2026, 9, 1), k=50) is None
        cursor.execute.assert_not_awaited()
        assert await create_artist_embedding_release(cursor, "model", source_dump_id="dump", source_dump_date=date(2026, 9, 1), k=50) is None

    @pytest.mark.asyncio
    async def test_missing_return_and_database_error_fail(self) -> None:
        cursor = release_cursor(None)
        assert await create_artist_embedding_release(cursor, "model", source_dump_id="dump", source_dump_date=date(2026, 9, 1), k=50) is None
        cursor.execute.side_effect = RuntimeError("database failure")
        assert await create_artist_embedding_release(cursor, "model", source_dump_id="dump", source_dump_date=date(2026, 9, 1), k=50) is None


class TestPublishArtistEmbeddingRelease:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference", [" ", 0, -1, True])
    async def test_invalid_reference_fails_without_sql(self, reference: Any) -> None:
        cursor = release_cursor()
        assert await publish_artist_embedding_release(cursor, reference, artists=100) == 1
        cursor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference", ["model", 7])
    async def test_clear_precedes_publish_and_reference_is_parameterized(self, reference: str | int) -> None:
        cursor = release_cursor()
        assert await publish_artist_embedding_release(cursor, reference, artists=100) == 0
        statements = [call.args[0] for call in cursor.execute.await_args_list]
        assert statements[2] == _ARTIST_EMBEDDING_RELEASES_CLEAR_CURRENT_SQL
        assert "is_current = TRUE" in statements[3]
        assert cursor.execute.await_args_list[1].args[1] == (reference,)
        cursor.connection.transaction.assert_called_once()

    @pytest.mark.asyncio
    async def test_missing_target_or_database_failure_is_counted(self) -> None:
        cursor = release_cursor(None)
        assert await publish_artist_embedding_release(cursor, "missing", artists=100) == 1
        assert cursor.execute.await_count == 2
        cursor.execute.side_effect = RuntimeError("database failure")
        assert await publish_artist_embedding_release(cursor, "model", artists=100) == 1


class TestRetireArtistSimilarArtistsVersion:
    @pytest.mark.asyncio
    async def test_blank_version_is_refused(self) -> None:
        cursor = release_cursor((False,))
        assert await retire_artist_similar_artists_version(cursor, " ") == 1
        cursor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_current_release_is_refused_inside_transaction(self) -> None:
        cursor = release_cursor((True,))
        assert await retire_artist_similar_artists_version(cursor, "model") == 1
        assert cursor.execute.await_count == 2
        cursor.connection.transaction.assert_called_once()
        assert cursor.execute.await_args.args[0] == _ARTIST_EMBEDDING_RELEASES_IS_CURRENT_QUERY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row", [(False,), None])
    @pytest.mark.parametrize("delete_release", [False, True])
    async def test_retire_deletes_lists_or_cascades_release(self, row: Any, delete_release: bool) -> None:
        cursor = release_cursor(row)
        assert await retire_artist_similar_artists_version(cursor, "model", delete_release=delete_release) == 0
        expected = _ARTIST_EMBEDDING_RELEASES_VERSION_DELETE_SQL if delete_release else _ARTIST_SIMILAR_ARTISTS_VERSION_DELETE_SQL
        assert cursor.execute.await_args.args == (expected, ("model",))

    @pytest.mark.asyncio
    async def test_error_is_counted(self) -> None:
        cursor = release_cursor((False,))
        cursor.execute.side_effect = RuntimeError("database failure")
        assert await retire_artist_similar_artists_version(cursor, "model") == 1


class TestApplyVectorSchema:
    """The gate as the initializer runs it, against the shared cursor fake.

    Probe order and count depend on the branch: `_vector_extension_installed`
    always runs first; `_vector_extension_available` only when not installed;
    `_is_superuser` only when not installed but available; `_can_create_role`
    always runs, independent of the other three.
    """

    @staticmethod
    def _cursor(rows: list[Any]) -> AsyncMock:
        cursor = AsyncMock()
        cursor.execute = AsyncMock()
        cursor.fetchone = AsyncMock(side_effect=rows)
        return cursor

    @staticmethod
    def _statements(cursor: AsyncMock) -> list[str]:
        return [str(call.args[0]) for call in cursor.execute.await_args_list]

    @pytest.mark.asyncio
    async def test_already_installed_creates_the_table_regardless_of_superuser(self) -> None:
        # installed=True (superuser/available never probed), CREATEROLE present
        cursor = self._cursor([(True,), (True,)])

        assert await _apply_vector_schema(cursor) == 0
        statements = self._statements(cursor)
        # 2 probes (installed, role) + the vector schema's 3 statements + the role's 3
        # + the artist_embeddings grant + the artist-similarity tables grant (role-gated
        # only, so it fires here too)
        assert len(statements) == 2 + len(_VECTOR_SCHEMA_STATEMENTS) + len(_PIPELINE_ROLE_STATEMENTS) + 1 + 2
        assert statements[-3] == _EMBEDDINGS_TABLE_GRANT[1]
        assert statements[-2] == _ARTIST_SIMILARITY_TABLES_GRANT[1]
        assert statements[-1] == _ARTIST_SIMILARITY_SEQUENCE_GRANT[1]

    @pytest.mark.asyncio
    async def test_unavailable_skips_the_extension_table_and_grant(self) -> None:
        # installed=False, available=False (superuser never probed), CREATEROLE present
        cursor = self._cursor([(False,), (False,), (True,)])

        assert await _apply_vector_schema(cursor) == 0
        statements = self._statements(cursor)
        # The artist-similarity tables grant is gated on CREATEROLE alone, not on the
        # (here closed) extension gate, so it still fires.
        assert len(statements) == 3 + len(_PIPELINE_ROLE_STATEMENTS) + 2
        assert not any("CREATE EXTENSION" in s.upper() for s in statements)
        assert not any("artist_embeddings" in s for s in statements)
        assert statements[-2] == _ARTIST_SIMILARITY_TABLES_GRANT[1]
        assert statements[-1] == _ARTIST_SIMILARITY_SEQUENCE_GRANT[1]

    @pytest.mark.asyncio
    async def test_available_but_not_superuser_skips_the_extension_table_and_grant(self) -> None:
        # installed=False, available=True, superuser=False, CREATEROLE present
        cursor = self._cursor([(False,), (True,), (False,), (True,)])

        assert await _apply_vector_schema(cursor) == 0
        statements = self._statements(cursor)
        assert len(statements) == 4 + len(_PIPELINE_ROLE_STATEMENTS) + 2
        assert not any("CREATE EXTENSION" in s.upper() for s in statements)
        assert not any("artist_embeddings" in s for s in statements)
        assert statements[-2] == _ARTIST_SIMILARITY_TABLES_GRANT[1]
        assert statements[-1] == _ARTIST_SIMILARITY_SEQUENCE_GRANT[1]

    @pytest.mark.asyncio
    async def test_available_and_superuser_installs_and_creates_everything(self) -> None:
        # installed=False, available=True, superuser=True, CREATEROLE present
        cursor = self._cursor([(False,), (True,), (True,), (True,)])

        assert await _apply_vector_schema(cursor) == 0
        statements = self._statements(cursor)
        assert len(statements) == 4 + len(_VECTOR_SCHEMA_STATEMENTS) + len(_PIPELINE_ROLE_STATEMENTS) + 1 + 2
        assert statements[-3] == _EMBEDDINGS_TABLE_GRANT[1]
        assert statements[-2] == _ARTIST_SIMILARITY_TABLES_GRANT[1]
        assert statements[-1] == _ARTIST_SIMILARITY_SEQUENCE_GRANT[1]

    @pytest.mark.asyncio
    async def test_missing_createrole_skips_the_role_and_its_grants(self) -> None:
        # installed=True, CREATEROLE absent
        cursor = self._cursor([(True,), (False,)])

        assert await _apply_vector_schema(cursor) == 0
        statements = self._statements(cursor)
        assert len(statements) == 2 + len(_VECTOR_SCHEMA_STATEMENTS)
        assert not any(EMBEDDING_PIPELINE_ROLE in s for s in statements)

    @pytest.mark.asyncio
    async def test_both_gates_closed_only_probes(self) -> None:
        # installed=False, available=False, CREATEROLE absent
        cursor = self._cursor([(False,), (False,), (False,)])

        assert await _apply_vector_schema(cursor) == 0
        assert len(self._statements(cursor)) == 3

    @pytest.mark.asyncio
    async def test_a_failing_statement_is_counted_rather_than_raised(self) -> None:
        cursor = self._cursor([(True,), (True,)])

        async def fail_on_the_grant(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _EMBEDDINGS_TABLE_GRANT[1]:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_the_grant)
        assert await _apply_vector_schema(cursor) == 1

    @pytest.mark.asyncio
    async def test_an_unreadable_probe_skips_rather_than_raises(self) -> None:
        cursor = AsyncMock()
        cursor.execute = AsyncMock(side_effect=Exception("PostgreSQL unavailable"))

        assert await _apply_vector_schema(cursor) == 0

    @pytest.mark.asyncio
    async def test_an_unreadable_superuser_probe_skips_rather_than_raises(self) -> None:
        """Not installed, available, but the superuser probe itself fails."""
        cursor = self._cursor([(False,), (True,), (True,)])

        async def fail_on_the_superuser_probe(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _IS_SUPERUSER_QUERY:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_the_superuser_probe)
        assert await _apply_vector_schema(cursor) == 0
        assert not any("artist_embeddings" in s for s in self._statements(cursor))

    @pytest.mark.asyncio
    async def test_the_full_run_creates_nothing_when_both_gates_are_closed_by_default(self, mock_pool: MagicMock) -> None:
        """`mock_pool`'s fetchone default (False) closes both gates."""
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        captured: list[str] = []

        async def capture(stmt: Any, *_: Any, **__: Any) -> None:
            captured.append(str(stmt))

        cursor.execute = AsyncMock(side_effect=capture)
        await create_postgres_schema(mock_pool)

        assert not any("artist_embeddings" in statement for statement in captured)
        assert not any(EMBEDDING_PIPELINE_ROLE in statement for statement in captured)


class TestArtistEmbeddingsHnswIndexStatement:
    """Static shape checks over the declared HNSW index, independent of any engine."""

    def test_the_index_name_matches_the_declared_constant(self) -> None:
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[0] == ARTIST_EMBEDDINGS_HNSW_INDEX_NAME

    def test_the_statement_is_idempotent(self) -> None:
        assert f"CREATE INDEX IF NOT EXISTS {ARTIST_EMBEDDINGS_HNSW_INDEX_NAME}" in _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1]

    def test_it_targets_the_embedding_column_on_artist_embeddings(self) -> None:
        assert "ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops)" in _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1]

    def test_it_uses_the_adr_0013_build_parameters(self) -> None:
        assert "WITH (m = 16, ef_construction = 64)" in _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1]

    def test_the_index_is_not_part_of_the_statements_the_initializer_runs_automatically(self) -> None:
        """The whole point of this bead: `create_postgres_schema` must never build this on its own."""
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT not in _VECTOR_SCHEMA_STATEMENTS
        names = {name for name, _statement in _VECTOR_SCHEMA_STATEMENTS}
        assert ARTIST_EMBEDDINGS_HNSW_INDEX_NAME not in names


class TestArtistEmbeddingsHnswIndexReindexStatement:
    """Static shape checks over the rebuild statement `rebuild=True` runs instead."""

    def test_it_reindexes_the_same_index_by_name(self) -> None:
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT[1] == f"REINDEX INDEX public.{ARTIST_EMBEDDINGS_HNSW_INDEX_NAME}"

    def test_it_is_not_concurrent(self) -> None:
        """Plain `REINDEX INDEX`, not `CONCURRENTLY` -- see the module comment for why."""
        assert "CONCURRENTLY" not in _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT[1]

    def test_it_is_not_part_of_the_statements_the_initializer_runs_automatically(self) -> None:
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT not in _VECTOR_SCHEMA_STATEMENTS


class TestValidMaintenanceWorkMem:
    """The validator standing between a caller-supplied string and the `SET` statement it is
    interpolated into -- `SET`'s value position takes no bind parameter.
    """

    @pytest.mark.parametrize("value", ["2GB", "64MB", "256MB", "1TB", "500kB", "1kB"])
    def test_accepts_a_bare_positive_integer_with_a_postgres_memory_unit(self, value: str) -> None:
        assert _valid_maintenance_work_mem(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "2 GB",  # a space
            "-1GB",  # negative
            "0GB",  # zero
            "2gb",  # lowercase unit
            "2GiB",  # not a PostgreSQL unit
            "2",  # no unit at all
            "GB",  # no quantity
            "2GB;",  # trailing punctuation
            "2GB' OR '1'='1",  # a quote-escape attempt
            "2GB'; DROP TABLE artist_embeddings; --",  # a statement-injection attempt
        ],
    )
    def test_rejects_anything_else(self, value: str) -> None:
        assert _valid_maintenance_work_mem(value) is False


class TestBuildArtistEmbeddingsIndex:
    """`build_artist_embeddings_index` is the operator procedure, never something
    `create_postgres_schema` calls on its own -- see `TestApplyVectorSchema` and
    `TestVectorSchemaFullRun` for the initializer's side of that split.
    """

    @staticmethod
    def _cursor(rows: list[Any]) -> AsyncMock:
        cursor = AsyncMock()
        cursor.execute = AsyncMock()
        cursor.fetchone = AsyncMock(side_effect=rows)
        return cursor

    @staticmethod
    def _statements(cursor: AsyncMock) -> list[str]:
        return [str(call.args[0]) for call in cursor.execute.await_args_list]

    @pytest.mark.asyncio
    async def test_not_installed_skips_without_touching_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(False,)])

        assert await build_artist_embeddings_index(cursor) == 0
        statements = self._statements(cursor)
        assert statements == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_installed_raises_builds_and_reverts_in_order(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_index(cursor) == 0
        statements = self._statements(cursor)
        assert statements == [
            _VECTOR_EXTENSION_INSTALLED_QUERY,
            _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM),
            _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1],
            _RESET_MAINTENANCE_WORK_MEM,
        ]

    @pytest.mark.asyncio
    async def test_a_failing_build_still_reverts_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_the_index(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1]:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_the_index)
        assert await build_artist_embeddings_index(cursor) == 1
        statements = self._statements(cursor)
        assert statements[-1] == _RESET_MAINTENANCE_WORK_MEM

    @pytest.mark.asyncio
    async def test_a_failing_reset_does_not_undo_a_successful_build(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_reset(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _RESET_MAINTENANCE_WORK_MEM:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_reset)
        assert await build_artist_embeddings_index(cursor) == 0

    @pytest.mark.asyncio
    async def test_a_failing_memory_bump_skips_the_build_entirely(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_set(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM):
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_set)
        assert await build_artist_embeddings_index(cursor) == 1
        statements = self._statements(cursor)
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1] not in statements

    @pytest.mark.asyncio
    async def test_an_unreadable_probe_skips_rather_than_raises(self) -> None:
        cursor = AsyncMock()
        cursor.execute = AsyncMock(side_effect=Exception("PostgreSQL unavailable"))

        assert await build_artist_embeddings_index(cursor) == 0

    @pytest.mark.asyncio
    async def test_maintenance_work_mem_is_overridable_for_a_resource_bound_caller(self) -> None:
        """A test host can exercise the exact same SET/CREATE INDEX/RESET sequence
        against a small synthetic fixture without requesting the ~2 GB ADR 0013
        documents for production.
        """
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_index(cursor, maintenance_work_mem="64MB") == 0
        statements = self._statements(cursor)
        assert statements[1] == _set_maintenance_work_mem_statement("64MB")

    @pytest.mark.asyncio
    async def test_an_invalid_maintenance_work_mem_is_rejected_before_touching_the_database(self) -> None:
        """`_valid_maintenance_work_mem` runs before the memory bump, so a rejected value never
        reaches a `SET` statement, let alone the index build.
        """
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_index(cursor, maintenance_work_mem="2GB'; DROP TABLE artist_embeddings; --") == 1
        statements = self._statements(cursor)
        # Only the extension-installed probe ran; no SET, no index DDL, no RESET.
        assert statements == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_rebuild_true_reindexes_instead_of_create_index_if_not_exists(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_index(cursor, rebuild=True) == 0
        statements = self._statements(cursor)
        assert statements == [
            _VECTOR_EXTENSION_INSTALLED_QUERY,
            _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM),
            _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT[1],
            _RESET_MAINTENANCE_WORK_MEM,
        ]
        assert _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT[1] not in statements

    @pytest.mark.asyncio
    async def test_a_failing_reindex_still_reverts_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_the_reindex(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT[1]:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_the_reindex)
        assert await build_artist_embeddings_index(cursor, rebuild=True) == 1
        statements = self._statements(cursor)
        assert statements[-1] == _RESET_MAINTENANCE_WORK_MEM


class TestValidIndexName:
    """The validator standing between a caller-supplied index name and the DDL it is
    interpolated into -- an index name (unlike an ordinary value) has no bind-parameter
    spelling at all.
    """

    @pytest.mark.parametrize(
        "value",
        [
            "idx_artist_embeddings_embedding_hnsw",
            # analytics-engine's insights.embedding_pipeline._index_name output for two
            # real stored model_versions -- see TestCrossRepoIndexNameAgreement below for
            # the full statement these come from.
            "idx_artist_embeddings_2026_09_01_25f0ccd57c2e_hnsw",
            "idx_artist_embeddings_discogs_monthly_2026_10_7f38cf02fe7b_hnsw",
            "_leading_underscore",
            "a",
            "a" * 63,
        ],
    )
    def test_accepts_a_safe_lowercase_identifier(self, value: str) -> None:
        assert _valid_index_name(value) is True

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "a" * 64,  # over NAMEDATALEN - 1
            "Idx_Mixed_Case",
            "1_leading_digit",
            "idx with spaces",
            "idx-with-dashes",
            'idx"; DROP TABLE artist_embeddings; --',
            "idx_artist_embeddings_embedding_hnsw;",
        ],
    )
    def test_rejects_anything_else(self, value: str) -> None:
        assert _valid_index_name(value) is False


class TestValidModelVersion:
    """`model_version` is always escaped or bound, never interpolated bare, so this only
    has to catch an empty or blank caller mistake.
    """

    @pytest.mark.parametrize("value", ["fastrp-d128-seed7:edges-v2@2026-09-01", "x", "  padded but not blank  "])
    def test_accepts_non_blank_text(self, value: str) -> None:
        assert _valid_model_version(value) is True

    @pytest.mark.parametrize("value", ["", " ", "\t\n"])
    def test_rejects_blank_text(self, value: str) -> None:
        assert _valid_model_version(value) is False


class TestSqlStringLiteral:
    def test_wraps_in_single_quotes(self) -> None:
        assert _sql_string_literal("fastrp-d128-seed7:edges-v2@2026-09-01") == "'fastrp-d128-seed7:edges-v2@2026-09-01'"

    def test_escapes_an_embedded_quote_by_doubling_it(self) -> None:
        assert _sql_string_literal("o'brien") == "'o''brien'"

    def test_a_statement_injection_attempt_stays_a_single_literal(self) -> None:
        value = "x'; DROP TABLE artist_embeddings; --"
        literal = _sql_string_literal(value)
        assert literal == "'x''; DROP TABLE artist_embeddings; --'"
        assert literal.count("'") % 2 == 0


class TestCrossRepoIndexNameAgreement:
    """`analytics-engine`'s `insights.embedding_pipeline._log_operator_step` logs the exact
    `CREATE INDEX CONCURRENTLY` statement an operator runs; these two (model_version,
    index_name) pairs are real output of its `_index_name`, computed independently of this
    module. `_artist_embeddings_version_index_create_statement` must reproduce the same
    statement text byte-for-byte given the same inputs -- proof the two repositories agree
    in practice, not merely by design, without this module reimplementing the slug-and-digest
    derivation itself (see the module comment above `_valid_index_name` in `groovemap_schema/pg/embedding_indexes.py`).
    """

    @pytest.mark.parametrize(
        ("model_version", "index_name", "expected_where"),
        [
            (
                "fastrp-d128-seed7:edges-v2@2026-09-01",
                "idx_artist_embeddings_2026_09_01_25f0ccd57c2e_hnsw",
                "WHERE model_version = 'fastrp-d128-seed7:edges-v2@2026-09-01'",
            ),
            (
                "fastrp-d128-seed7:edges-v2@discogs-monthly-2026-10-dump",
                "idx_artist_embeddings_discogs_monthly_2026_10_7f38cf02fe7b_hnsw",
                "WHERE model_version = 'fastrp-d128-seed7:edges-v2@discogs-monthly-2026-10-dump'",
            ),
        ],
    )
    def test_matches_analytics_engines_logged_statement(self, model_version: str, index_name: str, expected_where: str) -> None:
        statement = _artist_embeddings_version_index_create_statement(index_name, model_version)
        assert statement == (
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} "
            f"ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops) "
            f"WITH (m = 16, ef_construction = 64) "
            f"{expected_where}"
        )
        assert _valid_index_name(index_name) is True


class TestArtistEmbeddingsVersionIndexDropStatement:
    def test_drops_concurrently_if_exists_by_name(self) -> None:
        assert (
            _artist_embeddings_version_index_drop_statement("idx_artist_embeddings_example_hnsw")
            == "DROP INDEX CONCURRENTLY IF EXISTS public.idx_artist_embeddings_example_hnsw"
        )


class TestConnectionIsAutocommit:
    def test_true_when_the_connections_autocommit_flag_is_true(self) -> None:
        cursor = MagicMock()
        cursor.connection = MagicMock(autocommit=True)
        assert _connection_is_autocommit(cursor) is True

    def test_false_when_the_connections_autocommit_flag_is_false(self) -> None:
        cursor = MagicMock()
        cursor.connection = MagicMock(autocommit=False)
        assert _connection_is_autocommit(cursor) is False

    def test_false_when_the_cursor_has_no_connection_attribute(self) -> None:
        cursor = object()
        assert _connection_is_autocommit(cursor) is False


class TestBuildArtistEmbeddingsVersionIndex:
    """`build_artist_embeddings_version_index` is the per-`model_version` follow-on to
    `build_artist_embeddings_index` above (gm-database-schema-19g5) -- CONCURRENTLY, a
    caller-supplied index name, and INVALID-index cleanup on failure.
    """

    _MODEL_VERSION = "fastrp-d128-seed7:edges-v2@2026-09-01"
    _INDEX_NAME = "idx_artist_embeddings_2026_09_01_25f0ccd57c2e_hnsw"

    @classmethod
    def _cursor(cls, rows: list[Any], *, autocommit: bool = True) -> AsyncMock:
        cursor = AsyncMock()
        cursor.execute = AsyncMock()
        cursor.fetchone = AsyncMock(side_effect=rows)
        cursor.connection = MagicMock(autocommit=autocommit)
        return cursor

    @staticmethod
    def _statements(cursor: AsyncMock) -> list[str]:
        return [str(call.args[0]) for call in cursor.execute.await_args_list]

    def _create_statement(self) -> str:
        return _artist_embeddings_version_index_create_statement(self._INDEX_NAME, self._MODEL_VERSION)

    def _drop_statement(self) -> str:
        return _artist_embeddings_version_index_drop_statement(self._INDEX_NAME)

    @pytest.mark.asyncio
    async def test_not_installed_skips_without_touching_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(False,)])

        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 0
        assert self._statements(cursor) == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_installed_raises_builds_and_reverts_in_order(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 0
        assert self._statements(cursor) == [
            _VECTOR_EXTENSION_INSTALLED_QUERY,
            _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM),
            self._create_statement(),
            _RESET_MAINTENANCE_WORK_MEM,
        ]

    @pytest.mark.asyncio
    async def test_an_invalid_index_name_is_rejected_before_touching_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, "not an identifier") == 1
        assert self._statements(cursor) == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_a_blank_model_version_is_rejected_before_touching_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_version_index(cursor, "  ", self._INDEX_NAME) == 1
        assert self._statements(cursor) == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_an_invalid_maintenance_work_mem_is_rejected_before_touching_the_database(self) -> None:
        cursor = self._cursor([(True,)])

        assert (
            await build_artist_embeddings_version_index(
                cursor, self._MODEL_VERSION, self._INDEX_NAME, maintenance_work_mem="2GB'; DROP TABLE artist_embeddings; --"
            )
            == 1
        )
        assert self._statements(cursor) == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_a_non_autocommit_connection_is_rejected_before_touching_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)], autocommit=False)

        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        assert self._statements(cursor) == [_VECTOR_EXTENSION_INSTALLED_QUERY]

    @pytest.mark.asyncio
    async def test_a_failing_memory_bump_skips_the_build_entirely(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_set(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM):
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_set)
        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        statements = self._statements(cursor)
        assert self._create_statement() not in statements
        assert _RESET_MAINTENANCE_WORK_MEM not in statements

    @pytest.mark.asyncio
    async def test_a_failing_build_drops_any_invalid_index_and_still_reverts_maintenance_work_mem(self) -> None:
        cursor = self._cursor([(True,)])
        create_statement = self._create_statement()

        async def fail_on_the_index(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == create_statement:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_the_index)
        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        assert self._statements(cursor) == [
            _VECTOR_EXTENSION_INSTALLED_QUERY,
            _set_maintenance_work_mem_statement(_HNSW_BUILD_MAINTENANCE_WORK_MEM),
            create_statement,
            self._drop_statement(),
            _RESET_MAINTENANCE_WORK_MEM,
        ]

    @pytest.mark.asyncio
    async def test_a_failing_cleanup_drop_still_reverts_maintenance_work_mem_and_reports_failure(self) -> None:
        cursor = self._cursor([(True,)])
        create_statement = self._create_statement()
        drop_statement = self._drop_statement()

        async def fail_on_index_and_cleanup(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) in (create_statement, drop_statement):
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_index_and_cleanup)
        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        assert self._statements(cursor)[-1] == _RESET_MAINTENANCE_WORK_MEM

    @pytest.mark.asyncio
    async def test_a_failing_reset_does_not_undo_a_successful_build(self) -> None:
        cursor = self._cursor([(True,)])

        async def fail_on_reset(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) == _RESET_MAINTENANCE_WORK_MEM:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_reset)
        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 0

    @pytest.mark.asyncio
    async def test_maintenance_work_mem_is_overridable_for_a_resource_bound_caller(self) -> None:
        cursor = self._cursor([(True,)])

        assert await build_artist_embeddings_version_index(cursor, self._MODEL_VERSION, self._INDEX_NAME, maintenance_work_mem="64MB") == 0
        assert self._statements(cursor)[1] == _set_maintenance_work_mem_statement("64MB")


class TestRetireArtistEmbeddingsVersion:
    """`retire_artist_embeddings_version` is the cleanup half of the per-`model_version`
    flow: drop the superseded index, then delete its rows -- see the module comment above
    `build_artist_embeddings_version_index` in `groovemap_schema/pg/embedding_indexes.py` for why the index is dropped
    first.
    """

    _MODEL_VERSION = "fastrp-d128-seed7:edges-v2@2026-08-01"
    _INDEX_NAME = "idx_artist_embeddings_2026_08_01_deadbeefcafe_hnsw"

    @classmethod
    def _cursor(cls, *, autocommit: bool = True) -> AsyncMock:
        cursor = AsyncMock()
        cursor.execute = AsyncMock()
        cursor.connection = MagicMock(autocommit=autocommit)
        return cursor

    @staticmethod
    def _statements(cursor: AsyncMock) -> list[tuple[Any, ...]]:
        return [tuple(call.args) for call in cursor.execute.await_args_list]

    @pytest.mark.asyncio
    async def test_drops_the_index_then_deletes_the_rows_in_order(self) -> None:
        cursor = self._cursor()

        assert await retire_artist_embeddings_version(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 0
        assert self._statements(cursor) == [
            (_artist_embeddings_version_index_drop_statement(self._INDEX_NAME),),
            (_ARTIST_EMBEDDINGS_VERSION_DELETE_SQL, (self._MODEL_VERSION,)),
        ]

    @pytest.mark.asyncio
    async def test_an_invalid_index_name_is_rejected_before_touching_the_database(self) -> None:
        cursor = self._cursor()

        assert await retire_artist_embeddings_version(cursor, self._MODEL_VERSION, "not an identifier") == 1
        assert self._statements(cursor) == []

    @pytest.mark.asyncio
    async def test_a_blank_model_version_is_rejected_before_touching_the_database(self) -> None:
        cursor = self._cursor()

        assert await retire_artist_embeddings_version(cursor, "   ", self._INDEX_NAME) == 1
        assert self._statements(cursor) == []

    @pytest.mark.asyncio
    async def test_a_non_autocommit_connection_is_rejected_before_touching_the_database(self) -> None:
        cursor = self._cursor(autocommit=False)

        assert await retire_artist_embeddings_version(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        assert self._statements(cursor) == []

    @pytest.mark.asyncio
    async def test_a_failing_drop_never_attempts_the_delete(self) -> None:
        cursor = self._cursor()
        cursor.execute = AsyncMock(side_effect=RuntimeError("Simulated PostgreSQL error"))

        assert await retire_artist_embeddings_version(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1
        assert len(cursor.execute.await_args_list) == 1

    @pytest.mark.asyncio
    async def test_a_failing_delete_is_reported_after_a_successful_drop(self) -> None:
        cursor = self._cursor()
        drop_statement = _artist_embeddings_version_index_drop_statement(self._INDEX_NAME)

        async def fail_on_delete(statement: Any, *_: Any, **__: Any) -> None:
            if str(statement) != drop_statement:
                raise RuntimeError("Simulated PostgreSQL error")

        cursor.execute = AsyncMock(side_effect=fail_on_delete)
        assert await retire_artist_embeddings_version(cursor, self._MODEL_VERSION, self._INDEX_NAME) == 1


class TestVectorSchemaFullRun:
    """`create_postgres_schema` never builds the HNSW index, even when every other
    vector-schema gate is wide open.
    """

    @pytest.mark.asyncio
    async def test_the_full_run_never_builds_the_hnsw_index(self, mock_pool: MagicMock) -> None:
        cursor = mock_pool.connection.return_value.__aenter__.return_value.cursor.return_value
        # Open every gate: vector installed, CREATEROLE present.
        cursor.fetchone = AsyncMock(return_value=(True,))
        captured: list[str] = []

        async def capture(stmt: Any, *_: Any, **__: Any) -> None:
            captured.append(str(stmt))

        cursor.execute = AsyncMock(side_effect=capture)
        await create_postgres_schema(mock_pool)

        assert not any(ARTIST_EMBEDDINGS_HNSW_INDEX_NAME in statement for statement in captured)
        assert not any("maintenance_work_mem" in statement for statement in captured)


class TestNoopProbeScansEveryStatement:
    """No statement may be skipped unless it only declares one index or column."""

    def test_every_probed_statement_is_a_single_declaration(self) -> None:
        import re

        probed = [(name, statement) for name, statement in _schema_statements() if _noop_probe(statement) is not None]
        assert probed, "nothing is probed, so nothing is skipped"
        for name, statement in probed:
            text = str(statement)
            # A declaration is one CREATE or ADD COLUMN, or the one column option `SET (n_distinct = ...)`.
            declarations = len(re.findall(r"\bADD\s+COLUMN\b|\bCREATE\b|\bSET\s*\(\s*n_distinct\b", text, re.IGNORECASE))
            assert declarations == 1, name
            assert not re.search(r"\bDROP\b|\bRENAME\b", text, re.IGNORECASE), name
            # The one DO block allowed is the extension-guarded trigram index, whose only effect is its CREATE INDEX.
            if re.match(r"\s*DO\s+\$", text, re.IGNORECASE):
                assert re.search(r"\bIF\s+EXISTS\s*\(SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'\)", text), name
                assert text.count(";") == 2, name
            else:
                assert text.count(";") <= 1, name

    def test_every_statement_is_plain_text(self) -> None:
        """The probe reads only strings: a `psycopg.sql` composition is never skipped, so it locks on every run."""
        composed = [name for name, statement in _schema_statements() if not isinstance(statement, str)]
        assert composed == []

    def test_every_discogs_entity_index_and_column_is_probed(self) -> None:
        """gm-database-schema-3o3j: a re-run must be able to skip each of these and take no lock on the table."""
        statements = dict(_schema_statements())
        for table in ("artists", "labels", "masters", "releases"):
            for index in (f"idx_{table}_updated_at", f"idx_{table}_gm_item_id"):
                assert _noop_probe(statements[index]) == (_INDEX_EXISTS_QUERY, (f"public.{index}",)), index
            for column in ("gm_item_id", "dump_version"):
                probe = _noop_probe(statements[f"{table} add {column} column"])
                assert probe == (_COLUMN_EXISTS_QUERY, (f"public.{table}", column)), column

    def test_genre_and_style_trigram_indexes_are_probed(self) -> None:
        """gm-database-schema-zi7z: the trigram DO blocks must be skippable, or CREATE INDEX takes SHARE on every rerun."""
        statements = dict(_schema_statements())
        for relation in ("genre", "style"):
            index = f"{relation}_name_trgm"
            assert _noop_probe(statements[f"graph.{index} index"]) == (_INDEX_EXISTS_QUERY, (f"graph.{index}",)), index

    def test_a_do_block_with_other_effects_is_never_probed(self) -> None:
        assert _noop_probe("DO $x$ BEGIN CREATE INDEX IF NOT EXISTS i ON graph.t USING GIN (c gin_trgm_ops); DROP TABLE t; END $x$") is None

    def test_multi_clause_alter_is_never_probed(self) -> None:
        assert _noop_probe("ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT, ADD COLUMN IF NOT EXISTS b INT") is None
        assert _noop_probe("ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT, DROP COLUMN b") is None
        assert _noop_probe("ALTER TABLE t ADD COLUMN IF NOT EXISTS a INT") is not None
        assert _noop_probe("DO $x$ BEGIN CREATE INDEX IF NOT EXISTS i ON t (a); END $x$") is None
