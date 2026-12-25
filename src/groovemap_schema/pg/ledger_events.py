"""The Identity Ledger's names, the event selects its tables are computed from, and capture."""

from __future__ import annotations

from groovemap_schema.pg._sql import _sql_literal


# ── The Identity Ledger, precomputed (epic gm-database-schema-k8e9) ──────────
# catalog-api's Identity Ledger works list and density routes
# (`api/queries/identity_ledger_queries.py`) computed every release item's
# event history on each request: a window function over all of
# `provider_aliases` joined to `catalog_items`, and only then the filter.
# gm-catalog-api-278z measured the default works list at 28.5 s p95 at 25%
# scale and 71.5 s at 50%, against a 2 s budget, and no index helps, because
# each statement aggregates the whole history before it filters.  Four tables
# hold what those statements compute, so a request reads rows instead of
# history.
#
# They were materialized views until gm-database-schema-xen5.  REFRESH recomputes
# all history whether or not anything changed (45 s on lux to produce 4 rows,
# estimated 3 to 6 minutes at full size), and CONCURRENTLY then diffs every row,
# so no definition of a materialized view can cost less than its history.  They
# are now tables of the same names, columns, and indexes, maintained per item.
#
# How a change reaches them.  Statement-level AFTER triggers on the six sources
# append what changed to `identity_ledger_changes` in the writer's own
# transaction, so a change and its record commit or roll back together, and a
# transaction that started before a refresh and commits after it is never lost,
# which a timestamp watermark cannot promise.  The log has no unique key on
# purpose: two loaders inserting the same keys in different orders would
# otherwise deadlock on it.  TRUNCATE records a rebuild instead.
#
# The dirty unit is the whole item, not the event: `linked_at_ingest` reads
# `discogs_at`, so a later Discogs alias reclassifies an older MusicBrainz event,
# and a supersession moves events between items.  So a refresh deletes and
# recomputes every dirty item's rows.  An item's alias-derived events are stored
# per item (`identity_ledger_item_mints`, `identity_ledger_item_events`), because
# density's old counts cannot be subtracted from base tables after they change.
#
# Density's link and supersession counts need no per-item state, and depend on no
# holder: the triggers log their signed deltas to
# `identity_ledger_density_changes`, which each refresh folds in exactly once.
# Deltas are not idempotent, so the rebuild drains them in the one statement that
# counts the base tables, which gives both one snapshot.  Dirty items are
# idempotent, so draining them first and recomputing later only ever repeats work.
#
# What each dirty item reaches.  An edition is recomputed when an item it holds
# changed, which covers a supersession because its row dirties both sides.  A
# dirty master reaches its editions backwards through `graph.derived_from` and
# `musicbrainz.releases`.  A work's summary is recomputed when any edition under
# it, before or after, was.
#
# Keeping the full recompute.  The first refresh, a TRUNCATE, a change to an
# item's kind, and a refresh that finds a large share of the catalog dirty all rebuild from
# the base tables.  `_ledger_*_select` below are the view bodies as they were, and
# remain the definition of correct: `identity_ledger_verify()` runs them in one
# statement against the tables, so results can be proved equal to a full recompute
# on any database, and the integration suite holds both to catalog-api's prototype.
# An *edition* is a release-kind item resolved one hop through an open
# supersession; a *work* is a master-kind item, resolved the same way.
#
# Populate semantics.  The tables are created empty, so applying the schema to a
# loaded catalog never runs the whole history inline.  `identity_ledger_refresh_state`
# holds no row until the first refresh commits, and that row, not the tables'
# emptiness, answers "refreshed yet?": a catalog with no events is empty too.
# Everything a refresh writes runs in the caller's one transaction, so readers
# keep the previous rows until it commits and never block, and all four tables change
# at one instant.  It runs READ COMMITTED, so a change committed while it runs can
# show in part; that change's log row outlived the drain, so the next refresh is exact.
#
# Who may refresh.  The function is SECURITY INVOKER; its caller needs SELECT,
# INSERT, UPDATE, DELETE on the tables named in `IDENTITY_LEDGER_REFRESH_GRANTS`.
# catalog-api holds them as the owner: every service connects as the one login
# that owns `public` (deployment's `.env.example`, `POSTGRES_USERNAME`), and EXECUTE
# on a function is granted to PUBLIC by default, so no grant is declared.  The
# capture functions are SECURITY DEFINER, so a role that may write a source needs
# no grant on the log, and writers keep working as they did.
#
# Changing a definition.  Change `_ledger_*_select` and the maintenance together,
# and let the guarded migration or `identity_ledger_request_rebuild()` rebuild.
# A table added to `IDENTITY_LEDGER_VIEWS` is rebuilt on a populated ledger by
# `_ledger_request_rebuild_for_new_tables`; an emptiness check for it is added there.

