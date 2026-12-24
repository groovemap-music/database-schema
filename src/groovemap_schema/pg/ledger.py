"""The Identity Ledger's capture triggers, maintenance, rebuild, refresh and statement list."""

from __future__ import annotations

from groovemap_schema.pg._sql import _guarded_triggers, _sql_literal
from groovemap_schema.pg.ledger_events import (
    _LEDGER_CAPTURE_TRIGGERS,
    _LEDGER_KINDS_SQL,
    _LEDGER_LOCK_KEY,
    _LEDGER_REBUILD_SHARE,
    _LEDGER_SOURCES,
    _LEDGER_UUID_TEXT,
    IDENTITY_LEDGER_STORES,
    IDENTITY_LEDGER_VIEWS,
    _ledger_capture_functions,
    _ledger_edition_parents_select,
    _ledger_month,
    _ledger_resolved,
    _ledger_verify_function,
    _ledger_work_events_select,
    _ledger_work_summary_select,
)


def _ledger_capture_triggers(table: str, function: str) -> tuple[str, str]:
    """Return the guarded statement creating TABLE's four capture triggers.

    A trigger whose definition differs from the wanted one is replaced (`_guarded_triggers`).
    Guarded rather than `CREATE OR REPLACE TRIGGER` so this statement takes no lock on a
    reapply, and with a lock timeout so that a long transaction fails it, which a rerun
    repeats, instead of queueing every writer behind it.  The timeout is this statement's
    alone: the apply's other statements on the same tables wait without one.  One
    transaction per table, so no table is half covered.
    An update of `catalog_items` changes no event unless it changes an id or a kind,
    which moves history between kinds; nothing does, so it asks for a rebuild.
    """
    update = (
        f"CREATE TRIGGER identity_ledger_capture_update AFTER UPDATE OF id, kind ON {table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.identity_ledger_capture_rebuild();"
        if table == "public.catalog_items"
        else f"CREATE TRIGGER identity_ledger_capture_update AFTER UPDATE ON {table} "
        f"REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();"
    )
    return (
        f"{table} identity ledger capture triggers",
        _guarded_triggers(
            table,
            [
                (
                    "identity_ledger_capture_insert",
                    f"CREATE TRIGGER identity_ledger_capture_insert AFTER INSERT ON {table} "
                    f"REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();",
                ),
                ("identity_ledger_capture_update", update),
                (
                    "identity_ledger_capture_delete",
                    f"CREATE TRIGGER identity_ledger_capture_delete AFTER DELETE ON {table} "
                    f"REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();",
                ),
                (
                    "identity_ledger_capture_truncate",
                    f"CREATE TRIGGER identity_ledger_capture_truncate AFTER TRUNCATE ON {table} "
                    "FOR EACH STATEMENT EXECUTE FUNCTION public.identity_ledger_capture_rebuild();",
                ),
            ],
            tag="capture",
            lock_timeout="30s",
        ),
    )


def _ledger_item_rows(*, scoped: bool) -> str:
    """Return the statement writing the alias-derived rows of every item, or only of `ledger_items`.

    `item_event` above, every kind in one pass, without the link rows: those
    depend on the holder and are not stored per item.  An item with no alias, or an
    alias on no item, writes nothing, exactly as `kind_alias`'s join reads them.
    """
    dirty = "JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = alias.native_id" if scoped else ""

    def side(column: str) -> str:
        return f"AND {column} IN (SELECT item_id FROM pg_temp.ledger_items)" if scoped else ""  # noqa: S608 -- composed of module constants only

    return f"""
WITH item_alias AS (
    SELECT alias.native_id, catalog_item.kind, alias.provider, alias.external_id, alias.valid_from, alias.valid_to,
           min(alias.valid_from) OVER item AS mint,
           min(alias.valid_from) FILTER (WHERE alias.provider = 'discogs') OVER item AS discogs_at
    FROM public.provider_aliases AS alias
    JOIN public.catalog_items AS catalog_item ON catalog_item.id = alias.native_id
    {dirty}
    WINDOW item AS (PARTITION BY alias.native_id)
),
moved_in AS (
    SELECT survivor_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions WHERE true {side("survivor_id")}
    UNION
    SELECT superseded_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL {side("superseded_id")}
),
moved_out AS (
    SELECT superseded_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions WHERE true {side("superseded_id")}
    UNION
    SELECT survivor_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL {side("survivor_id")}
),
later AS (
    SELECT item_alias.native_id, item_alias.kind, item_alias.provider, item_alias.valid_from, item_alias.discogs_at,
           row_number() OVER (
               PARTITION BY item_alias.native_id, item_alias.provider = 'musicbrainz'
               ORDER BY item_alias.valid_from, item_alias.external_id
           ) AS position
    FROM item_alias
    LEFT JOIN moved_in ON moved_in.item_id = item_alias.native_id AND moved_in.at = item_alias.valid_from
    WHERE item_alias.valid_from > item_alias.mint AND moved_in.item_id IS NULL
),
minted AS (
    INSERT INTO public.identity_ledger_item_mints (item_id, kind, at)
    SELECT DISTINCT native_id, kind, mint FROM item_alias
),
event AS (
    SELECT native_id, kind, valid_from AS at,
           CASE WHEN provider = 'musicbrainz' AND discogs_at IS NOT NULL AND position = 1
                THEN 'linked_at_ingest' ELSE 'evidence_attached' END AS type
    FROM later
    UNION ALL
    SELECT item_alias.native_id, item_alias.kind, item_alias.valid_to, 'alias_closed'
    FROM item_alias
    LEFT JOIN moved_out ON moved_out.item_id = item_alias.native_id AND moved_out.at = item_alias.valid_to
    WHERE item_alias.valid_to IS NOT NULL AND moved_out.item_id IS NULL
)
INSERT INTO public.identity_ledger_item_events (item_id, kind, at, type, events)
SELECT native_id, kind, at, type, count(*) FROM event GROUP BY 1, 2, 3, 4
"""  # noqa: S608 -- composed of module constants only


