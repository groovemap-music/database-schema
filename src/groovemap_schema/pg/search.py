"""The release and master title search side tables (gm-database-schema-fi4a, -nu0c)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from groovemap_schema.pg._sql import _guarded_triggers, _sql_literal


if TYPE_CHECKING:
    from collections.abc import Callable


# ── Title search side tables (gm-database-schema-fi4a, gm-database-schema-nu0c) ──
# Ranking a common title term ("love": 497k of 19.6M releases on lux) had to compute
# `to_tsvector` for every match, which detoasts the whole `releases.data` document per match
# (about 4.7 buffers each, 54 GB of toast). `public.release_search` stores that vector, one
# narrow row per release, so a ranking reads the side table and touches `releases` only for
# the rows that survive its LIMIT. A side table rather than a column on `releases`: adding
# and filling a column rewrites every release row (19.6M new tuples, each inserted into every
# index on `releases`), while the side table is created empty and filled without writing to
# `releases` at all. See docs/architecture/search.md, "Release title search vector".
# `public.master_search` is the same design for `masters` (gm-database-schema-nu0c), carrying
# the master's year for the decade facet as well; see "Master title search vector".
#
# Each side table is declared once, as a `_SearchSideTable`, and every statement below is
# generated from that declaration, so the two tables share one implementation. A carried
# column is always its expression over the entity row (its `data`, or for release_search's
# media columns its `media`). Triggers on the entity table keep it current, so no loader changes:
#
# - insert: one set-based upsert per statement over its transition table;
# - update: per row, and only when the statement sets one of `watched` (`data_id` or `data`).
#   The loader's `updated_at` refresh of every unchanged record and its media and identity
#   backfills set neither, so they pay nothing here. A statement trigger cannot name columns
#   and would recompute, and detoast, every one of those rows;
# - delete: one set-based delete per statement (the loader's stale-row purge);
# - truncate: empties the side table;
# - a `partial` update: per row, when a statement changes one other entity column (the
#   loader's `media` backfill), rewriting only the carried columns computed from it, so it
#   never detoasts `data`.
#
# The capture functions are SECURITY DEFINER, so a role that may write the entity table needs
# no grant on its side table. Existing rows are filled by `CALL public.<side>_backfill()`, which
# the operator runs once; the initializer does not, because on lux it reads every document
# once, about a quarter of an hour for releases (see the architecture notes).


@dataclass(frozen=True)
class _SearchSideTable:
    """One title search side table: `public.<name>`, one row per row of `public.<source>`.

    `columns` are (name, declaration, expression) for every column after the key. The first
    is the TSVECTOR the GIN index covers. Each expression maps the alias of an entity row to
    that column's value computed from the row, and is the only definition of the value: the
    triggers, the backfill and the drift check all use it.

    `reads` names the entity columns other than `data_id` and `data` the expressions read.

    `added` names the carried columns a deployed table may predate. Each gets an `ALTER TABLE
    ... ADD COLUMN IF NOT EXISTS`, which the initializer skips, taking no lock, once the column
    exists, and which must therefore declare a nullable column. The backfill fills them.

    `partial` is (entity column, carried columns): a fifth row trigger, fired only when an
    UPDATE changes that entity column, rewrites just those carried columns, which must be
    computed from that entity column alone. The update trigger on `watched` still rewrites
    every carried column.
    """

    source: str
    name: str
    key: str
    index: str
    columns: tuple[tuple[str, str, Callable[[str], str]], ...]
    watched: str = "data_id, data"
    reads: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    partial: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def triggers(self) -> tuple[str, ...]:
        """Return every capture trigger's operation: the four, then one `update_<column>` per partial."""
        return (*_SEARCH_TRIGGERS, *(f"update_{column}" for column, _carried in self.partial))

    @property
    def column_names(self) -> str:
        return ", ".join(column for column, _declaration, _expression in self.columns)

    def rows(self, select: str, *, alias: str) -> str:
        """Return a FROM item, ALIAS, of the rows SELECT reads, each row's `data` detoasted once.

        SELECT is the FROM and WHERE of a query over entity rows, or `NULL` to read a trigger's
        `NEW`. Every `->` or `->>` over a toasted `data` detoasts the whole document again, so
        carried columns that read several of its keys would read each document once per key
        (four times for release_search, a quarter of its backfill). `data #> '{}'` hands back
        the detoasted document unchanged, and OFFSET 0 keeps the planner from inlining it into
        every reference.
        """
        if select == "NULL":
            columns = ", ".join(("NEW.data_id AS data_id", "NEW.data #> '{}' AS data", *(f"NEW.{column} AS {column}" for column in self.reads)))
            return f"(SELECT {columns} OFFSET 0) AS {alias}"
        columns = ", ".join(("data_id", "data #> '{}' AS data", *self.reads))
        return f"(SELECT {columns} {select} OFFSET 0) AS {alias}"

    def values(self, row: str) -> str:
        """Return every carried column's expression over the entity row or alias ROW."""
        return ", ".join(expression(row) for _column, _declaration, expression in self.columns)

    def differs(self, stored: str, computed: str) -> str:
        """Return the condition that the side row STORED differs from COMPUTED, a row or the values."""
        if len(self.columns) == 1:
            return f"{stored}.{self.columns[0][0]} IS DISTINCT FROM {computed}"
        return f"({', '.join(f'{stored}.{column}' for column, _declaration, _expression in self.columns)}) IS DISTINCT FROM ({computed})"