# The relations catalog-api reads, in maintenance order: each reads only those before it.
IDENTITY_LEDGER_VIEWS = (
    "identity_ledger_edition_events",
    "identity_ledger_edition_parents",
    "identity_ledger_work_summary",
    "identity_ledger_work_events",
    "identity_ledger_density",
)

# The per-item state and the two change logs behind them.  Nothing outside the ledger's own statements reads these.
IDENTITY_LEDGER_STORES = (
    "identity_ledger_item_mints",
    "identity_ledger_item_events",
    "identity_ledger_changes",
    "identity_ledger_density_changes",
)

# What a login that is not the owner needs on each table to refresh.
IDENTITY_LEDGER_REFRESH_GRANTS = (*IDENTITY_LEDGER_VIEWS, *IDENTITY_LEDGER_STORES, "identity_ledger_refresh_state")

# The catalog kinds the density view reports, in catalog-api's order.
_LEDGER_KINDS = ("release", "master", "artist", "label")
_LEDGER_KINDS_SQL = "(" + ", ".join(_sql_literal(kind) for kind in _LEDGER_KINDS) + ")"

# The event types that repair an edition's identity rather than add evidence.
_LEDGER_REPAIRS = "('reattached', 'promoted', 'reverted')"

# The advisory lock catalog-api takes around a refresh (`api/ledger_refresh.py`).  It is
# reentrant in a session, so the refresh taking it too serializes every other caller.
_LEDGER_LOCK_KEY = "groovemap:identity-ledger-refresh"

# Past this share of the catalog dirty, a rebuild is cheaper than per-item maintenance:
# they cost about the same there (architecture notes, "Measured").
_LEDGER_REBUILD_SHARE = 0.1

# An RFC 4122 text form as PostgreSQL prints a uuid: the only text a release group's
# `::text` can equal, so testing it first keeps the reverse cast from raising.
_LEDGER_UUID_TEXT = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

# Every source, with the capture function of its row changes.
_LEDGER_SOURCES = (
    ("public.provider_aliases", "identity_ledger_capture_aliases"),
    ("public.catalog_items", "identity_ledger_capture_items"),
    ("public.catalog_item_supersessions", "identity_ledger_capture_supersessions"),
    ("public.identity_link_events", "identity_ledger_capture_links"),
    ("graph.derived_from", "identity_ledger_capture_derived_from"),
    ("musicbrainz.releases", "identity_ledger_capture_mb_releases"),
)
_LEDGER_CAPTURE_TRIGGERS = ("insert", "update", "delete", "truncate")


def _ledger_month(at: str) -> str:
    """Return the UTC month of the timestamp expression AT, as the density view keys it."""
    return f"to_char({at} AT TIME ZONE 'UTC', 'YYYY-MM')"


def _ledger_resolved(alias: str, item: str) -> str:
    """Return the LEFT JOIN naming ITEM's open supersession, if any, as ALIAS.

    `COALESCE(ALIAS.survivor_id, ITEM)` through it is `resolve_catalog_item`
    without a function call per row.
    """
    return f"LEFT JOIN public.catalog_item_supersessions AS {alias} ON {alias}.superseded_id = {item} AND {alias}.valid_to IS NULL"