def _ledger_edition_rows(*, scoped: bool) -> str:
    """Return the statement writing `edition_events` for every edition, or only for `ledger_editions`.

    `_ledger_edition_events_select` over the stored item rows, so a rebuild reads
    the alias history once.  Each source is reached from the members of the dirty
    editions, by index, when scoped.

    Scoped, a member's edition comes from `ledger_members`, never from resolving it
    again here.  The refresh runs READ COMMITTED, so this statement sees a later
    snapshot than the one that chose the members, and a supersession committed between
    them would otherwise send a member to an edition this refresh neither deleted nor
    is writing: a unique violation, or a partial row.  As it is, every key written is a
    dirty edition, whose rows were just deleted.  That supersession's change is still in
    the log, so the next refresh moves the member, whichever way it went.
    """

    def within(column: str) -> str:
        return f"JOIN pg_temp.ledger_members AS member ON member.item_id = {column}" if scoped else ""

    edition = "resolved_member.edition_id" if scoped else "COALESCE(edition_open.survivor_id, side_event.item_id)"
    resolve = (
        "JOIN pg_temp.ledger_members AS resolved_member ON resolved_member.item_id = side_event.item_id"
        if scoped
        else _ledger_resolved("edition_open", "side_event.item_id")
    )
    sides = "\n    UNION ALL".join(
        f"""
    SELECT supersession.{side} AS item_id, supersession.valid_from AS at,
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END AS type, 1::bigint AS events
    FROM public.catalog_item_supersessions AS supersession
    {within(f"supersession.{side}")}
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = 'release'
    UNION ALL
    SELECT supersession.{side}, supersession.valid_to, 'reverted', 1::bigint
    FROM public.catalog_item_supersessions AS supersession
    {within(f"supersession.{side}")}
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = 'release'
    WHERE supersession.valid_to IS NOT NULL"""  # noqa: S608 -- composed of module constants only
        for side in ("superseded_id", "survivor_id")
    )
    return f"""
INSERT INTO public.identity_ledger_edition_events (edition_id, at, type, events)
WITH side_event AS (
    SELECT event.item_id, event.at, event.type, event.events
    FROM public.identity_ledger_item_events AS event
    {within("event.item_id")}
    WHERE event.kind = 'release'
    UNION ALL
    SELECT holder.native_id, link.event_at, link.event, 1::bigint
    FROM public.provider_aliases AS holder
    {within("holder.native_id")}
    JOIN public.identity_link_events AS link
      ON link.provider = holder.provider AND link.entity_kind = holder.entity_kind AND link.external_id = holder.external_id
    WHERE holder.provider = 'musicbrainz' AND holder.entity_kind = 'release' AND holder.valid_to IS NULL
    UNION ALL{sides}
)
SELECT {edition}, side_event.at, side_event.type, sum(side_event.events)::bigint
FROM side_event
{resolve}
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_density_rebuild() -> str:
    """Return the statement refilling density, draining the deltas in the same snapshot.

    Mints and alias events come from the stored item rows, and link and supersession
    events from their tables, as the deltas will carry them from here on.
    """
    return f"""