_SEARCH_TRIGGERS = ("insert", "update", "delete", "truncate")

# The backfill's lock wait, and its pause before trying again. A batch waits at most this long
# for a writer of the side table to commit, so a long transaction that wrote an entity row
# never queues every later loader statement behind the backfill.
SEARCH_BACKFILL_LOCK_TIMEOUT = "500ms"
_SEARCH_BACKFILL_LOCK_PAUSE_S = 0.5


def _title_tsvector(row: str) -> str:
    """Return the title vector over the `data` of the row or alias ROW."""
    return f"to_tsvector('english', COALESCE({row}.data->>'title', ''))"


def _search_upsert(table: _SearchSideTable) -> str:
    """Return the ON CONFLICT clause of a capture upsert, which rewrites a row only when it changed."""
    names = [column for column, _declaration, _expression in table.columns]
    if len(names) == 1:
        changed = f"{table.name}.{names[0]} IS DISTINCT FROM EXCLUDED.{names[0]}"
    else:
        changed = f"({', '.join(f'{table.name}.{name}' for name in names)}) IS DISTINCT FROM ({', '.join(f'EXCLUDED.{name}' for name in names)})"
    assignments = ", ".join(f"{name} = EXCLUDED.{name}" for name in names)
    return f"ON CONFLICT ({table.key}) DO UPDATE SET {assignments} WHERE {changed}"


def _search_capture_function(table: _SearchSideTable, event: str, body: str) -> tuple[str, str]:
    """Return a SECURITY DEFINER capture function that acts only as a trigger on the entity table.

    A trigger function cannot be called, but any role that may create a table could attach it
    to one and have it write, or truncate, the side table as its owner. So it refuses to run
    on any other table, and PUBLIC loses EXECUTE: creating a trigger needs EXECUTE, firing one
    does not, so the loaders' writes to the entity table are unaffected.
    """
    name = f"{table.name}_capture_{event}"
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS ${name}$
BEGIN
    IF TG_TABLE_SCHEMA <> 'public' OR TG_TABLE_NAME <> '{table.source}' THEN
        RAISE EXCEPTION '{name} fires only on public.{table.source}, not on %.%', TG_TABLE_SCHEMA, TG_TABLE_NAME;
    END IF;
{body}
    RETURN NULL;