def _ledger_item_events(kind: str) -> str:
    """Return the CTEs naming every event of each KIND item, ending in `supersession_of_kind`.

    `item_event` holds an item's mint, the aliases opened after it, the aliases
    closed other than by a supersession, and the dated link changes of the
    MusicBrainz rows it currently holds (`item_id` is NULL when no current
    alias holds the row).  An alias opened or closed at the instant of a
    supersession of its item was moved by it, not attached or closed, so
    `moved_in` and `moved_out` exclude it.  The first MusicBrainz alias opened
    later on an item that already holds a Discogs one is `linked_at_ingest`.
    Supersession events are left to each view, which counts them per side or
    once.
    """
    literal = _sql_literal(kind)
    return f"""
kind_alias AS (
    SELECT alias.native_id, alias.provider, alias.external_id, alias.valid_from, alias.valid_to,
           min(alias.valid_from) OVER item AS mint,
           min(alias.valid_from) FILTER (WHERE alias.provider = 'discogs') OVER item AS discogs_at
    FROM public.provider_aliases AS alias
    JOIN public.catalog_items AS catalog_item ON catalog_item.id = alias.native_id AND catalog_item.kind = {literal}
    WINDOW item AS (PARTITION BY alias.native_id)
),
moved_in AS (
    SELECT survivor_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions
    UNION
    SELECT superseded_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL
),
moved_out AS (
    SELECT superseded_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions
    UNION
    SELECT survivor_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL
),
later AS (
    SELECT kind_alias.native_id, kind_alias.provider, kind_alias.valid_from, kind_alias.discogs_at,
           row_number() OVER (
               PARTITION BY kind_alias.native_id, kind_alias.provider = 'musicbrainz'
               ORDER BY kind_alias.valid_from, kind_alias.external_id
           ) AS position
    FROM kind_alias
    LEFT JOIN moved_in ON moved_in.item_id = kind_alias.native_id AND moved_in.at = kind_alias.valid_from
    WHERE kind_alias.valid_from > kind_alias.mint AND moved_in.item_id IS NULL
),
item_event AS (
    SELECT DISTINCT native_id AS item_id, mint AS at, 'minted' AS type, 'groovemap' AS dated_from
    FROM kind_alias
    UNION ALL
    SELECT native_id, valid_from,
           CASE WHEN provider = 'musicbrainz' AND discogs_at IS NOT NULL AND position = 1
                THEN 'linked_at_ingest' ELSE 'evidence_attached' END,
           'groovemap'
    FROM later
    UNION ALL
    SELECT kind_alias.native_id, kind_alias.valid_to, 'alias_closed', 'groovemap'
    FROM kind_alias
    LEFT JOIN moved_out ON moved_out.item_id = kind_alias.native_id AND moved_out.at = kind_alias.valid_to
    WHERE kind_alias.valid_to IS NOT NULL AND moved_out.item_id IS NULL
    UNION ALL
    SELECT holder.native_id, link.event_at, link.event,
           CASE link.dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END
    FROM public.identity_link_events AS link
    LEFT JOIN public.provider_aliases AS holder
           ON holder.provider = link.provider AND holder.entity_kind = link.entity_kind
          AND holder.external_id = link.external_id AND holder.valid_to IS NULL
    WHERE link.provider = 'musicbrainz' AND link.entity_kind = {literal}
),
supersession_of_kind AS (
    SELECT supersession.*
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = {literal}
)"""  # noqa: S608 -- KIND is one of the module's own catalog kinds, not caller input


def _ledger_edition_events_select() -> str:
    """Return the full recompute of `identity_ledger_edition_events`: every non-mint event per edition.

    One row per (edition, instant, type) with the number of events behind it.
    A supersession counts once per side, and each side resolves one hop, so a
    merge's two sides land on the survivor as two events.
    """
    return f"""
WITH {_ledger_item_events("release")},
side_event AS (
    SELECT item_id, at, type, dated_from FROM item_event WHERE type <> 'minted' AND item_id IS NOT NULL
    UNION ALL
    SELECT side.item_id, supersession.valid_from,
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap'
    FROM supersession_of_kind AS supersession
    CROSS JOIN LATERAL (VALUES (supersession.superseded_id), (supersession.survivor_id)) AS side (item_id)
    UNION ALL
    SELECT side.item_id, supersession.valid_to, 'reverted', 'groovemap'
    FROM supersession_of_kind AS supersession
    CROSS JOIN LATERAL (VALUES (supersession.superseded_id), (supersession.survivor_id)) AS side (item_id)
    WHERE supersession.valid_to IS NOT NULL
)
SELECT COALESCE(edition_open.survivor_id, side_event.item_id) AS edition_id, side_event.at, side_event.type, count(*) AS events
FROM side_event
{_ledger_resolved("edition_open", "side_event.item_id")}
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_edition_parents_select(evented: str) -> str:
    """Return every work parent of each edition EVENTED names, a query of `edition_id`.

    An edition's members are itself and the items it currently survives.  A
    member's current Discogs release alias names a master through
    `graph.derived_from`, and its current MusicBrainz release alias names a
    release group through `musicbrainz.releases`; each parent is that master's
    current alias, resolved one hop.  An edition with two rows disagrees about
    its work.
    """
    return f"""