WITH drained AS (DELETE FROM public.identity_ledger_density_changes RETURNING 1),
event AS (
    SELECT kind, date_trunc('month', at AT TIME ZONE 'UTC') AS month, 'minted' AS type, 'groovemap' AS dated_from, count(*) AS events
    FROM public.identity_ledger_item_mints
    GROUP BY 1, 2
    UNION ALL
    SELECT kind, date_trunc('month', at AT TIME ZONE 'UTC'), type, 'groovemap', sum(events)::bigint
    FROM public.identity_ledger_item_events
    GROUP BY 1, 2, 3
    UNION ALL
    SELECT entity_kind, date_trunc('month', event_at AT TIME ZONE 'UTC'), event,
           CASE dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END, count(*)
    FROM public.identity_link_events
    WHERE provider = 'musicbrainz' AND entity_kind IN {_LEDGER_KINDS_SQL}
    GROUP BY 1, 2, 3, 4
    UNION ALL
    SELECT superseded.kind, date_trunc('month', supersession.valid_from AT TIME ZONE 'UTC'),
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap', count(*)
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id
    GROUP BY 1, 2, 3
    UNION ALL
    SELECT superseded.kind, date_trunc('month', supersession.valid_to AT TIME ZONE 'UTC'), 'reverted', 'groovemap', count(*)
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id
    WHERE supersession.valid_to IS NOT NULL
    GROUP BY 1, 2
)
INSERT INTO public.identity_ledger_density (kind, month, type, dated_from, events)
SELECT kind, to_char(month, 'YYYY-MM'), type, dated_from, sum(events)::bigint
FROM event
GROUP BY 1, 2, 3, 4
"""  # noqa: S608 -- composed of module constants only


def _ledger_item_density(sign: int) -> str:
    """Return the statement adding SIGN times every dirty item's stored density to `ledger_density`."""
    return f"""
INSERT INTO pg_temp.ledger_density (kind, month, type, dated_from, delta)
SELECT kind, {_ledger_month("at")}, type, 'groovemap', sum(events)::bigint * {sign}
FROM (
    SELECT mint.kind, mint.at, 'minted' AS type, 1::bigint AS events
    FROM public.identity_ledger_item_mints AS mint
    JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = mint.item_id
    UNION ALL
    SELECT event.kind, event.at, event.type, event.events
    FROM public.identity_ledger_item_events AS event
    JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = event.item_id
) AS stored
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_maintain_function() -> str:
    """Return `identity_ledger_maintain()`, the per-item half of the refresh.

    Reads the drained `ledger_changed` and the dirty `ledger_items`, and costs what
    those items and their editions and works hold, not what the catalog does.
    """
    columns = "kind, month, type, dated_from"
    dirty_works = "JOIN pg_temp.ledger_works AS dirty_work ON dirty_work.work_id = parent.work_id"
    summary = _ledger_work_summary_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents", dirty_works)
    work_events = _ledger_work_events_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents", dirty_works)
    evented = """SELECT DISTINCT event.edition_id
    FROM public.identity_ledger_edition_events AS event
    JOIN pg_temp.ledger_parent_editions AS dirty ON dirty.edition_id = event.edition_id"""
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_maintain()
RETURNS void
LANGUAGE plpgsql
AS $identity_ledger_maintain$
BEGIN
    -- Density first: an item's stored rows are subtracted before they are replaced.
    CREATE TEMP TABLE ledger_density (kind text, month text, type text, dated_from text, delta bigint) ON COMMIT DROP;
    WITH drained AS (DELETE FROM public.identity_ledger_density_changes RETURNING kind, month, type, dated_from, delta)
    INSERT INTO pg_temp.ledger_density SELECT * FROM drained;
    {_ledger_item_density(-1)};

    DELETE FROM public.identity_ledger_item_mints AS stored USING pg_temp.ledger_items AS dirty WHERE stored.item_id = dirty.item_id;
    DELETE FROM public.identity_ledger_item_events AS stored USING pg_temp.ledger_items AS dirty WHERE stored.item_id = dirty.item_id;
    {_ledger_item_rows(scoped=True)};
    {_ledger_item_density(1)};

    INSERT INTO public.identity_ledger_density AS density (kind, month, type, dated_from, events)
    SELECT {columns}, sum(delta)::bigint FROM pg_temp.ledger_density GROUP BY {columns}
    ON CONFLICT (kind, month, type, dated_from) DO UPDATE SET events = density.events + EXCLUDED.events;
    DELETE FROM public.identity_ledger_density WHERE events = 0;

    -- An item's edition, now; a change of edition dirtied both sides of the supersession.
    CREATE TEMP TABLE ledger_editions (edition_id uuid PRIMARY KEY) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_editions
    SELECT item_id FROM pg_temp.ledger_items
    UNION
    SELECT supersession.survivor_id
    FROM pg_temp.ledger_items AS dirty
    JOIN public.catalog_item_supersessions AS supersession ON supersession.superseded_id = dirty.item_id AND supersession.valid_to IS NULL;
    ANALYZE pg_temp.ledger_editions;

    -- Every item that resolves to a dirty edition, with that edition: this one snapshot
    -- decides where each item's rows go (see _ledger_edition_rows).
    CREATE TEMP TABLE ledger_members (item_id uuid PRIMARY KEY, edition_id uuid NOT NULL) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_members
    SELECT candidate.item_id, COALESCE(resolved.survivor_id, candidate.item_id)
    FROM (
        SELECT edition_id AS item_id FROM pg_temp.ledger_editions
        UNION
        SELECT supersession.superseded_id
        FROM pg_temp.ledger_editions AS dirty
        JOIN public.catalog_item_supersessions AS supersession ON supersession.survivor_id = dirty.edition_id AND supersession.valid_to IS NULL
    ) AS candidate
    {_ledger_resolved("resolved", "candidate.item_id")}
    WHERE COALESCE(resolved.survivor_id, candidate.item_id) IN (SELECT edition_id FROM pg_temp.ledger_editions);
    ANALYZE pg_temp.ledger_members;

    DELETE FROM public.identity_ledger_edition_events AS stored USING pg_temp.ledger_editions AS dirty WHERE stored.edition_id = dirty.edition_id;
    {_ledger_edition_rows(scoped=True)};

    -- The masters whose editions' parents may have moved: the keys logged, and the
    -- dirty items' current ones, which a supersession of the work reaches.
    CREATE TEMP TABLE ledger_masters (provider text, external_id text, group_mbid uuid) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_masters
    SELECT master.provider, master.external_id,
           CASE WHEN master.provider = 'musicbrainz' AND master.external_id ~ {_sql_literal(_LEDGER_UUID_TEXT)} THEN master.external_id::uuid END
    FROM (
        SELECT provider, external_id FROM pg_temp.ledger_changed WHERE entity_kind = 'master'
        UNION
        SELECT alias.provider, alias.external_id
        FROM pg_temp.ledger_items AS dirty
        JOIN public.provider_aliases AS alias ON alias.native_id = dirty.item_id
        WHERE alias.entity_kind = 'master' AND alias.valid_to IS NULL
    ) AS master;
    ANALYZE pg_temp.ledger_masters;

    CREATE TEMP TABLE ledger_parent_editions (edition_id uuid PRIMARY KEY) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_parent_editions
    SELECT edition_id FROM pg_temp.ledger_editions
    UNION
    SELECT side.edition_id
    FROM (
        SELECT holder.native_id
        FROM pg_temp.ledger_masters AS master
        JOIN graph.derived_from AS derived ON derived.master_id = master.external_id
        JOIN public.provider_aliases AS holder
          ON holder.provider = 'discogs' AND holder.entity_kind = 'release' AND holder.external_id = derived.release_id AND holder.valid_to IS NULL
        WHERE master.provider = 'discogs'
        UNION
        SELECT holder.native_id
        FROM pg_temp.ledger_masters AS master
        JOIN musicbrainz.releases AS mb_release ON mb_release.release_group_mbid = master.group_mbid
        JOIN public.provider_aliases AS holder
          ON holder.provider = 'musicbrainz' AND holder.entity_kind = 'release' AND holder.external_id = mb_release.mbid::text AND holder.valid_to IS NULL
    ) AS reached
    {_ledger_resolved("resolved", "reached.native_id")}
    CROSS JOIN LATERAL (VALUES (reached.native_id), (COALESCE(resolved.survivor_id, reached.native_id))) AS side (edition_id);
    ANALYZE pg_temp.ledger_parent_editions;

    -- Every work a dirty edition sat under before, and sits under now.
    CREATE TEMP TABLE ledger_works (work_id uuid PRIMARY KEY) ON COMMIT DROP;
    WITH moved AS (
        DELETE FROM public.identity_ledger_edition_parents AS stored USING pg_temp.ledger_parent_editions AS dirty
        WHERE stored.edition_id = dirty.edition_id
        RETURNING stored.work_id
    )
    INSERT INTO pg_temp.ledger_works SELECT DISTINCT work_id FROM moved;
    WITH written AS (
        INSERT INTO public.identity_ledger_edition_parents (edition_id, work_id)
        {_ledger_edition_parents_select(evented)}
        RETURNING work_id
    )
    INSERT INTO pg_temp.ledger_works SELECT DISTINCT work_id FROM written ON CONFLICT (work_id) DO NOTHING;
    ANALYZE pg_temp.ledger_works;

    DELETE FROM public.identity_ledger_work_summary AS stored USING pg_temp.ledger_works AS dirty WHERE stored.work_id = dirty.work_id;
    INSERT INTO public.identity_ledger_work_summary (work_id, event, evented_editions, repaired_editions, first_event, last_event)
    {summary};

    -- Every row of a dirty work: its neighbours span the work's whole history.
    DELETE FROM public.identity_ledger_work_events AS stored USING pg_temp.ledger_works AS dirty WHERE stored.work_id = dirty.work_id;
    INSERT INTO public.identity_ledger_work_events (event, work_id, at, prev_at, next_at)
    {work_events};

    DROP TABLE IF EXISTS pg_temp.ledger_density, pg_temp.ledger_editions, pg_temp.ledger_members, pg_temp.ledger_masters,
               pg_temp.ledger_parent_editions, pg_temp.ledger_works;
END
$identity_ledger_maintain$
"""  # noqa: S608 -- composed of module constants only