END
${name}$;
REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC
""",
    )


def _search_capture_functions(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return the four capture functions, inserted, updated, deleted and truncated."""
    upsert = _search_upsert(table)
    return [
        _search_capture_function(
            table,
            "inserted",
            f"""    INSERT INTO public.{table.name} ({table.key}, {table.column_names})
    SELECT n.data_id, {table.values("n")} FROM {table.rows("FROM new_rows", alias="n")}
    {upsert};""",  # noqa: S608 -- composed of module constants only
        ),
        _search_capture_function(
            table,
            "updated",
            f"""    IF NEW.data_id IS DISTINCT FROM OLD.data_id THEN
        DELETE FROM public.{table.name} WHERE {table.key} = OLD.data_id;
    END IF;
    INSERT INTO public.{table.name} ({table.key}, {table.column_names})
    SELECT n.data_id, {table.values("n")} FROM {table.rows("NULL", alias="n")}
    {upsert};""",  # noqa: S608 -- composed of module constants only
        ),
        _search_capture_function(table, "deleted", f"    DELETE FROM public.{table.name} AS s USING old_rows AS o WHERE s.{table.key} = o.data_id;"),  # noqa: S608 -- module constants only
        _search_capture_function(table, "truncated", f"    TRUNCATE public.{table.name};"),
        *(_search_partial_capture_function(table, column, carried) for column, carried in table.partial),
    ]


def _search_partial_capture_function(table: _SearchSideTable, column: str, carried: tuple[str, ...]) -> tuple[str, str]:
    """Return the capture function rewriting only CARRIED, the columns computed from entity COLUMN.

    It reads NEW's COLUMN and nothing else of the row, so an UPDATE that changes only that
    column never detoasts `data`. A release with no side row yet (before the backfill reaches
    it) is left for the backfill; the update trigger on `watched` rewrites these columns too.
    """
    expressions = {name: expression for name, _declaration, expression in table.columns}
    assignments = ", ".join(f"{name} = {expressions[name]('NEW')}" for name in carried)
    stored = ", ".join(f"s.{name}" for name in carried)
    computed = ", ".join(expressions[name]("NEW") for name in carried)
    changed = f"s.{carried[0]} IS DISTINCT FROM {computed}" if len(carried) == 1 else f"({stored}) IS DISTINCT FROM ({computed})"
    return _search_capture_function(
        table,
        f"{column}_updated",
        f"""    UPDATE public.{table.name} AS s SET {assignments}
    WHERE s.{table.key} = NEW.data_id AND {changed};""",  # noqa: S608 -- composed of module constants only
    )


def _search_backfill_lock_function(table: _SearchSideTable) -> tuple[str, str]:
    """Return the function a backfill batch takes its lock with, waiting in bounded tries.

    SHARE on the side table conflicts with the ROW EXCLUSIVE every capture trigger takes to
    write it, and with nothing a reader takes. Holding it, a batch never waits on a trigger's
    uncommitted row, which is what deadlocked an unlocked backfill against a concurrent load,
    and no trigger can change a row's values between the batch's read and its commit, so the
    batch writes exactly what the triggers would. A trigger waits at most one batch.
    The lock is held to the end of the caller's transaction.
    """
    name = f"{table.name}_backfill_lock"
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}()
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
SET lock_timeout = {_sql_literal(SEARCH_BACKFILL_LOCK_TIMEOUT)}
AS ${name}$
BEGIN
    LOOP
        BEGIN
            LOCK TABLE public.{table.name} IN SHARE MODE;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            PERFORM pg_catalog.pg_sleep({_SEARCH_BACKFILL_LOCK_PAUSE_S});
        END;
    END LOOP;
END
${name}$;
REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC
""",
    )


def _search_backfill_step(name: str, signature: str, returns: str, body: str) -> tuple[str, str]:
    """Return one backfill step: a function holding all of a batch's SQL, with a pinned search_path.

    The procedure cannot pin its own search_path (a procedure with a SET clause cannot COMMIT),
    so it runs no SQL of its own beyond calling these. SECURITY INVOKER: the caller writes as
    themselves. PUBLIC loses EXECUTE; only the schema owner runs a backfill.
    """
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}({signature})
RETURNS {returns}
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS ${name}$
{body}
${name}$;
REVOKE ALL ON FUNCTION public.{name}({", ".join(argument.split()[1] for argument in signature.split(", ")) if signature else ""}) FROM PUBLIC
""",
    )


