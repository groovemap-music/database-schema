"""Indexes a decision retired: the unread-index drops and the btree-to-hash renames."""

from __future__ import annotations


# ── Unread indexes retired (gm-database-schema-zd7u) ─────────────────────────
# Each index below had zero scans on lux and no reader in any consumer repository, and
# `docs/audits/2026-11-14-unread-index-drops.md` holds the evidence and the indexes that stayed.
# A retired index keeps its statement name and position in the schema, because
# `tests/test_identity_schema.py` pins the legacy names as expand-only; only the SQL changes, from
# `CREATE INDEX IF NOT EXISTS` to the drop below. A fresh database never builds one, a database that
# has one loses it on its next schema-init, and a rerun is a no-op that takes no lock (`DROP INDEX
# IF EXISTS` on a missing index only raises a notice). It is not `CONCURRENTLY`: that cannot run in
# a transaction block, and a plain drop only unlinks files, so its table lock lasts milliseconds and
# is bounded by the schema-init `lock_timeout` like every other statement. Rollback is the
# index's original `CREATE INDEX`, kept in the audit, then a rebuild.
_UNREAD_INDEX_DROPS: tuple[str, ...] = (
    "public.idx_artists_hash",
    "public.idx_labels_hash",
    "public.idx_masters_hash",
    "public.idx_releases_hash",
    "public.idx_artists_name",
    "public.idx_labels_name",
    "public.idx_masters_title",
    "public.idx_releases_title",
    "public.idx_releases_labels",
    "public.idx_releases_identifiers",
    "public.idx_releases_companies",
    "insights.idx_release_rarity_gem",
    "musicbrainz.idx_mb_artists_name",
    "musicbrainz.idx_mb_labels_name",
    "musicbrainz.idx_mb_links_mbid",
    "graph.track_by_artist_reverse",
    # gm-database-schema-ntr5: the free-text key lookups, built for a PostgreSQL read of person and
    # company that went away when catalog-api removed its PostgreSQL graph backend (October 2026).
    # `graph.same_as_person_name_hash` stays: the embedding pipeline joins `same_as` on it.
    "graph.credited_to_company_id_hash",
    "graph.person_name_trgm",
    "graph.person_name_hash",
    "graph.company_company_id_hash",
    # gm-database-schema-ntr5 (from gm-catalog-api-q6fy): the search filters read
    # `public.release_search` and `public.master_search` after the title match, and cast the year
    # to `int`, so no query reaches these four.
    "public.idx_releases_year",
    "public.idx_masters_year",
    "public.idx_releases_genres",
    "public.idx_releases_media_families",
)


def _drop_unread_index(qualified_name: str) -> str:
    """Return the idempotent drop for one retired index, refusing a name not on the list."""
    if qualified_name not in _UNREAD_INDEX_DROPS:
        raise ValueError(f"{qualified_name} is not a retired index")
    return f"DROP INDEX IF EXISTS {qualified_name}"


# A btree entry cannot exceed 2704 bytes after compression, so a btree over a name or a
# title refuses the whole document the first time an unbounded one arrives. These six
# indexes exist for `=` and nothing reads them in order, so they are hash indexes now,
# which store a 32-bit hash per entry whatever the value's length. `IF NOT EXISTS` alone
# would keep the btree of the same name on a database that has one, so each is dropped
# first, only while it is still something other than a hash index. The drop loses nothing
# a reader could see: the index of that name comes back in the statement that follows.
_RETIRED_BTREE_INDEXES: tuple[str, ...] = (
    "public.idx_artists_name",
    "public.idx_labels_name",
    "public.idx_masters_title",
    "public.idx_releases_title",
    "musicbrainz.idx_mb_artists_name",
    "musicbrainz.idx_mb_labels_name",
)

_RETIRE_BTREE_INDEX = """
DO $retire_{tag}$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_class AS relation
        JOIN pg_am AS method ON method.oid = relation.relam
        WHERE relation.oid = to_regclass('{index}')
          AND method.amname <> 'hash'
    ) THEN
        DROP INDEX {index};
    END IF;
END
$retire_{tag}$
"""


def _retired_btree_index_statements() -> list[tuple[str, str]]:
    """Return the guarded drops that let a hash index take over a btree's name."""
    return [
        (f"{index} hash index migration", _RETIRE_BTREE_INDEX.format(tag=index.rsplit(".", 1)[-1], index=index).strip())
        for index in _RETIRED_BTREE_INDEXES
    ]