def _ledger_rebuild_function() -> str:
    """Return `identity_ledger_rebuild()`, the full recompute of the refresh.

    DELETE rather than TRUNCATE, whose ACCESS EXCLUSIVE would block every reader until
    the refresh commits.  ANALYZE because the next refresh plans against these tables.
    """
    parents = _ledger_edition_parents_select("SELECT DISTINCT edition_id FROM public.identity_ledger_edition_events")
    summary = _ledger_work_summary_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents")
    work_events = _ledger_work_events_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents")
    tables = (*reversed(IDENTITY_LEDGER_VIEWS), "identity_ledger_item_events", "identity_ledger_item_mints")
    empty = "\n    ".join(f"DELETE FROM public.{table};" for table in tables)  # noqa: S608 -- composed of module constants only
    analyze = "\n    ".join(
        f"ANALYZE public.{table};" for table in (*IDENTITY_LEDGER_VIEWS, "identity_ledger_item_events", "identity_ledger_item_mints")
    )
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_rebuild()
RETURNS void
LANGUAGE plpgsql
AS $identity_ledger_rebuild$
BEGIN
    {empty}
    {_ledger_item_rows(scoped=False)};
    {_ledger_edition_rows(scoped=False)};
    INSERT INTO public.identity_ledger_edition_parents (edition_id, work_id)
    {parents};
    INSERT INTO public.identity_ledger_work_summary (work_id, event, evented_editions, repaired_editions, first_event, last_event)
    {summary};
    INSERT INTO public.identity_ledger_work_events (event, work_id, at, prev_at, next_at)
    {work_events};
    {_ledger_density_rebuild()};
    {analyze}