def _search_backfill_statements(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return the procedure that fills the side table for the entity rows already there, and its steps.

    Two passes of short transactions, each holding `<side>_backfill_lock()`, so no snapshot is
    held for hours, the only lock on the entity table is the ACCESS SHARE of a read, and a
    concurrent load is never lost or overwritten:

    1. Physical batches of `batch_pages` heap pages (a TID range scan), committed one by one.
       Reading in heap order reads the toast in the order it was written, which is what makes
       the pass fast. `first_page` resumes an interrupted run from its last progress notice.
       It upserts, rewriting a side row only when one of its values differs from the entity
       row's, so it also fills columns added to a populated table (`added`) and repairs stale
       rows. That cannot overwrite a newer trigger write: the batch reads after taking its
       lock, so it sees every committed trigger write's entity row, and a trigger still to run
       waits for the batch and writes after it.
    2. The rows still missing, found by one read-only anti-join and added in batches. A row
       moved by an update that sets neither `data_id` nor `data` (the loader's `updated_at`
       refresh) fires no trigger and may have moved behind pass 1; one statement's snapshot
       sees every row exactly once, wherever it is.

    The procedure is SECURITY INVOKER with no SET clause, which it needs to COMMIT. Every
    statement that names a function or an operator runs in a step function with a pinned
    search_path, so a schema on the caller's search_path cannot substitute its own `to_tsvector`
    or `->>`. Run it with CALL outside a transaction block.
    """
    side, source, key = table.name, table.source, table.key
    missing = f"{side}_missing"
    pages = _search_backfill_step(
        f"{side}_backfill_pages",
        "first_page bigint, page_count integer",
        "void",
        f"""BEGIN
    PERFORM public.{side}_backfill_lock();
    INSERT INTO public.{side} ({key}, {table.column_names})
    SELECT r.data_id, {table.values("r")}
    FROM {table.rows(f"FROM public.{source} WHERE ctid >= format('(%s,0)', first_page)::tid AND ctid < format('(%s,0)', first_page + page_count)::tid", alias="r")}
    {_search_upsert(table)};
END""",  # noqa: S608 -- composed of module constants only
    )
    find_missing = _search_backfill_step(
        f"{side}_backfill_find_missing",
        "",
        "bigint",
        f"""BEGIN
    IF to_regclass('pg_temp.{missing}') IS NOT NULL THEN
        DROP TABLE IF EXISTS pg_temp.{missing};
    END IF;
    CREATE TEMPORARY TABLE {missing} AS
    SELECT r.data_id FROM public.{source} AS r
    WHERE NOT EXISTS (SELECT 1 FROM public.{side} AS s WHERE s.{key} = r.data_id);
    RETURN (SELECT count(*) FROM pg_temp.{missing});
END""",  # noqa: S608 -- composed of module constants only
    )
    add_missing = _search_backfill_step(
        f"{side}_backfill_add_missing",
        "batch_rows integer",
        "boolean",
        f"""BEGIN
    PERFORM public.{side}_backfill_lock();
    WITH batch AS (
        DELETE FROM pg_temp.{missing}
        WHERE ctid IN (SELECT ctid FROM pg_temp.{missing} LIMIT batch_rows)
        RETURNING data_id
    )
    INSERT INTO public.{side} ({key}, {table.column_names})
    SELECT r.data_id, {table.values("r")}
    FROM {table.rows(f"FROM public.{source} WHERE data_id IN (SELECT data_id FROM batch)", alias="r")}
    ON CONFLICT ({key}) DO NOTHING;
    IF EXISTS (SELECT 1 FROM pg_temp.{missing}) THEN
        RETURN true;
    END IF;
    DROP TABLE IF EXISTS pg_temp.{missing};
    RETURN false;
END""",  # noqa: S608 -- composed of module constants only
    )
    procedure = f"""
CREATE OR REPLACE PROCEDURE public.{side}_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)
LANGUAGE plpgsql
AS ${side}_backfill$
DECLARE
    pages bigint := pg_catalog.pg_relation_size('public.{source}'::pg_catalog.regclass) / pg_catalog.current_setting('block_size')::bigint;
    page bigint := first_page;
    batches bigint := 0;
    missing bigint;
    more boolean := true;