WITH evented AS MATERIALIZED ({evented}),
member AS MATERIALIZED (
    SELECT edition_id, edition_id AS item_id FROM evented
    UNION
    SELECT supersession.survivor_id, supersession.superseded_id
    FROM public.catalog_item_supersessions AS supersession
    JOIN evented ON evented.edition_id = supersession.survivor_id
    WHERE supersession.valid_to IS NULL
),
member_mbid AS MATERIALIZED (
    SELECT member.edition_id, release.external_id::uuid AS mbid
    FROM member
    JOIN public.provider_aliases AS release ON release.native_id = member.item_id
    WHERE release.provider = 'musicbrainz' AND release.entity_kind = 'release' AND release.valid_to IS NULL
),
edition_parent AS (
    SELECT member.edition_id, COALESCE(work_open.survivor_id, master.native_id) AS work_id
    FROM member
    JOIN public.provider_aliases AS release
      ON release.native_id = member.item_id AND release.provider = 'discogs'
     AND release.entity_kind = 'release' AND release.valid_to IS NULL
    JOIN graph.derived_from AS derived ON derived.release_id = release.external_id
    JOIN public.provider_aliases AS master
      ON master.provider = 'discogs' AND master.entity_kind = 'master'
     AND master.external_id = derived.master_id AND master.valid_to IS NULL
    {_ledger_resolved("work_open", "master.native_id")}
    UNION
    SELECT member_mbid.edition_id, COALESCE(work_open.survivor_id, master.native_id)
    FROM member_mbid
    JOIN musicbrainz.releases AS mb_release ON mb_release.mbid = member_mbid.mbid
    JOIN public.provider_aliases AS master
      ON master.provider = 'musicbrainz' AND master.entity_kind = 'master'
     AND master.external_id = mb_release.release_group_mbid::text AND master.valid_to IS NULL
    {_ledger_resolved("work_open", "master.native_id")}
)
SELECT DISTINCT edition_id, work_id FROM edition_parent
"""  # noqa: S608 -- composed of module constants only


def _ledger_work_summary_select(events: str, parents: str, works: str = "") -> str:
    """Return the works list's rows from EVENTS and PARENTS, per event filter, limited by the join WORKS.

    One row per work with `event = 'any'`, over every event type, and one per
    (work, event type).  `repaired_editions` counts the editions with a
    reattached, promoted, or reverted event.  The unfiltered row is the
    sentinel `'any'` rather than NULL so `(event, work_id)` stays a unique key,
    and NULLs never compare equal.
    """
    return f"""
WITH by_type AS (
    SELECT parent.work_id, event.edition_id, event.type, min(event.at) AS first_at, max(event.at) AS last_at
    FROM {events} AS event
    JOIN {parents} AS parent ON parent.edition_id = event.edition_id
    {works}
    GROUP BY parent.work_id, event.edition_id, event.type
),
by_edition AS (
    SELECT work_id, edition_id, min(first_at) AS first_at, max(last_at) AS last_at, bool_or(type IN {_LEDGER_REPAIRS}) AS repaired
    FROM by_type
    GROUP BY work_id, edition_id
)
SELECT work_id, 'any'::text AS event, count(*) AS evented_editions, count(*) FILTER (WHERE repaired) AS repaired_editions,
       min(first_at) AS first_event, max(last_at) AS last_event
FROM by_edition
GROUP BY work_id
UNION ALL
SELECT work_id, type, count(*), count(*) FILTER (WHERE type IN {_LEDGER_REPAIRS}), min(first_at), max(last_at)
FROM by_type
GROUP BY work_id, type
"""  # noqa: S608 -- composed of module constants only


def _ledger_work_events_select(events: str, parents: str, works: str = "") -> str:
    """Return each work's distinct event instants from EVENTS and PARENTS, per event filter, limited by the join WORKS.

    Rows are `(event, work_id, at, prev_at, next_at)`: one per distinct instant at which any of
    the work's editions has an event of the filter, where `event` is `'any'` or an event type,
    the filter set `identity_ledger_work_summary` has.  `prev_at` and `next_at` are the work's
    previous and next instant of the same filter, NULL at either end of its history.  So for a
    window `[since, until)`, each work with an event of the filter in it has exactly one row with
    `at` in the window and `prev_at` NULL or before `since` (its first event in the window), and
    exactly one with `next_at` NULL or at or after `until` (its last).  The works list counts the
    first and pages the last, from an index on `(event, at)`, instead of grouping every event in
    range per work.  Both neighbours span the work's whole history, so a refresh recomputes every
    row of each dirty work.
    """
    return f"""