END
$identity_ledger_rebuild$
"""


def _ledger_refresh_function() -> str:
    """Return `identity_ledger_refresh(source_watermark)`, the one refresh of all four tables.

    It drains the change log, then maintains the items it names, or rebuilds when
    there has been no refresh, a rebuild was asked for, or too much of the catalog is
    dirty.  With no change it writes nothing but the state row.  The drain comes
    first: a change committed after it stays in the log for the next refresh, and
    one committed before it is visible to every statement after it.  Everything
    runs in the caller's one transaction, so a failed refresh leaves every table,
    the log, and the state row as they were.  The state row then records
    `refreshed_at`, the instant the refresh started, the duration, and the
    caller's watermark (whatever names the source state the caller refreshed from;
    NULL when it names none), and the function returns `refreshed_at`.

    A source without its triggers would silently stop the ledger following it, so
    the refresh refuses to run: a failed or partial schema apply, or a trigger
    someone disabled, fails loudly here instead of answering stale rows.
    """
    expected = len(_LEDGER_SOURCES) * len(_LEDGER_CAPTURE_TRIGGERS)
    sources = ", ".join(_sql_literal(table) + "::regclass" for table, _function in _LEDGER_SOURCES)
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_refresh(source_watermark jsonb DEFAULT NULL)
RETURNS timestamptz
LANGUAGE plpgsql
AS $identity_ledger_refresh$
DECLARE
    started timestamptz := clock_timestamp();
    rebuild_all boolean;
    dirty_items bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext({_sql_literal(_LEDGER_LOCK_KEY)}));
    IF (SELECT count(*) FROM pg_catalog.pg_trigger
        WHERE tgrelid IN ({sources}) AND tgname LIKE 'identity\\_ledger\\_capture\\_%' AND tgenabled IN ('O', 'A')) <> {expected} THEN
        RAISE EXCEPTION 'identity_ledger_refresh: the capture triggers are incomplete; apply the schema again'
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;

    CREATE TEMP TABLE ledger_changed (LIKE public.identity_ledger_changes) ON COMMIT DROP;
    WITH drained AS (DELETE FROM public.identity_ledger_changes RETURNING *)
    INSERT INTO pg_temp.ledger_changed SELECT * FROM drained;

    rebuild_all := NOT EXISTS (SELECT 1 FROM public.identity_ledger_refresh_state)
        OR EXISTS (SELECT 1 FROM pg_temp.ledger_changed AS changed WHERE changed.rebuild);

    CREATE TEMP TABLE ledger_items (item_id uuid PRIMARY KEY) ON COMMIT DROP;
    IF NOT rebuild_all THEN
        INSERT INTO pg_temp.ledger_items
        SELECT item_id FROM pg_temp.ledger_changed WHERE item_id IS NOT NULL
        UNION
        SELECT holder.native_id
        FROM (SELECT DISTINCT provider, entity_kind, external_id FROM pg_temp.ledger_changed WHERE entity_kind = 'release') AS release
        JOIN public.provider_aliases AS holder
          ON holder.provider = release.provider AND holder.entity_kind = release.entity_kind
         AND holder.external_id = release.external_id AND holder.valid_to IS NULL;
        GET DIAGNOSTICS dirty_items = ROW_COUNT;
        ANALYZE pg_temp.ledger_items;
        rebuild_all := dirty_items > (SELECT GREATEST(reltuples, 0) * {_LEDGER_REBUILD_SHARE}
                                      FROM pg_catalog.pg_class WHERE oid = 'public.catalog_items'::regclass)
                       AND dirty_items > 100000;
    END IF;

    IF rebuild_all THEN
        PERFORM public.identity_ledger_rebuild();
    ELSIF dirty_items > 0 OR EXISTS (SELECT 1 FROM public.identity_ledger_density_changes) THEN
        PERFORM public.identity_ledger_maintain();
    END IF;
    DROP TABLE IF EXISTS pg_temp.ledger_changed, pg_temp.ledger_items;

    INSERT INTO public.identity_ledger_refresh_state (singleton, refreshed_at, duration, source_watermark)
    VALUES (true, started, clock_timestamp() - started, identity_ledger_refresh.source_watermark)
    ON CONFLICT (singleton) DO UPDATE
        SET refreshed_at = EXCLUDED.refreshed_at, duration = EXCLUDED.duration, source_watermark = EXCLUDED.source_watermark;
    RETURN started;
END
$identity_ledger_refresh$
"""  # noqa: S608 -- composed of module constants only