BEGIN
    IF batch_pages IS NULL OR batch_pages < 1 THEN
        RAISE EXCEPTION 'batch_pages must be positive, not %', batch_pages;
    END IF;
    WHILE page < pages LOOP
        PERFORM public.{side}_backfill_pages(page, batch_pages);
        page := page + batch_pages;
        COMMIT;
        batches := batches + 1;
        IF pg_catalog.mod(batches, 100) = 0 THEN
            RAISE NOTICE '{side} backfill: % of % heap pages read', page, pages;
        END IF;
    END LOOP;
    missing := public.{side}_backfill_find_missing();
    COMMIT;
    WHILE more LOOP
        more := public.{side}_backfill_add_missing(10000);
        COMMIT;
    END LOOP;
    RAISE NOTICE '{side} backfill: % heap pages read, % {source} added after them', pages, missing;
END
${side}_backfill$;
REVOKE ALL ON PROCEDURE public.{side}_backfill(integer, bigint) FROM PUBLIC
"""
    return [pages, find_missing, add_missing, (f"{side}_backfill procedure", procedure)]


def _search_drift_function(table: _SearchSideTable) -> tuple[str, str]:
    """Return the function counting how far the side table is from its entity table.

    `missing` and `orphaned` read only keys. `stale` recomputes every row's values, so it reads
    every document: as long as the backfill's first pass, and run on purpose, after a backfill.
    """
    side, source, key = table.name, table.source, table.key
    return (
        f"{side}_drift function",
        f"""
CREATE OR REPLACE FUNCTION public.{side}_drift()
RETURNS TABLE (missing bigint, orphaned bigint, stale bigint)
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS ${side}_drift$
SELECT (SELECT count(*) FROM public.{source} AS r
        WHERE NOT EXISTS (SELECT 1 FROM public.{side} AS s WHERE s.{key} = r.data_id)),
       (SELECT count(*) FROM public.{side} AS s
        WHERE NOT EXISTS (SELECT 1 FROM public.{source} AS r WHERE r.data_id = s.{key})),
       (SELECT count(*) FROM {table.rows(f"FROM public.{source}", alias="r")} JOIN public.{side} AS s ON s.{key} = r.data_id
        WHERE {table.differs("s", table.values("r"))})
${side}_drift$
""",  # noqa: S608 -- composed of module constants only
    )


def _search_triggers(table: _SearchSideTable) -> tuple[str, str]:
    """Return the guarded statement creating the capture triggers on the entity table.

    Guarded, as the identity ledger's are, so a reapply takes no lock on the entity table. The
    first apply, and the first after a trigger's definition changes, drops and recreates just
    the triggers that differ (`_guarded_triggers`) under SHARE ROW EXCLUSIVE on it, for the
    milliseconds the CREATEs take:
    readers are not blocked, writers wait. It runs under the initializer's lock timeout and
    retries rather than queueing every writer behind a long transaction.
    """
    side, source = table.name, table.source
    relation = f"public.{source}"
    # Named update_<column>, so it sorts, and fires, after the update trigger: when one statement
    # sets both, the update trigger has already written these columns and this one writes nothing.
    partials = [
        (
            f"{side}_capture_update_{column}",
            f"CREATE TRIGGER {side}_capture_update_{column} AFTER UPDATE OF {column} ON {relation} "
            f"FOR EACH ROW WHEN (OLD.{column} IS DISTINCT FROM NEW.{column}) EXECUTE FUNCTION public.{side}_capture_{column}_updated();",
        )
        for column, _carried in table.partial
    ]
    return (
        f"{source} {side} capture triggers",
        _guarded_triggers(
            relation,
            [
                (
                    f"{side}_capture_insert",
                    f"CREATE TRIGGER {side}_capture_insert AFTER INSERT ON {relation} "
                    f"REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_inserted();",
                ),
                (
                    f"{side}_capture_update",
                    f"CREATE TRIGGER {side}_capture_update AFTER UPDATE OF {table.watched} ON {relation} "
                    f"FOR EACH ROW EXECUTE FUNCTION public.{side}_capture_updated();",
                ),
                (
                    f"{side}_capture_delete",
                    f"CREATE TRIGGER {side}_capture_delete AFTER DELETE ON {relation} "
                    f"REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_deleted();",
                ),
                (
                    f"{side}_capture_truncate",
                    f"CREATE TRIGGER {side}_capture_truncate AFTER TRUNCATE ON {relation} "
                    f"FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_truncated();",
                ),
                *partials,
            ],
            tag=f"{side}_triggers",
        ),
    )


def _search_statements(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return every statement of one side table, in the order they must run.

    The table and its index first, then the functions, and the triggers that call them last.
    """
    width = max(len(name) for name in (table.key, *(column for column, _declaration, _expression in table.columns)))
    columns = ",\n".join(
        f"            {name:<{width}} {declaration}"
        for name, declaration in ((table.key, "VARCHAR  PRIMARY KEY"), *((column, declaration) for column, declaration, _expression in table.columns))
    )
    vector = table.columns[0][0]
    declarations = {name: declaration for name, declaration, _expression in table.columns}
    return [
        (f"{table.name} table", f"CREATE TABLE IF NOT EXISTS public.{table.name} (\n{columns}\n        )"),
        *(
            (f"{table.name}.{column} column", f"ALTER TABLE public.{table.name} ADD COLUMN IF NOT EXISTS {column} {declarations[column]}")
            for column in table.added
        ),
        (table.index, f"CREATE INDEX IF NOT EXISTS {table.index} ON public.{table.name} USING GIN ({vector})"),
        *_search_capture_functions(table),
        _search_backfill_lock_function(table),
        *_search_backfill_statements(table),
        _search_drift_function(table),
        _search_triggers(table),
    ]