WITH work_at AS (
    SELECT parent.work_id, event.type, event.at
    FROM {events} AS event
    JOIN {parents} AS parent ON parent.edition_id = event.edition_id
    {works}
    GROUP BY parent.work_id, event.type, event.at
),
filtered AS (
    SELECT 'any'::text AS event, work_id, at FROM work_at GROUP BY work_id, at
    UNION ALL
    SELECT type, work_id, at FROM work_at
)
SELECT event, work_id, at, lag(at) OVER work AS prev_at, lead(at) OVER work AS next_at
FROM filtered
WINDOW work AS (PARTITION BY event, work_id ORDER BY at)
"""  # noqa: S608 -- composed of module constants only


def _ledger_density_select() -> str:
    """Return the full recompute of `identity_ledger_density`: events per UTC month, type, and provenance, per kind.

    catalog-api's density statement once for each catalog kind.  Unlike the
    edition views it counts every event, mints included, and a supersession
    once rather than per side; a link change no alias holds still counts.
    """
    branches = [
        f"""(
WITH {_ledger_item_events(kind)},
event AS (
    SELECT at, type, dated_from FROM item_event
    UNION ALL
    SELECT valid_from, CASE cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap'
    FROM supersession_of_kind
    UNION ALL
    SELECT valid_to, 'reverted', 'groovemap' FROM supersession_of_kind WHERE valid_to IS NOT NULL
)
SELECT {_sql_literal(kind)}::text AS kind, {_ledger_month("at")} AS month, type, dated_from, count(*) AS events
FROM event
GROUP BY 1, 2, 3, 4
)"""  # noqa: S608 -- KIND is one of the module's own catalog kinds, not caller input
        for kind in _LEDGER_KINDS
    ]
    return "\nUNION ALL\n".join(branches)


def _ledger_verify_function() -> str:
    """Return `identity_ledger_verify()`: the full recompute, compared with the tables in one statement.

    One row per table with the rows the recompute has and the table lacks
    (`missing`), the rows the table has and the recompute lacks (`unexpected`),
    and the changes still waiting for a refresh (`pending_changes`).  One
    statement is one snapshot, so a concurrent refresh cannot show as a
    difference, and it writes nothing, so a read-only login can run it.  The
    comparison means "the ledger is correct" only when `pending_changes` is 0;
    otherwise differences are the work the next refresh still has to do.  It
    costs what one full recompute does.
    """
    events, parents, summary, work_events, density = IDENTITY_LEDGER_VIEWS
    compare = "\n    UNION ALL\n".join(
        f"""    SELECT {_sql_literal(view)}::text,
           (SELECT count(*) FROM (TABLE {recomputed} EXCEPT SELECT {columns} FROM public.{view}) AS missing),
           (SELECT count(*) FROM (SELECT {columns} FROM public.{view} EXCEPT TABLE {recomputed}) AS unexpected)"""  # noqa: S608 -- module constants
        for view, recomputed, columns in (
            (events, "recomputed_events", "edition_id, at, type, events"),
            (parents, "recomputed_parents", "edition_id, work_id"),
            (summary, "recomputed_summary", "work_id, event, evented_editions, repaired_editions, first_event, last_event"),
            (work_events, "recomputed_work_events", "event, work_id, at, prev_at, next_at"),
            (density, "recomputed_density", "kind, month, type, dated_from, events"),
        )
    )
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_verify()
RETURNS TABLE (relation text, missing bigint, unexpected bigint, pending_changes bigint)
LANGUAGE sql
STABLE
AS $identity_ledger_verify$
WITH recomputed_events AS MATERIALIZED ({_ledger_edition_events_select()}),
recomputed_parents AS MATERIALIZED ({_ledger_edition_parents_select("SELECT DISTINCT edition_id FROM recomputed_events")}),
recomputed_summary AS MATERIALIZED ({_ledger_work_summary_select("recomputed_events", "recomputed_parents")}),
recomputed_work_events AS MATERIALIZED ({_ledger_work_events_select("recomputed_events", "recomputed_parents")}),
recomputed_density AS MATERIALIZED ({_ledger_density_select()}),
pending AS (
    SELECT (SELECT count(*) FROM public.identity_ledger_changes)
         + (SELECT count(*) FROM public.identity_ledger_density_changes) AS changes
),
compared (relation, missing, unexpected) AS (
{compare}
)
SELECT compared.relation, compared.missing, compared.unexpected, pending.changes FROM compared CROSS JOIN pending
$identity_ledger_verify$
"""  # noqa: S608 -- composed of module constants only