def _ledger_retire_matviews() -> str:
    """Return the guarded migration from the materialized views, in one transaction.

    Each view is dropped only while it still is one, in reverse dependency order, so
    a second run is a no-op.  The views hold only derived rows, so nothing is lost,
    and removing the state row is what makes the next refresh build the tables and
    what keeps a reader from taking the empty tables for a refreshed ledger.
    """
    drops = "\n".join(
        f"""    IF (SELECT relkind FROM pg_catalog.pg_class WHERE oid = to_regclass('public.{view}')) = 'm' THEN
        DROP MATERIALIZED VIEW IF EXISTS public.{view};
        retired := true;
    END IF;"""  # noqa: S608 -- composed of module constants only
        for view in reversed(IDENTITY_LEDGER_VIEWS)
    )
    return f"""DO $retire$
DECLARE
    retired boolean := false;
BEGIN
{drops}
    IF retired THEN
        DELETE FROM public.identity_ledger_refresh_state;
    END IF;
END
$retire$
"""  # noqa: S608 -- composed of module constants only


def _ledger_request_rebuild_for_new_tables() -> str:
    """Return the guarded step that asks for a rebuild when a derived table is missing or never filled.

    Maintenance rewrites only the works that changed, so a derived table created on a
    ledger that already has rows would stay empty or partial until something forced a
    full rebuild.  This runs before any table is created: a ledger that has been
    refreshed (its state row exists) and lacks one of `IDENTITY_LEDGER_VIEWS` gets a
    rebuild request, which the next `identity_ledger_refresh()` serves.  It also heals a
    database an earlier release already upgraded without one (v0.11.0 left a derived table
    empty beside a filled `identity_ledger_work_summary`), and likewise
    `identity_ledger_work_events`, which a filled ledger always has rows in.
    A fresh database has no state row, and a rerun finds every table, filled, or a request
    already waiting, so neither adds one.  The retirement runs first and removes the state
    row itself, so the two never both ask.
    """
    missing = " OR ".join(f"to_regclass('public.{table}') IS NULL" for table in IDENTITY_LEDGER_VIEWS)
    # The emptiness check is dynamic: a static reference to a table that does not exist yet fails to parse.
    return f"""DO $request$
DECLARE
    unfilled boolean := false;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.identity_ledger_refresh_state) OR to_regclass('public.identity_ledger_changes') IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.identity_ledger_changes WHERE rebuild) THEN
        RETURN;
    END IF;
    IF {missing} THEN
        unfilled := true;
    ELSE
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.identity_ledger_work_summary)'
            ' AND NOT EXISTS (SELECT 1 FROM public.identity_ledger_work_events)' INTO unfilled;
    END IF;
    IF unfilled THEN
        INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);
    END IF;
END
$request$
"""  # noqa: S608 -- composed of module constants only


