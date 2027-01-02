"""PostgreSQL schema definitions for GrooveMap.

Single source of truth for all PostgreSQL tables and indexes.
All statements use IF NOT EXISTS — safe to run on every startup; subsequent
runs are no-ops for already-created schema objects. Schema is only dropped for
an object a decision has retired, always with DROP ... IF EXISTS.

The definitions live in `groovemap_schema.pg`, one module per area (see its docstring); this
module re-exports every one of their names, so `groovemap_schema.postgres` stays the one import
path, and applies them: `_schema_statements()` is the schema in its compatibility-sensitive order.
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any, cast

from groovemap_schema.declared_columns import is_newer, verify_declared_columns
from groovemap_schema.pg._sql import (
    _guarded_triggers,
    _sql_literal,
    _trigger_marker,
)
from groovemap_schema.pg.activity import (
    _ACTIVITY_STATEMENTS,
)
from groovemap_schema.pg.embedding_indexes import (
    _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT,
    _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT,
    _ARTIST_EMBEDDINGS_INDEX_NAME_PATTERN,
    _ARTIST_EMBEDDINGS_VERSION_DELETE_SQL,
    _HNSW_BUILD_MAINTENANCE_WORK_MEM,
    _MAINTENANCE_WORK_MEM_PATTERN,
    _RESET_MAINTENANCE_WORK_MEM,
    ARTIST_EMBEDDINGS_HNSW_INDEX_NAME,
    _artist_embeddings_version_index_create_statement,
    _artist_embeddings_version_index_drop_statement,
    _connection_is_autocommit,
    _set_maintenance_work_mem_statement,
    _sql_string_literal,
    _valid_index_name,
    _valid_maintenance_work_mem,
    _valid_model_version,
    build_artist_embeddings_index,
    build_artist_embeddings_version_index,
    retire_artist_embeddings_version,
)
from groovemap_schema.pg.entities import (
    _ENTITY_TABLES,
    _SPECIFIC_INDEXES,
    _entity_schema_statements,
)
from groovemap_schema.pg.execute import (
    _COLUMN_EXISTS_QUERY,
    _INDEX_EXISTS_QUERY,
    _LOCK_NOT_AVAILABLE_SQLSTATE,
    _NOOP_COLUMN_RE,
    _NOOP_INDEX_RE,
    _NOOP_TRIGRAM_DO_RE,
    _OTHER_ALTER_ACTION_RE,
    SCHEMA_INIT_LOCK_ATTEMPTS,
    SCHEMA_INIT_LOCK_RETRY_PAUSE_S,
    SCHEMA_INIT_LOCK_TIMEOUT_MS,
    SchemaRunCounts,
    _execute_schema_statements,
    _execute_schema_statements_bounded,
    _is_noop_statement,
    _noop_probe,
    _qualified,
)
from groovemap_schema.pg.graph import (
    _GRAPH_STATEMENTS,
    _build_graph_statements,
)
from groovemap_schema.pg.graph_bootstrap import (
    _BOOTSTRAP_COLUMNS,
    _BOOTSTRAP_FILL_ORDER,
    _COUNTER_BOOTSTRAP,
    _COUNTER_COLUMNS,
    _bootstrap_fill_function,
    _bootstrap_fill_source,
    _bootstrap_fill_step,
    _first_year_by_tag,
    _phase0_relation_bodies,
    _refresh_artist_member_of_function,
    _refresh_vertex_degree_function,
    graph_bootstrap_statements,
    phase0_comparison_statements,
)
from groovemap_schema.pg.graph_degree import (
    _PATH_RELATIONS,
    _VERTEX_KIND_NAMES,
    _VERTEX_KINDS,
    _vertex_degree_body,
    _vertex_degree_endpoints,
)
from groovemap_schema.pg.graph_keys import (
    _COMBINED_KEY_RELATIONS,
    _FREE_TEXT_KEY_MIGRATION,
    _FREE_TEXT_KEYS,
    _TWO_HASH_KEY_MIGRATION,
    _free_text_key_index,
    _free_text_key_migration,
    _free_text_key_statements,
    _free_text_lookup_index,
    _FreeTextKey,
    _retired_lookup_index,
    _two_hash_key_migration,
)
from groovemap_schema.pg.graph_paths import (
    _PATH_RELATIONSHIP_TYPES,
    EXPLORE_DEFAULT_HOPS,
    EXPLORE_DEFAULT_ROW_LIMIT,
    EXPLORE_MAX_HOPS,
    EXPLORE_MIN_HOPS,
    PATH_DEFAULT_DEPTH,
    PATH_MAX_DEPTH,
    PATH_MIN_DEPTH,
    PATH_SEEN_RELATION,
    _explore_traversal_function,
    _find_shortest_path_function,
    _path_neighbour_branches,
)
from groovemap_schema.pg.graph_tables import (
    _DERIVED_EDGE_BOOTSTRAP,
    _DERIVED_EDGE_COLUMNS,
    _DERIVED_EDGE_TABLES,
    _DERIVED_EDGES,
    _EDGE_TABLES,
    _ISSUED_ON_KEY_MIGRATION,
    _KEY_RETYPE_MIGRATION,
    _MATERIALIZED_EDGES,
    _MATERIALIZED_VERTICES,
    _RELEASE_ID_DISTINCT_FRACTIONS,
    _TEXT_KEY_RETYPES,
    _TRIGRAM_INDEX,
    _VIEW_TO_TABLE_MIGRATION,
    _counter_table_statements,
    _derived_edge_table_statements,
    _edge_table_statements,
    _graph_relation_statements,
    _key_retype_migration,
    _release_id_distinct_statement,
    _table,
    _table_index,
    _trigram_index,
    _vertex_table_statements,
    _view_to_table_migration,
)
from groovemap_schema.pg.graph_views import (
    _CATALOG_NUMBER,
    _FORMAT_NAMES,
    _GRAPH_SCHEMA_STATEMENT,
    _MUSICBRAINZ_GRAPH_ENTITIES,
    _NATIVE_IDENTITY_JOIN,
    _PG_TRGM_STATEMENT,
    _TAGGED_DOCUMENTS,
    _collection_views,
    _discogs_edge_views,
    _discogs_vertex_views,
    _jsonb_array,
    _musicbrainz_edge_views,
    _musicbrainz_vertex_views,
    _native_identity_join,
    _non_empty,
    _text_array,
    _usable_id,
    _view,
    _xmltodict_array,
)
from groovemap_schema.pg.graph_vocabulary import (
    _COMPANY_SOURCE,
    _COUNTER_BEARING_VERTICES,
    _COUNTER_JOIN_COLUMNS,
    _CREDIT_SOURCE,
    _MEDIA_SOURCE,
    _MEDIUM_QUANTITY,
    _PERSON_NAME_PADDING,
    _TRACK_CREDIT_SOURCE,
    _TRACK_PERFORMER_SOURCE,
    MUSICBRAINZ_RELATIONSHIP_TYPES,
    _counter_vertex_view,
    _counter_views,
    _credit_key_function,
    _credit_role_category_function,
    _credit_views,
    _mb_relationship_type_function,
    _medium_label_function,
    _person_name_padding_class,
    _role_category_branches,
    _strip_person_name_function,
    _text_key_function,
)
from groovemap_schema.pg.identity import (
    _IDENTITY_TABLES,
)
from groovemap_schema.pg.insights import (
    _INSIGHTS_TABLES,
)
from groovemap_schema.pg.ledger import (
    _IDENTITY_LEDGER_STATEMENTS,
    IDENTITY_LEDGER_ROLLBACK_STATEMENTS,
    _ledger_capture_triggers,
    _ledger_density_rebuild,
    _ledger_edition_rows,
    _ledger_item_density,
    _ledger_item_rows,
    _ledger_maintain_function,
    _ledger_rebuild_function,
    _ledger_refresh_function,
    _ledger_request_rebuild_for_new_tables,
    _ledger_retire_matviews,
)
from groovemap_schema.pg.ledger_events import (
    _LEDGER_CAPTURE_TRIGGERS,
    _LEDGER_KINDS,
    _LEDGER_KINDS_SQL,
    _LEDGER_LOCK_KEY,
    _LEDGER_REBUILD_SHARE,
    _LEDGER_REPAIRS,
    _LEDGER_SOURCES,
    _LEDGER_UUID_TEXT,
    IDENTITY_LEDGER_REFRESH_GRANTS,
    IDENTITY_LEDGER_STORES,
    IDENTITY_LEDGER_VIEWS,
    _ledger_capture_functions,
    _ledger_density_select,
    _ledger_edition_events_select,
    _ledger_edition_parents_select,
    _ledger_item_events,
    _ledger_month,
    _ledger_resolved,
    _ledger_verify_function,
    _ledger_work_events_select,
    _ledger_work_summary_select,
)
from groovemap_schema.pg.musicbrainz import (
    _MUSICBRAINZ_INDEXES,
    _MUSICBRAINZ_RETIRED_INDEXES,
    _MUSICBRAINZ_TABLES,
    _relationship_key_function,
    _widen_to_bigint,
)
from groovemap_schema.pg.operations import (
    _OPERATIONS_TABLES,
)
from groovemap_schema.pg.retired_indexes import (
    _RETIRE_BTREE_INDEX,
    _RETIRED_BTREE_INDEXES,
    _UNREAD_INDEX_DROPS,
    _drop_unread_index,
    _retired_btree_index_statements,
)
from groovemap_schema.pg.search import (
    _MASTER_SEARCH,
    _MASTER_SEARCH_STATEMENTS,
    _RELEASE_MEDIA_ATTRIBUTES,
    _RELEASE_SEARCH,
    _RELEASE_SEARCH_STATEMENTS,
    _RELEASE_SEARCH_TRIGGERS,
    _SEARCH_BACKFILL_LOCK_PAUSE_S,
    _SEARCH_TRIGGERS,
    MASTER_SEARCH_INDEX,
    MASTER_SEARCH_ROLLBACK_STATEMENTS,
    MASTER_SEARCH_TABLE,
    MASTER_TITLE_TSVECTOR,
    MASTER_YEAR,
    RELEASE_SEARCH_ATTRIBUTES,
    RELEASE_SEARCH_BACKFILL_LOCK_TIMEOUT,
    RELEASE_SEARCH_INDEX,
    RELEASE_SEARCH_ROLLBACK_STATEMENTS,
    RELEASE_SEARCH_TABLE,
    RELEASE_TITLE_TSVECTOR,
    SEARCH_BACKFILL_LOCK_TIMEOUT,
    _master_year,
    _release_title_tsvector,
    _search_backfill_lock_function,
    _search_backfill_statements,
    _search_backfill_step,
    _search_capture_function,
    _search_capture_functions,
    _search_drift_function,
    _search_partial_capture_function,
    _search_rollback_statements,
    _search_statements,
    _search_triggers,
    _search_upsert,
    _SearchSideTable,
    _title_tsvector,
)
from groovemap_schema.pg.seen_lists import (
    _MB_EXTERNAL_LINK_KEY,
    _MB_RELATIONSHIP_KEY,
    _MUSICBRAINZ_SEEN_ENTITY_TABLES,
    _SEEN_LIST_HASH_KEY_FUNCTION,
    _SEEN_LIST_STATEMENTS,
    _UNKNOWN_SEEN_LIST,
    SEEN_LIST_CLOCK_MARGIN,
    SEEN_LIST_HASH_KEY,
    SEEN_LIST_NOT_INTACT_SQLSTATE,
    SEEN_LIST_REGISTRY,
    SEEN_LIST_ROLLBACK_STATEMENTS,
    SEEN_LIST_SCHEMA,
    SEEN_LISTS,
    _external_link_key_function,
    _seen,
    _seen_keys_count,
    _seen_list_branches,
    _seen_list_intact_function,
    _seen_list_shadow_function,
    _seen_list_stale_function,
    _seen_list_start_function,
    _seen_list_status_function,
    _seen_list_table,
    _SeenList,
)
from groovemap_schema.pg.similarity import (
    _ARTIST_EMBEDDING_RELEASES_CLEAR_CURRENT_SQL,
    _ARTIST_EMBEDDING_RELEASES_CREATE_SQL,
    _ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX,
    _ARTIST_EMBEDDING_RELEASES_IS_CURRENT_QUERY,
    _ARTIST_EMBEDDING_RELEASES_LOCK_SQL,
    _ARTIST_EMBEDDING_RELEASES_STATEMENT,
    _ARTIST_EMBEDDING_RELEASES_VERSION_DELETE_SQL,
    _ARTIST_SIMILAR_ARTISTS_STATEMENT,
    _ARTIST_SIMILAR_ARTISTS_VERSION_DELETE_SQL,
    _ARTIST_SIMILARITY_LIMIT_FUNCTION,
    _ARTIST_SIMILARITY_STATEMENTS,
    _valid_artist_release_reference,
    create_artist_embedding_release,
    publish_artist_embedding_release,
    retire_artist_similar_artists_version,
)
from groovemap_schema.pg.users import (
    _USER_ACCOUNT_TABLES,
    _USER_TABLES,
)
from groovemap_schema.pg.vector_schema import (
    _ARTIST_EMBEDDINGS_MODEL_VERSION_INDEX,
    _ARTIST_EMBEDDINGS_STATEMENT,
    _ARTIST_SIMILARITY_SEQUENCE_GRANT,
    _ARTIST_SIMILARITY_TABLES_GRANT,
    _CAN_CREATE_ROLE_QUERY,
    _CREATE_EMBEDDING_PIPELINE_ROLE_STATEMENT,
    _EMBEDDINGS_TABLE_GRANT,
    _IS_SUPERUSER_QUERY,
    _PIPELINE_ROLE_STATEMENTS,
    _PREPROVISIONED_EXTENSION_STATEMENT_NAMES,
    _ROLE_EXISTS_QUERY,
    _VECTOR_EXTENSION_AVAILABLE_QUERY,
    _VECTOR_EXTENSION_INSTALLED_QUERY,
    _VECTOR_EXTENSION_STATEMENT,
    _VECTOR_SCHEMA_STATEMENTS,
    EMBEDDING_PIPELINE_ROLE,
    VECTOR_EXTENSION,
    _apply_preprovisioned_vector_schema,
    _apply_vector_schema,
    _can_create_role,
    _is_superuser,
    _vector_extension_available,
    _vector_extension_installed,
    _vector_schema_skip_reasons,
)


if TYPE_CHECKING:
    from collections.abc import Iterator


logger = logging.getLogger(__name__)


# A SECURITY DEFINER routine runs with its owner's rights, and PostgreSQL's default
# grants EXECUTE on every new function to PUBLIC. Once `public` is usable by a role
# (see `_PIPELINE_ROLE_STATEMENTS`), that default would let it call the ledger and
# capture functions as the owner. The owner keeps EXECUTE without a grant, and
# trigger functions are not EXECUTE-checked when a trigger fires, so revoking
# PUBLIC's EXECUTE leaves the owner's callers and the triggers working.
#
# This is a catalog sweep, not a list of names, so a SECURITY DEFINER routine added
# later is covered without this module changing. It is limited to routines the
# connecting role owns (the ones this initializer created), so it never tries to
# alter another owner's objects, and it is idempotent: REVOKE of a privilege that is
# already gone is a no-op. It runs on every init, which closes existing databases too.
_REVOKE_DEFINER_EXECUTE_STATEMENT = (
    "SECURITY DEFINER routines: revoke EXECUTE from PUBLIC",
    """