def _ledger_capture_functions() -> list[tuple[str, str]]:
    """Return the capture functions, each writing one statement's changes to the logs.

    They run once per statement over its transition tables, so a statement that
    changes nothing (`ON CONFLICT DO NOTHING` on a row already there) writes nothing.
    What each records:

    - an alias: its item, and for a master alias the key that finds its editions
      backwards, which must be logged because the row may be gone by the refresh;
    - an item: itself, because `kind_alias` joins it;
    - a supersession: both sides, and its density delta;
    - a link event: its release's key, for `edition_events`, and its density delta;
    - a `graph.derived_from` or `musicbrainz.releases` row: the release's key.
    """

    def function(name: str, body: str) -> tuple[str, str]:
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
{body}
    RETURN NULL;
END
${name}$
""",
        )

    def each(statements: str) -> str:
        """Return STATEMENTS once per transition table the operation has, as `{rows}` with its `{sign}`."""
        return "\n".join(
            f"    IF TG_OP <> {_sql_literal(absent)} THEN\n{statements.replace('{rows}', table).replace('{sign}', sign)}\n    END IF;"
            for table, absent, sign in (("new_rows", "DELETE", "1"), ("old_rows", "INSERT", "-1"))
        )

    alias = each(
        """        INSERT INTO public.identity_ledger_changes (item_id, provider, entity_kind, external_id)
        SELECT native_id,
               CASE WHEN entity_kind = 'master' THEN provider END,
               CASE WHEN entity_kind = 'master' THEN entity_kind END,
               CASE WHEN entity_kind = 'master' THEN external_id END
        FROM {rows};""",
    )
    item = each("        INSERT INTO public.identity_ledger_changes (item_id) SELECT id FROM {rows};")
    supersession = each(
        f"""        INSERT INTO public.identity_ledger_changes (item_id)
        SELECT superseded_id FROM {{rows}} UNION ALL SELECT survivor_id FROM {{rows}};
        INSERT INTO public.identity_ledger_density_changes (kind, month, type, dated_from, delta)
        SELECT superseded.kind, {_ledger_month("event.at")}, event.type, 'groovemap', {{sign}}
        FROM (
            SELECT superseded_id, valid_from AS at,
                   CASE cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END AS type
            FROM {{rows}}
            UNION ALL
            SELECT superseded_id, valid_to, 'reverted' FROM {{rows}} WHERE valid_to IS NOT NULL
        ) AS event
        JOIN public.catalog_items AS superseded ON superseded.id = event.superseded_id;""",  # noqa: S608 -- composed of module constants only
    )
    link = each(
        f"""        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT provider, entity_kind, external_id FROM {{rows}} WHERE entity_kind = 'release';
        INSERT INTO public.identity_ledger_density_changes (kind, month, type, dated_from, delta)
        SELECT entity_kind, {_ledger_month("event_at")}, event,
               CASE dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END, {{sign}}
        FROM {{rows}}
        WHERE provider = 'musicbrainz' AND entity_kind IN {_LEDGER_KINDS_SQL};""",  # noqa: S608 -- composed of module constants only
    )
    derived_from = each(
        """        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'discogs', 'release', release_id FROM {rows};""",
    )
    # A load upserts every release, so an update records only a release group that moved.
    mb_release = f"""    IF TG_OP = 'UPDATE' THEN
        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'musicbrainz', 'release', moved.mbid::text
        FROM (
            (SELECT mbid, release_group_mbid FROM new_rows EXCEPT SELECT mbid, release_group_mbid FROM old_rows)
            UNION
            (SELECT mbid, release_group_mbid FROM old_rows EXCEPT SELECT mbid, release_group_mbid FROM new_rows)
        ) AS moved;
        RETURN NULL;
    END IF;
{
        each(
            '''        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'musicbrainz', 'release', mbid::text FROM {rows} WHERE release_group_mbid IS NOT NULL;''',
        )
    }"""  # noqa: S608 -- composed of module constants only
    return [
        function("identity_ledger_capture_aliases", alias),
        function("identity_ledger_capture_items", item),
        function("identity_ledger_capture_supersessions", supersession),
        function("identity_ledger_capture_links", link),
        function("identity_ledger_capture_derived_from", derived_from),
        function("identity_ledger_capture_mb_releases", mb_release),
        function("identity_ledger_capture_rebuild", "    INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);"),
    ]