def _search_rollback_statements(table: _SearchSideTable) -> tuple[str, ...]:
    """Return the statements removing everything `_search_statements` creates, in order.

    Nothing here touches an entity row; dropping the triggers takes the same brief lock
    creating them did.
    """
    side, source = table.name, table.source
    events = ("inserted", "updated", "deleted", "truncated", *(f"{column}_updated" for column, _carried in table.partial))
    return (
        *(f"DROP TRIGGER IF EXISTS {side}_capture_{operation} ON public.{source}" for operation in table.triggers),
        *(f"DROP FUNCTION IF EXISTS public.{side}_capture_{event}()" for event in events),
        f"DROP FUNCTION IF EXISTS public.{side}_drift()",
        f"DROP PROCEDURE IF EXISTS public.{side}_backfill(integer, bigint)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_pages(bigint, integer)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_find_missing()",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_add_missing(integer)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_lock()",
        f"DROP TABLE IF EXISTS public.{side}",
    )


# ── Release title search vector (gm-database-schema-fi4a) ──
# The vector is `RELEASE_TITLE_TSVECTOR` of the release's `data`, always: the expression
# `idx_releases_fts` indexes, so ranks and their order are unchanged.
RELEASE_SEARCH_TABLE = "public.release_search"
RELEASE_SEARCH_INDEX = "idx_release_search_title_tsv"
RELEASE_TITLE_TSVECTOR = "to_tsvector('english', COALESCE(data->>'title', ''))"
_RELEASE_SEARCH_TRIGGERS = _SEARCH_TRIGGERS
RELEASE_SEARCH_BACKFILL_LOCK_TIMEOUT = SEARCH_BACKFILL_LOCK_TIMEOUT
_release_title_tsvector = _title_tsvector