DO $revoke_definer_execute$
DECLARE
    routine record;
BEGIN
    FOR routine IN
        SELECT p.oid::regprocedure AS signature, p.proacl
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.prosecdef
          AND pg_get_userbyid(p.proowner) = current_user
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
    LOOP
        -- A NULL ACL is the default, which grants EXECUTE to PUBLIC. Act only while
        -- PUBLIC still holds it, so a rerun finds nothing to change.
        IF routine.proacl IS NULL OR EXISTS (
            SELECT 1 FROM aclexplode(routine.proacl) a WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'
        ) THEN
            EXECUTE format('REVOKE EXECUTE ON ROUTINE %s FROM PUBLIC', routine.signature);
        END IF;
    END LOOP;
END
$revoke_definer_execute$
""",
)


# ── Which package version applied this schema (gm-database-schema-b7rw) ──
# One row, written after an apply that succeeded and matched the declared columns. A database
# carried no record of the package that last applied it, so drift could not be dated and an
# operator could not tell a database from an older release from one this release had finished.
# `package_version` is the last package to complete an apply; `newest_package_version` is the
# newest one ever to have, which is how an older initializer recognises a rollback (see
# `_apply_schema_under_lock`). A deliberate schema rollback that undoes a newer version's changes
# also deletes this row, or sets `newest_package_version` back to the version it restored.
SCHEMA_VERSION_TABLE = "public.database_schema_version"
_SCHEMA_VERSION_STATEMENT = (
    "public.database_schema_version table",
    """
    CREATE TABLE IF NOT EXISTS public.database_schema_version (
        singleton              BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        package_version        TEXT NOT NULL,
        newest_package_version TEXT NOT NULL,
        applied_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
)
_SCHEMA_VERSION_QUERY = "SELECT newest_package_version FROM public.database_schema_version WHERE singleton"
_RECORD_SCHEMA_VERSION_SQL = """
    INSERT INTO public.database_schema_version (singleton, package_version, newest_package_version, applied_at)
    VALUES (TRUE, %s, %s, pg_catalog.now())
    ON CONFLICT (singleton) DO UPDATE SET
        package_version = EXCLUDED.package_version,
        newest_package_version = EXCLUDED.newest_package_version,
        applied_at = EXCLUDED.applied_at
"""


