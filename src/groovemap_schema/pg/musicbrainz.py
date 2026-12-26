"""The `musicbrainz` schema: its tables, indexes and retired indexes."""

from __future__ import annotations

from groovemap_schema.pg.retired_indexes import _drop_unread_index


# MusicBrainz tables — external music metadata and relationships
# Stores artist, label, and release data from MusicBrainz with cross-references to Discogs IDs.
def _widen_to_bigint(table: str, column: str) -> str:
    """Return a re-runnable widening of one MusicBrainz provider-id column.

    A bare `ALTER COLUMN ... TYPE BIGINT` is only idempotent while nothing
    depends on the column: PostgreSQL refuses to retype a column a view reads,
    even when the requested type is the one it already has. The `graph` schema
    exposes exactly these columns as the bridge between the MusicBrainz and
    Discogs halves of the property graph, so the rewrite is gated twice — on
    the column still being narrow, and on no view depending on it.

    The second gate is not theoretical. `_execute_schema_statements` logs a
    failing statement and continues, so an install whose column was still
    `integer` when a single earlier run failed transiently goes on to create
    the graph views in that same run. From then on the column is narrow *and*
    depended upon, and an unguarded ALTER raises `cannot alter type of a column
    used by a view or rule` on every subsequent startup — a permanent, noisy
    failure this path can never clear. Reaching that state is a migration
    problem, not a startup problem: retyping a column under a view needs a
    coordinated DROP ... CASCADE under the persistence contract's
    expand/migrate/contract rule. So the statement says so once, as a NOTICE,
    and succeeds.
    """
    qualified = f"musicbrainz.{table}"
    return f"""
        DO $widen$
        DECLARE
            current_type    text;
            dependent_views text;
        BEGIN
            SELECT data_type INTO current_type
            FROM information_schema.columns
            WHERE table_schema = 'musicbrainz'
              AND table_name = '{table}'
              AND column_name = '{column}';

            -- Absent (a fresh install has not created the table yet) or already
            -- wide: nothing to do, and nothing to say about it.
            IF current_type IS NULL OR current_type = 'bigint' THEN
                RETURN;
            END IF;

            -- A view reads the column through a rewrite rule, so pg_depend
            -- records the dependency from the rule to this exact attribute.
            SELECT string_agg(view_name, ', ' ORDER BY view_name)
            INTO dependent_views
            FROM (
                SELECT DISTINCT
                    dependent.relnamespace::regnamespace::text || '.' || dependent.relname AS view_name
                FROM pg_depend AS dependency
                JOIN pg_rewrite AS rule ON rule.oid = dependency.objid
                JOIN pg_class AS dependent ON dependent.oid = rule.ev_class
                WHERE dependency.classid = 'pg_rewrite'::regclass
                  AND dependency.refclassid = 'pg_class'::regclass
                  AND dependency.refobjid = '{qualified}'::regclass
                  AND dependency.refobjsubid = (
                      SELECT attribute.attnum
                      FROM pg_attribute AS attribute
                      WHERE attribute.attrelid = '{qualified}'::regclass
                        AND attribute.attname = '{column}'
                  )
                  AND dependent.relkind IN ('v', 'm')
                  AND dependent.oid <> '{qualified}'::regclass
            ) AS dependents;

            IF dependent_views IS NOT NULL THEN
                RAISE NOTICE
                    'skipping widen of {qualified}.{column}: still %, and % reads it. '
                    'Retyping a column a view depends on needs a coordinated '
                    'migration that recreates the dependent views, not a startup ALTER.',
                    current_type, dependent_views;
                RETURN;
            END IF;

            ALTER TABLE {qualified} ALTER COLUMN {column} TYPE BIGINT;
        END
        $widen$
        """  # noqa: S608 — `table` and `column` are module constants, never input