# Declared after `_GRAPH_STATEMENTS` because the triggers and the refresh reach
# `graph.derived_from` as well as the identity and MusicBrainz tables.  The
# triggers precede the refresh function: until they all exist the refresh refuses
# to run, so no build can miss a change made before capture started.
_IDENTITY_LEDGER_STATEMENTS: list[tuple[str, str]] = [
    # One row, written only by the refresh; absent until the first one.
    (
        "identity_ledger_refresh_state table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_refresh_state (
            singleton        BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
            refreshed_at     TIMESTAMPTZ NOT NULL,
            duration         INTERVAL NOT NULL,
            source_watermark JSONB
        )
        """,
    ),
    ("identity ledger materialized views retirement", _ledger_retire_matviews()),
    ("identity ledger rebuild request for new derived tables", _ledger_request_rebuild_for_new_tables()),
    (
        "identity_ledger_edition_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_edition_events (
            edition_id UUID NOT NULL,
            at         TIMESTAMPTZ NOT NULL,
            type       TEXT NOT NULL,
            events     BIGINT NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_edition_events_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_key ON public.identity_ledger_edition_events (edition_id, at, type)",
    ),
    # The works list in a time window reads the event rows in its range,
    # optionally of one type.
    (
        "idx_identity_ledger_edition_events_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_at ON public.identity_ledger_edition_events (at)",
    ),
    (
        "idx_identity_ledger_edition_events_type_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_type_at ON public.identity_ledger_edition_events (type, at)",
    ),
    (
        "identity_ledger_edition_parents table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_edition_parents (
            edition_id UUID NOT NULL,
            work_id    UUID NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_edition_parents_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_edition_parents_key ON public.identity_ledger_edition_parents (edition_id, work_id)",
    ),
    # A refresh reads a dirty work's editions.
    (
        "idx_identity_ledger_edition_parents_work",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_parents_work ON public.identity_ledger_edition_parents (work_id)",
    ),
    (
        "identity_ledger_work_summary table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_work_summary (
            work_id           UUID NOT NULL,
            event             TEXT NOT NULL,
            evented_editions  BIGINT NOT NULL,
            repaired_editions BIGINT NOT NULL,
            first_event       TIMESTAMPTZ NOT NULL,
            last_event        TIMESTAMPTZ NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_work_summary_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_key ON public.identity_ledger_work_summary (event, work_id)",
    ),
    # The works list's page: one event filter, most recent event first.
    (
        "idx_identity_ledger_work_summary_page",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_page ON public.identity_ledger_work_summary (event, last_event DESC, work_id)",
    ),
    # A refresh replaces a dirty work's rows.
    (
        "idx_identity_ledger_work_summary_work",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_work ON public.identity_ledger_work_summary (work_id)",
    ),
    # Retired (gm-database-schema-ahg8): the works list's per-day rollup. catalog-api v0.15.2 reads
    # `identity_ledger_work_events` instead, so nothing reads this table. Dropping it takes its two
    # indexes with it, and it is no longer filled by a rebuild or a refresh. It must stay a
    # DROP ... IF EXISTS: a database that never had it, or that already dropped it, is a no-op.
    (
        "identity_ledger_work_summary_day table retired",
        "DROP TABLE IF EXISTS public.identity_ledger_work_summary_day",
    ),
    # The works list in a [since, until) window (gm-database-schema-xq8r): one row per work,
    # filter, and distinct event instant, with the work's neighbouring instants, so the window's
    # total and its page read the rows in range from an index instead of grouping the events
    # per work.
    (
        "identity_ledger_work_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_work_events (
            event   TEXT NOT NULL,
            work_id UUID NOT NULL,
            at      TIMESTAMPTZ NOT NULL,
            prev_at TIMESTAMPTZ,
            next_at TIMESTAMPTZ
        )
        """,
    ),
    (
        "idx_identity_ledger_work_events_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_work_events_key ON public.identity_ledger_work_events (event, work_id, at)",
    ),
    # Both reads of a window, index-only: the total counts each work's first instant in it (at in
    # the window, prev_at NULL or before since), in any order; the page reads each work's last
    # (next_at NULL or at or after until), most recent first.  One index rather than one per read,
    # because a rebuild's cost is these random-order inserts (architecture notes, "Measured").
    # A refresh deletes a dirty work's rows through the key, skipping over its few filters.
    (
        "idx_identity_ledger_work_events_page",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_events_page "
        "ON public.identity_ledger_work_events (event, at DESC, work_id) INCLUDE (prev_at, next_at)",
    ),
    (
        "identity_ledger_density table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_density (
            kind       TEXT NOT NULL,
            month      TEXT NOT NULL,
            type       TEXT NOT NULL,
            dated_from TEXT NOT NULL,
            events     BIGINT NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_density_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_density_key ON public.identity_ledger_density (kind, month, type, dated_from)",
    ),
    # Each item's mint and alias events as the last refresh computed them, which a
    # later refresh subtracts from density.  Mints get their own table because
    # every item has one and most have nothing else, so this is the ledger's largest
    # table and the row is kept to three columns.
    (
        "identity_ledger_item_mints table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_item_mints (
            item_id UUID PRIMARY KEY,
            at      TIMESTAMPTZ NOT NULL,
            kind    TEXT NOT NULL
        )
        """,
    ),
    (
        "identity_ledger_item_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_item_events (
            item_id UUID NOT NULL,
            at      TIMESTAMPTZ NOT NULL,
            type    TEXT NOT NULL,
            kind    TEXT NOT NULL,
            events  BIGINT NOT NULL,
            PRIMARY KEY (item_id, at, type)
        )
        """,
    ),
    # What changed since the last refresh, appended in the writer's transaction
    # and drained by the refresh.  An item, a provider key, or a request to rebuild.
    # No key and no index: see the note above, and the refresh reads it whole.
    (
        "identity_ledger_changes table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_changes (
            item_id     UUID,
            provider    TEXT,
            entity_kind TEXT,
            external_id TEXT,
            rebuild     BOOLEAN NOT NULL DEFAULT false
        )
        """,
    ),
    (
        "identity_ledger_density_changes table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_density_changes (
            kind       TEXT NOT NULL,
            month      TEXT NOT NULL,
            type       TEXT NOT NULL,
            dated_from TEXT NOT NULL,
            delta      BIGINT NOT NULL
        )
        """,
    ),
    # Maintenance finds a closed supersession by its superseded item, which the
    # partial index on current rows cannot answer.
    (
        "idx_catalog_item_supersessions_superseded_all",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_superseded_all ON public.catalog_item_supersessions (superseded_id)",
    ),
    *_ledger_capture_functions(),
    *(_ledger_capture_triggers(table, function) for table, function in _LEDGER_SOURCES),
    (
        "identity_ledger_request_rebuild function",
        """
CREATE OR REPLACE FUNCTION public.identity_ledger_request_rebuild()
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $identity_ledger_request_rebuild$
    INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);
$identity_ledger_request_rebuild$
""",
    ),
    ("identity_ledger_maintain function", _ledger_maintain_function()),
    ("identity_ledger_rebuild function", _ledger_rebuild_function()),
    ("identity_ledger_refresh function", _ledger_refresh_function()),
    ("identity_ledger_verify function", _ledger_verify_function()),
]