def _package_version() -> str:
    """This package's version; imported late because the package imports this module first."""
    from groovemap_schema import __version__  # noqa: PLC0415

    return __version__


async def _read_newest_applied_version(cursor: Any) -> str | None:
    """The newest package version recorded as having applied this database, or None."""
    try:
        await cursor.execute(_SCHEMA_VERSION_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.warning("Schema: could not read %s (%s); treating the database as never versioned", SCHEMA_VERSION_TABLE, error)
        return None
    return str(row[0]) if row and row[0] is not None else None


async def _record_applied_version(cursor: Any, version: str, newest: str) -> int:
    """Record `version` as the last package to apply this database; return 1 if that failed."""
    try:
        await cursor.execute(_RECORD_SCHEMA_VERSION_SQL, (version, newest))
    except Exception as error:
        logger.error("❌ Schema: could not record the applied package version in %s: %s", SCHEMA_VERSION_TABLE, error)
        return 1
    logger.info("✅ Schema: recorded package version %s in %s", version, SCHEMA_VERSION_TABLE)
    return 0


async def _verify_and_record(cursor: Any, failure_count: int, counts: SchemaRunCounts | None = None) -> int:
    """After the statements: compare the declared columns with the catalog, then record the version.

    Counts exactly two steps, the drift check and the version record, whatever happens (the record is
    not attempted when anything failed before it), so a run's total is the same from run to run.
    Returns the failures this step adds. The version is recorded only when nothing failed, so the
    row always names a package whose schema the database fully carries. When a newer package has
    already applied this database (a rollback to an older image), drift is reported as warnings and
    the newer version stays recorded as the newest.
    """
    version = _package_version()
    newest = await _read_newest_applied_version(cursor)
    rolled_back_from = newest if newest is not None and is_newer(newest, version) else None
    if rolled_back_from is not None:
        logger.warning(
            "⚠️ Schema: this database was applied by newer package version %s; this is %s, so column drift is reported, not failed",
            rolled_back_from,
            version,
        )
    added = await verify_declared_columns(cursor, rolled_back_from=rolled_back_from)
    if counts is not None:
        # The drift check is one step, so the total does not move with the number of differences it
        # names: it matches (a ✅ line) or fails (the ❌ lines name each difference).
        if added:
            counts.failed += 1
        else:
            counts.succeeded += 1
    if failure_count + added == 0:
        recorded_failed = await _record_applied_version(cursor, version, rolled_back_from or version)
        added += recorded_failed
        if counts is not None:
            counts.failed += recorded_failed
            counts.succeeded += 1 - recorded_failed
    elif counts is not None:
        counts.not_attempted += 1  # the version is recorded only after a clean run; the step is never reached
    return added


# The drift check and the version record: two steps every run reports, beside the statements.
_UNDER_LOCK_STEPS_AFTER_STATEMENTS = 2


def _schema_statements() -> Iterator[tuple[str, str]]:
    """Yield the complete PostgreSQL schema in compatibility-sensitive order."""
    yield from _entity_schema_statements()
    yield from _retired_btree_index_statements()
    yield from _SPECIFIC_INDEXES
    yield from _RELEASE_SEARCH_STATEMENTS
    yield from _MASTER_SEARCH_STATEMENTS
    yield from _USER_TABLES
    yield from _INSIGHTS_TABLES
    yield from _ACTIVITY_STATEMENTS
    yield from _MUSICBRAINZ_TABLES
    yield from _MUSICBRAINZ_INDEXES
    yield from _MUSICBRAINZ_RETIRED_INDEXES
    yield from _SEEN_LIST_STATEMENTS
    yield from _ARTIST_SIMILARITY_STATEMENTS
    yield from _GRAPH_STATEMENTS
    yield from _IDENTITY_LEDGER_STATEMENTS
    yield _SCHEMA_VERSION_STATEMENT
    # Last, so every function and trigger above exists before the sweep runs.
    yield _REVOKE_DEFINER_EXECUTE_STATEMENT


PG_STAT_STATEMENTS_EXTENSION = "pg_stat_statements"
_PG_STAT_STATEMENTS_STATEMENT = (
    "pg_stat_statements extension",
    f"CREATE EXTENSION IF NOT EXISTS {PG_STAT_STATEMENTS_EXTENSION}",
)
_SHARED_PRELOAD_LIBRARIES_QUERY = "SELECT current_setting('shared_preload_libraries')"


async def _pg_stat_statements_preloaded(cursor: Any) -> bool:
    """Return whether the server preloads pg_stat_statements via shared_preload_libraries.

    Without the preload the extension's views fail at query time, so creating it
    would leave a database that looks ready and then errors on first use.
    """
    try:
        await cursor.execute(_SHARED_PRELOAD_LIBRARIES_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read shared_preload_libraries: %s", error)
        return False
    if row is None or row[0] is None:
        return False
    libraries = [name.strip() for name in str(row[0]).split(",")]
    return PG_STAT_STATEMENTS_EXTENSION in libraries


async def _apply_pg_stat_statements(cursor: Any, counts: SchemaRunCounts | None = None) -> int:
    """Create pg_stat_statements in this database when the server can, skipping with a logged reason otherwise.

    Three states, checked in cost order: already installed (nothing to do, so a rerun is a no-op),
    not preloaded by the server (skipped, since the extension's views would error), or preloaded but
    not installed and the connecting role is not a superuser (skipped, since the extension is not
    trusted). A skip is a notice, never a failed schema statement, so the init still succeeds.
    Returns the number of failed statements, as every other schema step does.
    """
    if await _extension_installed(cursor, PG_STAT_STATEMENTS_EXTENSION):
        logger.info("✅ Schema: %s already installed", PG_STAT_STATEMENTS_EXTENSION)
        if counts is not None:
            counts.succeeded += 1
        return 0
    if not await _pg_stat_statements_preloaded(cursor):
        logger.info(
            "⏭️  Skipped %s: the server does not preload it (add it to shared_preload_libraries to enable the query audit)",
            PG_STAT_STATEMENTS_EXTENSION,
        )
        return 0
    if not await _is_superuser(cursor):
        logger.info(
            "⏭️  Skipped %s: the connecting role is not a superuser and the extension is not trusted "
            "(as a superuser, run: CREATE EXTENSION IF NOT EXISTS %s)",
            PG_STAT_STATEMENTS_EXTENSION,
            PG_STAT_STATEMENTS_EXTENSION,
        )
        return 0
    _success, failures = await _execute_schema_statements(cursor, [_PG_STAT_STATEMENTS_STATEMENT], counts)
    return failures


async def _extension_installed(cursor: Any, name: str) -> bool:
    """Return whether the extension `name` is already installed on this database."""
    try:
        await cursor.execute(_VECTOR_EXTENSION_INSTALLED_QUERY, (name,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_extension: %s", error)
        return False
    return bool(row is not None and row[0])


# A retirement is any `DROP TABLE IF EXISTS ...` in the statement list. The guard reads the statements'
# shape, not a list of names, so the next retirement is guarded without anyone remembering to register it.
_DROP_TABLE_RE = re.compile(r"^\s*DROP\s+TABLE\s+IF\s+EXISTS\s+(?P<tables>\w+(?:\.\w+)?(?:\s*,\s*\w+(?:\.\w+)?)*)\s*;?\s*$", re.IGNORECASE)


def _dropped_tables(statement: Any) -> list[str]:
    """Return the schema-qualified tables a plain `DROP TABLE IF EXISTS` statement drops, else an empty list."""
    if not isinstance(statement, str) or not (match := _DROP_TABLE_RE.match(statement)):
        return []
    return [name if "." in name else f"public.{name}" for name in (part.strip() for part in match["tables"].split(","))]


ALLOW_RETIRED_DROP_ENV = "POSTGRES_ALLOW_RETIRED_DROP"


async def _guard_retired_table_drops(
    cursor: Any, statements: list[tuple[str, Any]], *, allow_retired_drop: bool
) -> tuple[list[tuple[str, Any]], int]:
    """Count the rows a retirement drop would delete; keep a drop of a non-empty table only when allowed.

    Returns the statements to run and the number of refused drops. Each refusal counts as a failure, so the
    initializer exits nonzero and the operator sees it; an empty or absent table drops as before. The count
    runs before the drop and is logged at warning level so the deleted row count is on record.
    """
    refused: set[str] = set()
    for statement_name, statement in statements:
        for qualified in _dropped_tables(statement):
            table = qualified.removeprefix("public.")
            try:
                await cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (qualified,))
                row = await cursor.fetchone()
                if not (row and row[0] is True):
                    continue
                await cursor.execute(f"SELECT count(*) FROM {qualified}")  # noqa: S608 -- a name the statement list itself holds
                count_row = await cursor.fetchone()
                rows = int(count_row[0]) if count_row else 0
            except Exception as error:
                logger.error("❌ Schema: could not count rows in retired table %s (%s); not dropping it", table, error)
                refused.add(statement_name)
                continue
            if rows == 0:
                continue
            if allow_retired_drop:
                logger.warning("⚠️ Schema: dropping retired table %s with %d row(s) (%s is set)", table, rows, ALLOW_RETIRED_DROP_ENV)
            else:
                logger.error(
                    "❌ Schema: retired table %s still holds %d row(s); not dropping it. Back it up or confirm "
                    "the rows can be rebuilt or are held elsewhere, then re-run with %s=true to drop it.",
                    table,
                    rows,
                    ALLOW_RETIRED_DROP_ENV,
                )
                refused.add(statement_name)
    kept = [item for item in statements if item[0] not in refused]
    return kept, len(refused)


# ── One initializer at a time ──
# Two initializers started together (a restart loop, two replicas, a manual run during a deploy)
# used to apply the same statements to one catalog at once. `IF NOT EXISTS` is not a guard against
# that: both sessions see the object missing, both create it, and the loser fails on the catalog's
# unique index (`pg_type_typname_nsp_index`, `pg_class_relname_nsp_index`, `tuple concurrently
# updated`). Three initializers against an empty database all exited 1 with 230-254 failures each.
# The apply therefore holds one session advisory lock for its whole run, so a second initializer
# waits for the first and then finds every object present. An advisory lock is scoped to the
# current database and queues only other takers of the same key, never a reader or writer of a
# table, so the wait blocks nothing but the second initializer. It needs a session connection
# (direct or a session-mode pooler), as the init's session `lock_timeout` already does.
SCHEMA_INIT_APPLY_LOCK_KEY = "groovemap:schema-init"
# How long an initializer waits for another to finish before it gives up and exits nonzero. A first
# apply takes seconds; an upgrade that builds an index on a loaded table can take minutes.
SCHEMA_INIT_APPLY_LOCK_WAIT_MS = 15 * 60 * 1000
_APPLY_TRY_LOCK_QUERY = "SELECT pg_catalog.pg_try_advisory_lock(pg_catalog.hashtextextended(%s, 0))"
_APPLY_LOCK_QUERY = "SELECT pg_catalog.pg_advisory_lock(pg_catalog.hashtextextended(%s, 0))"
_APPLY_UNLOCK_QUERY = "SELECT pg_catalog.pg_advisory_unlock(pg_catalog.hashtextextended(%s, 0))"


async def _acquire_apply_lock(cursor: Any, *, wait_ms: int) -> bool:
    """Take the session advisory lock that serializes schema initializers; return whether it is held.

    Tries once without waiting, so the usual lone run logs nothing extra. If another initializer
    holds the lock, waits for it under a `lock_timeout` of `wait_ms` (the server applies
    `lock_timeout` to advisory lock waits too) and logs how long the wait took. A timeout or any
    other error returns False: the caller applies nothing and reports failure.
    """
    try:
        await cursor.execute(_APPLY_TRY_LOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
        row = await cursor.fetchone()
        if row and row[0] is True:
            return True
        logger.warning(
            "⏳ Schema: another initializer is applying the schema to this database; waiting up to %d s for it to finish",
            wait_ms // 1000,
        )
        started = time.perf_counter()
        # A lock_timeout of 0 means "wait forever", so a zero or negative wait is clamped to 1 ms.
        await cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{max(int(wait_ms), 1)}ms",))
        await cursor.execute(_APPLY_LOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
    except Exception as error:
        if getattr(error, "sqlstate", None) == _LOCK_NOT_AVAILABLE_SQLSTATE:
            logger.error(
                "❌ Schema: another initializer was still applying the schema after %d s; nothing was applied. "
                "Check for a stuck initializer (pg_locks, locktype 'advisory') and run the init again.",
                wait_ms // 1000,
            )
        else:
            logger.error("❌ Schema: could not take the schema-init lock (%s); nothing was applied", error)
        return False
    logger.info("✅ Schema: the other initializer finished after %.1f s; applying (expected: every object present)", time.perf_counter() - started)
    return True


async def _release_apply_lock(cursor: Any) -> None:
    """Release the schema-init lock before the connection goes back to the pool."""
    try:
        await cursor.execute(_APPLY_UNLOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.warning("Schema: could not release the schema-init lock (%s); it ends with the session", error)
        return
    if not (row and row[0] is True):
        logger.warning("Schema: the schema-init lock was not held at release; the connection may not be a single session")


async def create_postgres_schema(
    pool: Any,
    *,
    preprovisioned: bool = False,
    allow_retired_drop: bool = False,
    lock_timeout_ms: int = SCHEMA_INIT_LOCK_TIMEOUT_MS,
    lock_attempts: int = SCHEMA_INIT_LOCK_ATTEMPTS,
    apply_lock_wait_ms: int = SCHEMA_INIT_APPLY_LOCK_WAIT_MS,
) -> int:
    """Create all PostgreSQL tables and indexes; return the number of steps that did not complete.

    The count is `SchemaRunCounts.unfinished` (failed plus never attempted); see `apply_postgres_schema`
    for the full tally.

    With `preprovisioned=True` the operator owns the cluster-level objects: no
    `CREATE EXTENSION` or `CREATE ROLE` is issued (see `_apply_preprovisioned_vector_schema`).

    Safe to call on every startup; all statements use IF NOT EXISTS so
    subsequent calls are no-ops for already-created schema objects. Safe to call from
    several initializers at once: the apply holds a session advisory lock on this database
    (`SCHEMA_INIT_APPLY_LOCK_KEY`), so a second caller waits for the first and then finds
    every object present instead of racing it on the catalog. The vector
    extension, the artist embedding table, and the embedding pipeline role are
    applied last, each skipped with a
    logged reason when its own guard is closed; see `_apply_vector_schema`.
    The artist embeddings HNSW index is deliberately *not* applied here --
    building it needs a temporary `maintenance_work_mem` bump this one-shot,
    unattended initializer must never decide to make on its own; see
    `build_artist_embeddings_index`.

    Args:
        pool: An AsyncPostgreSQLPool instance (from common.postgres_resilient).
        preprovisioned: The operator owns cluster-level objects.
        lock_timeout_ms: How long one statement may wait for a lock before it is retried.
        lock_attempts: Attempts per statement before the init stops and reports it.
        allow_retired_drop: Permit dropping a retired table (`queue_metrics`, `service_health_metrics`)
            that still holds rows. Off by default: such a drop is refused and counted as a failure.
        apply_lock_wait_ms: How long to wait for another initializer that holds the schema-init lock.

    Returns:
        Number of failed schema statements plus declared columns the catalog does not match, plus the
        statements never attempted because the run stopped (0 means
        every statement succeeded and every declared column has its declared type, nullability and
        default; see `groovemap_schema.declared_columns`). Every statement counts as not attempted when
        the schema-init lock could not be taken, and the later statements do when one could not get its lock. Apart from waiting up to `apply_lock_wait_ms`
        for another initializer, the init never waits on another transaction for longer than
        `lock_timeout_ms * lock_attempts` plus the pauses.
    """
    return (
        await apply_postgres_schema(
            pool,
            preprovisioned=preprovisioned,
            allow_retired_drop=allow_retired_drop,
            lock_timeout_ms=lock_timeout_ms,
            lock_attempts=lock_attempts,
            apply_lock_wait_ms=apply_lock_wait_ms,
        )
    ).unfinished


async def apply_postgres_schema(
    pool: Any,
    *,
    preprovisioned: bool = False,
    allow_retired_drop: bool = False,
    lock_timeout_ms: int = SCHEMA_INIT_LOCK_TIMEOUT_MS,
    lock_attempts: int = SCHEMA_INIT_LOCK_ATTEMPTS,
    apply_lock_wait_ms: int = SCHEMA_INIT_APPLY_LOCK_WAIT_MS,
) -> SchemaRunCounts:
    """Apply the schema as `create_postgres_schema` does and return the run's one tally.

    Every step the run reports (each statement, the vector, role, grant and extension steps, the
    refused drops, the drift check and the version record) is counted once, so
    `succeeded + failed + not_attempted == total` and `total` equals the `✅ Schema:` plus `❌` lines.
    """
    logger.info("🔧 Creating PostgreSQL schema (tables and indexes)...")
    counts = SchemaRunCounts()

    async with pool.connection() as conn:
        await conn.set_autocommit(True)
        # psycopg async cursor types are not fully inferred by mypy
        async with conn.cursor() as cursor_cm:
            cursor = cast("Any", cursor_cm)
            statements = list(_schema_statements())
            if preprovisioned:
                statements = [item for item in statements if item[0] not in _PREPROVISIONED_EXTENSION_STATEMENT_NAMES]
            # Everything below, the retired-table row counts included, runs as the only initializer
            # on this database; see SCHEMA_INIT_APPLY_LOCK_KEY.
            if not await _acquire_apply_lock(cursor, wait_ms=apply_lock_wait_ms):
                await _reset_lock_timeout(cursor)
                counts.not_attempted += len(statements) + _UNDER_LOCK_STEPS_AFTER_STATEMENTS
            else:
                try:
                    await _apply_schema_under_lock(
                        cursor,
                        statements,
                        preprovisioned=preprovisioned,
                        allow_retired_drop=allow_retired_drop,
                        lock_timeout_ms=lock_timeout_ms,
                        lock_attempts=lock_attempts,
                        counts=counts,
                    )
                finally:
                    await _release_apply_lock(cursor)

    logger.info(f"✅ PostgreSQL schema creation complete: {counts.summary()}")
    return counts


async def _reset_lock_timeout(cursor: Any) -> None:
    """Reset the session `lock_timeout`; the next borrower of the pooled connection must not inherit it."""
    try:
        await cursor.execute("RESET lock_timeout")
    except Exception as error:
        logger.warning("Schema: could not reset lock_timeout (%s)", error)


async def _apply_schema_under_lock(
    cursor: Any,
    statements: list[tuple[str, Any]],
    *,
    preprovisioned: bool,
    allow_retired_drop: bool,
    lock_timeout_ms: int,
    lock_attempts: int,
    counts: SchemaRunCounts,
) -> int:
    """Apply the schema while holding the schema-init lock, recording every step in `counts`.

    Returns the number of failed steps, as `create_postgres_schema` always has: statements that were
    never attempted because the run stopped are in `counts.not_attempted`, not in this number.
    """
    statements, refused_drops = await _guard_retired_table_drops(cursor, statements, allow_retired_drop=allow_retired_drop)
    try:
        await cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{int(lock_timeout_ms)}ms",))
    except Exception as error:
        logger.warning("Schema: could not set lock_timeout (%s); statements may wait for locks", error)
    try:
        # A refused drop was taken out of `statements`; it is a failed step of this run all the same.
        counts.failed += refused_drops
        _success, bounded_failures = await _execute_schema_statements_bounded(
            cursor,
            statements,
            lock_timeout_ms=lock_timeout_ms,
            attempts=lock_attempts,
            retry_pause_s=SCHEMA_INIT_LOCK_RETRY_PAUSE_S,
            counts=counts,
        )
        failure_count = refused_drops + bounded_failures - counts.not_attempted
        if preprovisioned:
            failure_count += await _apply_preprovisioned_vector_schema(cursor, counts)
        else:
            failure_count += await _apply_vector_schema(cursor, counts)
            failure_count += await _apply_pg_stat_statements(cursor, counts)
        # Exit 0 is deployment's readiness signal, so it has to mean the database matches this schema,
        # not only that no statement raised: an idempotent rerun leaves a hand-altered column as it is.
        failure_count += await _verify_and_record(cursor, failure_count + counts.not_attempted, counts)
    finally:
        await _reset_lock_timeout(cursor)
    return failure_count