# ── Release search facet and filter attributes (gm-database-schema-1sle) ──
# catalog-api's genre, decade and media facets, and every filtered release branch (year, genre,
# media, country), read these from `releases` for every title match, detoasting `data` each
# time. release_search carries each one as exactly the expression catalog-api evaluates, not a
# typed or cleaned version of it: so a filter or facet moved onto release_search returns what it
# returns today for every row, odd values included, and no value can make a capture trigger, and
# with it a loader write, fail. catalog-api's clauses map one to one:
#
# | today, over releases                                   | over release_search          |
# | ------------------------------------------------------ | ---------------------------- |
# | data->'genres'  (?|, jsonb_array_elements_text)        | genres                       |
# | data->>'year'   (::int, ~ '^[0-9]{4}$')                | year                         |
# | data->>'country' (= ANY)                               | country                      |
# | media->'families' (?|, jsonb_array_elements_text)      | media_families               |
# | media IS NULL                                          | media_mediums IS NULL        |
# | jsonb_path_exists(media, '$.items[*] ? (@.medium == $m)') | media_mediums ? m         |
#
# `media_mediums` lists every value an item's `medium` is compared as, in the same lax jsonpath
# (one level of array unwrapped), so `?` on it matches exactly the releases the path filter
# matches; it is NULL exactly when `media` is, and `[]` for a block with no items.
RELEASE_SEARCH_ATTRIBUTES: tuple[tuple[str, str, Callable[[str], str]], ...] = (
    ("genres", "JSONB", lambda row: f"{row}.data->'genres'"),
    ("year", "TEXT", lambda row: f"{row}.data->>'year'"),
    ("country", "TEXT", lambda row: f"{row}.data->>'country'"),
    ("media_families", "JSONB", lambda row: f"{row}.media->'families'"),
    ("media_mediums", "JSONB", lambda row: f"jsonb_path_query_array({row}.media, '$.items[*].medium[*]')"),
)
_RELEASE_MEDIA_ATTRIBUTES = ("media_families", "media_mediums")

_RELEASE_SEARCH = _SearchSideTable(
    source="releases",
    name="release_search",
    key="release_id",
    index=RELEASE_SEARCH_INDEX,
    columns=(("title_tsv", "TSVECTOR NOT NULL", _title_tsvector), *RELEASE_SEARCH_ATTRIBUTES),
    reads=("media",),
    # v0.11.0 created release_search with title_tsv alone.
    added=tuple(column for column, _declaration, _expression in RELEASE_SEARCH_ATTRIBUTES),
    # discogs-sql-loader backfills `media` on unchanged rows with an UPDATE that sets nothing else.
    partial=(("media", _RELEASE_MEDIA_ATTRIBUTES),),
)
_RELEASE_SEARCH_STATEMENTS: list[tuple[str, str]] = _search_statements(_RELEASE_SEARCH)

# Removes everything above, for the rollback in `docs/architecture/search.md`.
RELEASE_SEARCH_ROLLBACK_STATEMENTS: tuple[str, ...] = _search_rollback_statements(_RELEASE_SEARCH)


# ── Master title search vector (gm-database-schema-nu0c) ──
# catalog-api's master search branch and the masters half of its decade facet match with
# `MASTER_TITLE_TSVECTOR` over `masters.data` (2.6M rows on lux, 2.4 GB of heap at about nine
# documents a page), so each match reads a heap page of whole documents. `public.master_search`
# stores the vector and the master's year, so a ranking or a facet reads one narrow row per
# match and `masters` only for the rows that survive its LIMIT. `year` is `MASTER_YEAR`
# verbatim, text as catalog-api reads it today: its `year::int` filter and `~ '^[0-9]{4}$'`
# decade test apply to the stored value unchanged, and no document value can make a trigger
# fail. See docs/architecture/search.md, "Master title search vector".
MASTER_SEARCH_TABLE = "public.master_search"
MASTER_SEARCH_INDEX = "idx_master_search_title_tsv"
MASTER_TITLE_TSVECTOR = "to_tsvector('english', COALESCE(data->>'title', ''))"
MASTER_YEAR = "data->>'year'"


def _master_year(row: str) -> str:
    """Return `MASTER_YEAR` over the `data` of the row or alias ROW."""
    return f"{row}.data->>'year'"


_MASTER_SEARCH = _SearchSideTable(
    source="masters",
    name="master_search",
    key="master_id",
    index=MASTER_SEARCH_INDEX,
    columns=(("title_tsv", "TSVECTOR NOT NULL", _title_tsvector), ("year", "TEXT", _master_year)),
)
_MASTER_SEARCH_STATEMENTS: list[tuple[str, str]] = _search_statements(_MASTER_SEARCH)

# Removes everything above, for the rollback in `docs/architecture/search.md`.
MASTER_SEARCH_ROLLBACK_STATEMENTS: tuple[str, ...] = _search_rollback_statements(_MASTER_SEARCH)