def _relationship_key_function() -> str:
    """Return the IMMUTABLE function keying one MusicBrainz relationship on a single hash."""
    parts = [
        "source_mbid::text", "target_mbid::text", "source_entity_type", "target_entity_type",
        "relationship_type", "begin_date", "end_date", "attributes::text",
    ]  # fmt: skip
    prefixed = " ||\n            ".join(f"COALESCE(pg_catalog.length({part})::text || ':' || {part}, '-')" for part in parts)
    return f"""
        CREATE OR REPLACE FUNCTION musicbrainz.relationship_key(
            source_mbid uuid, target_mbid uuid, source_entity_type text, target_entity_type text,
            relationship_type text, begin_date text, end_date text, attributes jsonb)
        RETURNS bytea
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $relationship_key$
        SELECT pg_catalog.sha256(pg_catalog.convert_to(
            {prefixed}, 'UTF8'))
        $relationship_key$
        """


_MUSICBRAINZ_TABLES: list[tuple[str, str]] = [
    (
        "musicbrainz schema",
        "CREATE SCHEMA IF NOT EXISTS musicbrainz",
    ),
    (
        "musicbrainz.artists table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.artists (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            sort_name TEXT,
            type TEXT,
            gender TEXT,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            area TEXT,
            begin_area TEXT,
            end_area TEXT,
            disambiguation TEXT,
            discogs_artist_id BIGINT,
            aliases JSONB,
            tags JSONB,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.labels table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.labels (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            type TEXT,
            label_code INTEGER,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            area TEXT,
            disambiguation TEXT,
            discogs_label_id BIGINT,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.releases table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.releases (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            barcode TEXT,
            status TEXT,
            release_group_mbid UUID,
            discogs_release_id BIGINT,
            data JSONB,
            media JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    # Canonical media block (ADR 0007), additive for existing installs.
    (
        "musicbrainz.releases.media column",
        "ALTER TABLE musicbrainz.releases ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    (
        "musicbrainz.release_groups table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.release_groups (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            type TEXT,
            secondary_types JSONB,
            first_release_date TEXT,
            disambiguation TEXT,
            discogs_master_id BIGINT,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.relationships table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.relationships (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source_mbid UUID NOT NULL,
            target_mbid UUID NOT NULL,
            source_entity_type TEXT NOT NULL,
            target_entity_type TEXT NOT NULL,
            relationship_type TEXT NOT NULL,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            attributes JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    # The legacy five-column key (source_mbid, target_mbid, source_entity_type, target_entity_type,
    # relationship_type) let two genuinely distinct MusicBrainz relationship instances that only differ by
    # date range (a re-joined band membership) or attributes (a multi-instrument performer credit) collapse
    # into one row: the second INSERT's ON CONFLICT DO UPDATE silently overwrote the first. The eight-column
    # key replaced it, and `musicbrainz.relationships_key` below now carries that rule. CREATE TABLE IF NOT
    # EXISTS won't alter a pre-existing table, so a database that still has the five-column constraint
    # loses it here. Its name is autogenerated by Postgres, so it is located by its column set. This
    # statement never adds `relationships_natural_key` back: that constraint is retired (see
    # "musicbrainz.relationships_natural_key retire" below), and re-adding it on every start would undo
    # the retirement.
    (
        "musicbrainz.relationships retire the five-column natural key",
        """DO $mb_rel_key$
        DECLARE
            old_name TEXT;
        BEGIN
            SELECT c.conname INTO old_name
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'musicbrainz'
              AND t.relname = 'relationships'
              AND c.contype = 'u'
              AND c.conname <> 'relationships_natural_key'
              AND c.conkey = ARRAY(
                  SELECT a.attnum
                  FROM pg_attribute a
                  WHERE a.attrelid = t.oid
                    AND a.attname IN (
                        'source_mbid', 'target_mbid', 'source_entity_type',
                        'target_entity_type', 'relationship_type'
                    )
                  ORDER BY a.attnum
              );

            IF old_name IS NOT NULL THEN
                EXECUTE format('ALTER TABLE musicbrainz.relationships DROP CONSTRAINT IF EXISTS %I', old_name);
            END IF;
        END
        $mb_rel_key$""",
    ),
    # The one key on a MusicBrainz relationship: a SHA-256 over the eight values the retired
    # `relationships_natural_key` constraint covered, in a unique index (32 bytes of key per row against a
    # constraint that carried a jsonb column). `musicbrainz-sql-loader` v0.6.0 names it as its conflict
    # target: `ON CONFLICT (musicbrainz.relationship_key(<eight columns>))`. The function is a call the
    # planner does not inline: its body uses `convert_to`, which is STABLE, so the call is kept as written
    # in the index and an `ON CONFLICT` target is matched to the index by repeating the expression exactly,
    # argument order included. Every field is length-prefixed and a missing one is a distinct marker, so
    # `('ab', 'c')` and `('a', 'bc')` are two keys, and a NULL date is neither an empty string nor another
    # value (two NULL dates are the same key, the old `NULLS NOT DISTINCT` rule). `attributes` is hashed as
    # jsonb text, which is canonical for key order; a number keeps its written scale, so `1` and `1.0` are
    # two keys where jsonb equality calls them one. With the constraint retired, that pair is two rows.
    (
        "musicbrainz.relationship_key function",
        _relationship_key_function(),
    ),
    (
        "musicbrainz.relationships_key index",
        """CREATE UNIQUE INDEX IF NOT EXISTS relationships_key ON musicbrainz.relationships (
            musicbrainz.relationship_key(
                source_mbid, target_mbid, source_entity_type, target_entity_type,
                relationship_type, begin_date, end_date, attributes
            )
        )""",
    ),
    # Breaking step of the hash-key change: retire the eight-column constraint. After this an
    # `ON CONFLICT (source_mbid, target_mbid, ..., attributes)` target finds no constraint and fails with
    # "there is no unique or exclusion constraint matching the ON CONFLICT specification", so it runs only
    # once `musicbrainz-sql-loader` v0.6.0 or later (the hash conflict target) is the writer, and before
    # MusicBrainz is enabled (the contract's `musicbrainz_relationship_key.retirement` names the order).
    # It is guarded: the constraint is dropped only when `relationships_key` exists, is unique and is valid,
    # so a failed or still-running `CREATE UNIQUE INDEX CONCURRENTLY` never leaves the table with no key.
    # Dropping a constraint takes a short ACCESS EXCLUSIVE lock whatever the row count; it is a catalog
    # change and a file removal, not a scan. Applying twice changes nothing.
    (
        "musicbrainz.relationships_natural_key retire",
        """DO $retire_mb_rel_natural_key$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'musicbrainz.relationships'::regclass
                  AND conname = 'relationships_natural_key'
            ) THEN
                RETURN;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_index
                WHERE indexrelid = to_regclass('musicbrainz.relationships_key')
                  AND indrelid = 'musicbrainz.relationships'::regclass
                  AND indisunique AND indisvalid AND indisready
            ) THEN
                RAISE NOTICE
                    'keeping relationships_natural_key: relationships_key is missing or not valid, '
                    'so the table would be left with no key';
                RETURN;
            END IF;

            ALTER TABLE musicbrainz.relationships DROP CONSTRAINT IF EXISTS relationships_natural_key;
        END
        $retire_mb_rel_natural_key$""",
    ),
    (
        "musicbrainz.external_links table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.external_links (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            mbid UUID NOT NULL,
            entity_type TEXT NOT NULL,
            service_name TEXT NOT NULL,
            url TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE (mbid, entity_type, service_name, url)
        )""",
    ),
    # `musicbrainz-sql-loader` delete-reconciliation key: unlike every other
    # MusicBrainz entity table, `relationships` and `external_links` were
    # declared with `created_at` only, so the loader had no column to detect a
    # row a re-extraction no longer produces. DDL ownership is this repository
    # alone, so the column is declared here rather than carried as a startup
    # ALTER in the loader. The loader refreshes `updated_at` on every upsert and
    # reconciles by deleting rows where `updated_at < run start`, the same
    # `purge_stale_rows` shape `discogs-sql-loader` already runs against the
    # Discogs entity tables' own `updated_at` (see `_entity_schema_statements`).
    # CREATE TABLE IF NOT EXISTS above is a no-op against an existing table, so
    # the column is added explicitly and idempotently.
    (
        "musicbrainz.relationships.updated_at column",
        "ALTER TABLE musicbrainz.relationships ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ),
    (
        "musicbrainz.external_links.updated_at column",
        "ALTER TABLE musicbrainz.external_links ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ),
    # Widen Discogs cross-reference IDs from INTEGER (int4, max 2,147,483,647)
    # to BIGINT. Discogs IDs are emitted as i64 by the extractor and release IDs
    # now exceed 2.1B, causing "integer out of range" on INSERT. CREATE TABLE
    # IF NOT EXISTS above won't alter pre-existing tables, so widen explicitly.
    # ALTER COLUMN ... TYPE BIGINT is a no-op when the column is already BIGINT.
    # Native identity (ADR 0009): additive, nullable native catalog item on each
    # MusicBrainz entity table, so a second catalog becomes more aliases rather
    # than a parallel schema joined by convention at read time.
    (
        "musicbrainz.artists.gm_item_id column",
        "ALTER TABLE musicbrainz.artists ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.labels.gm_item_id column",
        "ALTER TABLE musicbrainz.labels ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.releases.gm_item_id column",
        "ALTER TABLE musicbrainz.releases ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.release_groups.gm_item_id column",
        "ALTER TABLE musicbrainz.release_groups ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    # The producer stamps every record with the version of the dump it came from. `musicbrainz-sql-loader`
    # guards its upserts with it, so a late event from an older dump cannot overwrite a newer row.
    # Expand only: nullable, no default and no backfill, so a row written before reads NULL (version
    # unknown) and a writer that does not name the column is unaffected.
    (
        "musicbrainz.artists.dump_version column",
        "ALTER TABLE musicbrainz.artists ADD COLUMN IF NOT EXISTS dump_version TEXT",
    ),
    (
        "musicbrainz.labels.dump_version column",
        "ALTER TABLE musicbrainz.labels ADD COLUMN IF NOT EXISTS dump_version TEXT",
    ),
    (
        "musicbrainz.releases.dump_version column",
        "ALTER TABLE musicbrainz.releases ADD COLUMN IF NOT EXISTS dump_version TEXT",
    ),
    (
        "musicbrainz.release_groups.dump_version column",
        "ALTER TABLE musicbrainz.release_groups ADD COLUMN IF NOT EXISTS dump_version TEXT",
    ),
    (
        "musicbrainz.artists.discogs_artist_id widen to BIGINT",
        _widen_to_bigint("artists", "discogs_artist_id"),
    ),
    (
        "musicbrainz.labels.discogs_label_id widen to BIGINT",
        _widen_to_bigint("labels", "discogs_label_id"),
    ),
    (
        "musicbrainz.releases.discogs_release_id widen to BIGINT",
        _widen_to_bigint("releases", "discogs_release_id"),
    ),
    (
        "musicbrainz.release_groups.discogs_master_id widen to BIGINT",
        _widen_to_bigint("release_groups", "discogs_master_id"),
    ),
]


# MusicBrainz indexes — optimized queries for cross-database lookups
_MUSICBRAINZ_INDEXES: list[tuple[str, str]] = [
    (
        "idx_mb_artists_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_artists_discogs_id ON musicbrainz.artists (discogs_artist_id) WHERE discogs_artist_id IS NOT NULL",
    ),
    (
        "idx_mb_labels_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_labels_discogs_id ON musicbrainz.labels (discogs_label_id) WHERE discogs_label_id IS NOT NULL",
    ),
    (
        "idx_mb_releases_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_discogs_id ON musicbrainz.releases (discogs_release_id) WHERE discogs_release_id IS NOT NULL",
    ),
    (
        "idx_mb_releases_media_families",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_media_families ON musicbrainz.releases USING GIN ((media->'families'))",
    ),
    (
        "idx_mb_release_groups_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_release_groups_discogs_id ON musicbrainz.release_groups (discogs_master_id) WHERE discogs_master_id IS NOT NULL",
    ),
    (
        "idx_mb_artists_name",
        _drop_unread_index("musicbrainz.idx_mb_artists_name"),
    ),
    (
        "idx_mb_labels_name",
        _drop_unread_index("musicbrainz.idx_mb_labels_name"),
    ),
    (
        "idx_mb_rels_target",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_target ON musicbrainz.relationships (target_mbid)",
    ),
    (
        "idx_mb_rels_type",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_type ON musicbrainz.relationships (relationship_type)",
    ),
    # The sixteen `graph.mb_rel_<source>_<target>` views each filter on their own
    # ordered endpoint-type pair and inner-join both endpoint tables, and until
    # now nothing indexed that filter. The natural key leads with the source
    # identifier, so it is a uniqueness constraint rather than a useful access
    # path for the pair. Both directions are indexed because a relationship is
    # reached from its target as often as from its source.
    (
        "idx_mb_rels_endpoint_source",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_endpoint_source ON musicbrainz.relationships (source_entity_type, target_entity_type, source_mbid)",
    ),
    (
        "idx_mb_rels_endpoint_target",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_endpoint_target ON musicbrainz.relationships (source_entity_type, target_entity_type, target_mbid)",
    ),
    (
        "idx_mb_links_mbid",
        _drop_unread_index("musicbrainz.idx_mb_links_mbid"),
    ),
    (
        "idx_mb_links_service",
        "CREATE INDEX IF NOT EXISTS idx_mb_links_service ON musicbrainz.external_links (service_name)",
    ),
    # `musicbrainz-sql-loader`'s delete-reconciliation scan filters on
    # `updated_at < run start`, the same access path `idx_<table>_updated_at`
    # already serves for the Discogs entity tables in `_entity_schema_statements`.
    (
        "idx_mb_rels_updated_at",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_updated_at ON musicbrainz.relationships (updated_at)",
    ),
    (
        "idx_mb_links_updated_at",
        "CREATE INDEX IF NOT EXISTS idx_mb_links_updated_at ON musicbrainz.external_links (updated_at)",
    ),
    # MusicBrainz-only releases attach to a Discogs master mostly through the
    # release group's native-id alias (spike gm-design-1h2l, section 2), so the
    # strata read joins `releases` to `release_groups` on this column. Without the
    # index that join scans the table.
    (
        "idx_mb_releases_release_group_mbid",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_release_group_mbid ON musicbrainz.releases (release_group_mbid)",
    ),
    (
        "idx_mb_artists_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_artists_gm_item_id ON musicbrainz.artists (gm_item_id)",
    ),
    (
        "idx_mb_labels_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_labels_gm_item_id ON musicbrainz.labels (gm_item_id)",
    ),
    (
        "idx_mb_releases_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_gm_item_id ON musicbrainz.releases (gm_item_id)",
    ),
    (
        "idx_mb_release_groups_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_release_groups_gm_item_id ON musicbrainz.release_groups (gm_item_id)",
    ),
]


# idx_mb_rels_source (source_mbid) is retired and stays retired. It was first dropped because
# relationships_natural_key led with source_mbid; that constraint is gone too, so no index leads with
# source_mbid. A source_mbid lookup is answered by idx_mb_rels_endpoint_source (source_entity_type,
# target_entity_type, source_mbid) through PostgreSQL 18's B-tree skip scan, and no reader makes one
# without the endpoint types (see docs/architecture/musicbrainz.md, "MusicBrainz relationships: the hash key").
# Dropped where it exists, never recreated.
_MUSICBRAINZ_RETIRED_INDEXES: list[tuple[str, str]] = [
    (
        "idx_mb_rels_source retire",
        """DO $retire_mb_rels_source$
        BEGIN
            IF to_regclass('musicbrainz.idx_mb_rels_source') IS NOT NULL THEN
                DROP INDEX IF EXISTS musicbrainz.idx_mb_rels_source;
            END IF;
        END
        $retire_mb_rels_source$""",
    ),
]