# What the upgrade to the tables added, removed again, for the rollback in
# `docs/architecture/identity-ledger.md`.  Nothing here touches a source's rows, the tables hold only
# derived rows, and emptying the state row is what the previous release reads as "not
# refreshed yet" once its statements have recreated the views.
IDENTITY_LEDGER_ROLLBACK_STATEMENTS: tuple[str, ...] = (
    *(
        f"DROP TRIGGER IF EXISTS identity_ledger_capture_{operation} ON {table}"
        for table, _function in _LEDGER_SOURCES
        for operation in _LEDGER_CAPTURE_TRIGGERS
    ),
    *(
        f"DROP FUNCTION IF EXISTS public.{name}()"
        for name in (
            *(function for _table, function in _LEDGER_SOURCES),
            "identity_ledger_capture_rebuild",
            "identity_ledger_request_rebuild",
            "identity_ledger_maintain",
            "identity_ledger_rebuild",
            "identity_ledger_verify",
        )
    ),
    "DROP INDEX IF EXISTS public.idx_catalog_item_supersessions_superseded_all",
    "DROP TABLE IF EXISTS " + ", ".join(f"public.{table}" for table in (*IDENTITY_LEDGER_VIEWS, *IDENTITY_LEDGER_STORES)),
    "DELETE FROM public.identity_ledger_refresh_state",
)
