"""The four Discogs entity tables (artists, labels, masters, releases) and their indexes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from groovemap_schema.pg.retired_indexes import _drop_unread_index


if TYPE_CHECKING:
    from collections.abc import Iterator


# The four Discogs entity tables.  Each has the same base structure:
#   data_id VARCHAR PRIMARY KEY  — Discogs numeric ID as a string
#   hash    VARCHAR NOT NULL     — SHA-256 of the record, used for change detection
#   data    JSONB   NOT NULL     — full Discogs record document
_ENTITY_TABLES = ["artists", "labels", "masters", "releases"]

# Table-specific JSONB field indexes, as (name, sql_string) pairs.
# Plain string literals are safe here because all table/column names are
# hardcoded constants, not user-supplied values.
_SPECIFIC_INDEXES: list[tuple[str, str]] = [
    # Artists
    (
        "idx_artists_name",
        _drop_unread_index("public.idx_artists_name"),
    ),
    # Labels
    (
        "idx_labels_name",
        _drop_unread_index("public.idx_labels_name"),
    ),
    # Masters
    (
        "idx_masters_title",
        _drop_unread_index("public.idx_masters_title"),
    ),
    (
        "idx_masters_year",
        _drop_unread_index("public.idx_masters_year"),
    ),
    # Releases
    (
        "idx_releases_title",
        _drop_unread_index("public.idx_releases_title"),
    ),
    (
        "idx_releases_year",
        _drop_unread_index("public.idx_releases_year"),
    ),
    (
        "idx_releases_country",
        "CREATE INDEX IF NOT EXISTS idx_releases_country ON releases ((data->>'country'))",
    ),
    (
        "idx_releases_genres",
        _drop_unread_index("public.idx_releases_genres"),
    ),
    (
        "idx_releases_labels",
        _drop_unread_index("public.idx_releases_labels"),
    ),
    # Catalog identifiers and manufacturing credits (ADR 0011) — GIN indexes on
    # the additive identifiers/companies blocks for containment queries. Exact
    # lookup (barcode, catalogue number) resolves through provider_aliases
    # instead; these serve analytical containment queries.
    (
        "idx_releases_identifiers",
        _drop_unread_index("public.idx_releases_identifiers"),
    ),
    (
        "idx_releases_companies",
        _drop_unread_index("public.idx_releases_companies"),
    ),
    # Canonical media block (ADR 0007) — additive column. Its GIN index on the family-id list
    # is retired: the media filter reads `release_search.media_families` instead.
    (
        "releases add media column",
        "ALTER TABLE releases ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    (
        "idx_releases_media_families",
        _drop_unread_index("public.idx_releases_media_families"),
    ),
    # Full-text search GIN indexes — used by /api/search
    (
        "idx_artists_fts",
        "CREATE INDEX IF NOT EXISTS idx_artists_fts ON artists USING GIN (to_tsvector('english', COALESCE(data->>'name', '')))",
    ),
    (
        "idx_labels_fts",
        "CREATE INDEX IF NOT EXISTS idx_labels_fts ON labels USING GIN (to_tsvector('english', COALESCE(data->>'name', '')))",
    ),
    (
        "idx_masters_fts",
        "CREATE INDEX IF NOT EXISTS idx_masters_fts ON masters USING GIN (to_tsvector('english', COALESCE(data->>'title', '')))",
    ),
    (
        "idx_releases_fts",
        "CREATE INDEX IF NOT EXISTS idx_releases_fts ON releases USING GIN (to_tsvector('english', COALESCE(data->>'title', '')))",
    ),
]


def _entity_schema_statements() -> Iterator[tuple[str, str]]:
    """Yield each Discogs entity table followed by its shared indexes.

    Every statement is a plain string, never a `psycopg.sql` composition. The table names are the
    module constant `_ENTITY_TABLES`, not input, and the initializer's no-op probe (`_noop_probe`)
    reads only strings: a composed `CREATE INDEX IF NOT EXISTS` or `ADD COLUMN IF NOT EXISTS` is
    sent on every run, and takes SHARE or ACCESS EXCLUSIVE on its table even when the index or
    column already exists, so a re-run against a finished schema stopped behind any open reader or
    writer of these four tables (gm-database-schema-3o3j).
    """
    for table_name in _ENTITY_TABLES:
        yield (
            f"{table_name} table",
            f"""
                CREATE TABLE IF NOT EXISTS {table_name} (
                    data_id    VARCHAR PRIMARY KEY,
                    hash       VARCHAR NOT NULL,
                    data       JSONB   NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """,
        )
        # The `hash` index is retired, not created: see `_UNREAD_INDEX_DROPS`. Its statement keeps its
        # name and its place, which `tests/test_identity_schema.py` pins, and drops the index where
        # an earlier release built it.
        yield (f"idx_{table_name}_hash", _drop_unread_index(f"public.idx_{table_name}_hash"))
        index_name = f"idx_{table_name}_updated_at"
        yield (index_name, f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} (updated_at)")
        yield (f"{table_name} add gm_item_id column", f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS gm_item_id UUID")
        gm_index_name = f"idx_{table_name}_gm_item_id"
        yield (gm_index_name, f"CREATE INDEX IF NOT EXISTS {gm_index_name} ON {table_name} (gm_item_id)")
        # The producer stamps every record with the version of the dump it came from.
        # `discogs-sql-loader` guards its upserts with it, so a late event from an older dump cannot
        # overwrite a newer row. Expand only: nullable, no default and no backfill, so a row written
        # before reads NULL (version unknown) and a writer that does not name the column is unaffected.
        yield (f"{table_name} add dump_version column", f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS dump_version TEXT")
