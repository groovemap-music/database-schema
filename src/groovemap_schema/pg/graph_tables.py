"""The loader-written graph tables: vertices, edges, derived edges and counters."""

from __future__ import annotations

from groovemap_schema.pg.graph_keys import (
    _COMBINED_KEY_RELATIONS,
    _FREE_TEXT_KEYS,
    _free_text_key_migration,
    _free_text_key_statements,
    _two_hash_key_migration,
)
from groovemap_schema.pg.retired_indexes import _drop_unread_index


# ── Loader-written graph relations (graph-table performance and Cypher coverage spikes) ───
# The relations below are TABLES, not views, and this repository does not write
# a single row into any of them. `discogs-sql-loader` owns every one except the
# `medium`, `media_family`, and `issued_on` rows carrying `source =
# 'musicbrainz'`, which `musicbrainz-sql-loader` upserts alongside them. The
# initializer's whole job here is to declare the shape and the indexes and then
# get out of the way; an empty table on a fresh database is the expected state
# until a loader runs.
#
# Why tables at all, when the phase 0 views already produced the same rows:
# The graph-table performance spike measured the views and found every hot edge
# re-unnesting a JSONB document per query, unable to carry an index, and unable
# to be entered from the target end at all. Its recommendation is these tables
# with both directions indexed. The Cypher coverage spike Table 2 and
# Table 3 are the shapes, keys, indexes, and owners; nothing here invents one.
#
# Three rules hold across the whole set:
#
# - **Every key column is `text`.** PostgreSQL 19 beta 3 cannot resolve an
#   equality operator for a `character varying` property-graph vertex key, which
#   is why the phase 0 Discogs vertex views carried appended `<entity>_key`
#   restatements. Tables written as `text` from the start need no such
#   workaround, and the four appended columns are retired with them.
# - **Every edge table is indexed in both directions.** The primary key serves
#   the forward walk and a second index serves the reverse, because the ported
#   Cypher enters these edges from the target end as often as from the source.
#   An edge table indexed one way only reproduces the exact failure the views
#   have.
# - **No foreign key to any base table.** A loader writes an edge in the same
#   transaction as the document it came from and may legitimately reach an
#   entity it has not ingested yet, exactly as `graphinator` merges a target
#   node as it writes the edge. Resolution is the property graph's job.

# Retiring a phase 0 view is the one place this schema drops anything, and it
# drops only a relation it is replacing in the same pass, only when a view of
# that name is actually still there. A fresh database drops nothing; a second
# apply finds a table rather than a view and drops nothing either. CASCADE is
# retained for compatibility with databases that applied the former SQL/PGQ
# declaration; PostgreSQL removes dependent objects before the replacement
# table is created.
_VIEW_TO_TABLE_MIGRATION = """
DO ${tag}$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_class AS relation
        JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
        WHERE namespace.nspname = 'graph'
          AND relation.relname = '{relation}'
          AND relation.relkind = 'v'
    ) THEN
        DROP VIEW graph.{relation} CASCADE;
    END IF;
END
${tag}$
"""

# The same guard for the four Discogs vertex relations that stay views. Their
# key column is being retyped from `character varying` to `text` and their
# appended `<entity>_key` restatement removed, and `CREATE OR REPLACE VIEW`
# refuses both. The condition is the retype itself rather than the presence of
# the appended column, so the guard is self-healing from any half-applied state
# and is a no-op the moment the key already reads as `text`.
_KEY_RETYPE_MIGRATION = """
DO ${tag}$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'graph'
          AND table_name = '{relation}'
          AND column_name = '{column}'
          AND data_type <> 'text'
    ) THEN
        DROP VIEW graph.{relation} CASCADE;
    END IF;
END
${tag}$
"""

# Trigram indexes are what the six full-text query functions the coverage spike
# found need, and they are the reason `graph.genre`, `graph.style`, and
# `graph.person` had to stop being views: a view cannot carry an index at all.
# The extension is created first (`_PG_TRGM_STATEMENT`, in `graph_views`), but a deployment whose role cannot create one
# should lose the index rather than the schema, so each index is guarded on the
# extension actually being present instead of assuming the CREATE succeeded.
_TRIGRAM_INDEX = """
DO ${tag}$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        CREATE INDEX IF NOT EXISTS {index} ON graph.{relation} USING GIN ({column} gin_trgm_ops);
    END IF;
END
${tag}$
"""


def _view_to_table_migration(relation: str) -> tuple[str, str]:
    """Return the guarded statement retiring one phase 0 view before its table."""
    return (
        f"graph.{relation} view-to-table migration",
        _VIEW_TO_TABLE_MIGRATION.format(tag=f"retire_{relation}", relation=relation).strip(),
    )


def _key_retype_migration(relation: str, column: str) -> tuple[str, str]:
    """Return the guarded statement letting one vertex view republish a text key."""
    return (
        f"graph.{relation} key-type migration",
        _KEY_RETYPE_MIGRATION.format(tag=f"retype_{relation}", relation=relation, column=column).strip(),
    )


def _table(relation: str, columns: str) -> tuple[str, str]:
    """Return the named CREATE TABLE IF NOT EXISTS statement for one relation.

    COLUMNS is written the way it reads best — aligned across several lines for
    a wide relation, on one line for a relation with a single column — so the
    body is re-indented here rather than at every call site.
    """
    body = "\n".join(line if line.startswith(" ") else f"    {line}" for line in columns.strip(chr(10)).rstrip().splitlines())
    return (f"graph.{relation} table", f"CREATE TABLE IF NOT EXISTS graph.{relation} (\n{body}\n)")


def _table_index(relation: str, suffix: str, columns: str) -> tuple[str, str]:
    """Return a named secondary index on one graph table."""
    index = f"{relation}_{suffix}"
    return (f"graph.{index} index", f"CREATE INDEX IF NOT EXISTS {index} ON graph.{relation} ({columns})")


# `ANALYZE` estimates `n_distinct` for a column from a 30,000-row sample, and for
# `graph.credited_on.release_id` it reads that sample as few releases: on production
# (2026-11-07, 71.8M rows) it stored 1.93M distinct values where `count(DISTINCT)`
# finds 10.43M (9.71M under the four kept categories). Credits cluster on a release
# (about 6.9 rows each), so most sampled releases show up once and the estimator
# cannot see the many it missed. The planner then sized the `SELECT DISTINCT
# release_id` the analytics embedding pipeline runs (`_CREDITED_RELEASE_IDS_SQL`)
# at 1.93M groups, 5x short, and its HashAggregate spilled 1.04 GB to temp in 29.7 s.
# A negative `n_distinct` is a fraction of the row count, so the declaration holds as
# the table grows; 0.145 is production's measured 10.43M / 71.81M. It is a catalog-only
# change that the next `ANALYZE` applies: no table rewrite, only a SHARE UPDATE
# EXCLUSIVE lock, and a no-op when repeated.
#
# `graph.track_credited_on.release_id` clusters the same way, harder: production
# (2026-11-08, 91.3M rows) stored 561,395 distinct values, and `count(DISTINCT)`
# times out at 120 s, so the real count is taken from five index-range slices of
# `release_id` (first character 2, 3, 4, 5 and 7; 4.4M to 17.2M rows each). They
# agree on 0.0724 to 0.0759 distinct per row (about 6.8M in all, 12x the stored
# figure), so the declared 0.074 is that ratio. The planner's consumers there are
# the release-keyed walks over `track_credited_on_key`.
_RELEASE_ID_DISTINCT_FRACTIONS = {"credited_on": 0.145, "track_credited_on": 0.074}


def _release_id_distinct_statement(relation: str) -> tuple[str, str]:
    """Return the statement pinning RELATION's `release_id` distinct-value estimate."""
    fraction = _RELEASE_ID_DISTINCT_FRACTIONS[relation]
    return (
        f"graph.{relation}.release_id n_distinct",
        f"ALTER TABLE graph.{relation} ALTER COLUMN release_id SET (n_distinct = -{fraction})",
    )


def _trigram_index(relation: str, column: str) -> tuple[str, str]:
    """Return the extension-guarded GIN trigram index autocomplete reads."""
    index = f"{relation}_{column}_trgm"
    return (
        f"graph.{index} index",
        _TRIGRAM_INDEX.format(tag=f"trgm_{relation}", index=index, relation=relation, column=column).strip(),
    )


# The six vertex relations that were `SELECT DISTINCT` over a full unnest of
# every release and every master to yield a few hundred rows. Each keeps exactly
# the columns its phase 0 view published, so the property graph's property lists
# do not move; only the shape underneath them does.
def _vertex_table_statements() -> list[tuple[str, str]]:
    """Return the name-keyed vertex tables and their indexes."""
    return [
        _table("genre", "name text PRIMARY KEY"),
        _trigram_index("genre", "name"),
        _table("style", "name text PRIMARY KEY"),
        _trigram_index("style", "name"),
        # `:Person` is keyed on the verbatim credit name, exactly as Neo4j keys
        # it. Folding it here would key the vertex differently from the node, and
        # truncating it would merge two people, so the name stays whole and the
        # key is enforced over its hash; see `_FREE_TEXT_KEYS`.
        _table("person", "name text NOT NULL"),
        *_free_text_key_statements("person"),
        # Person autocomplete is a Neo4j read; the PostgreSQL one this index was for went away.
        ("graph.person_name_trgm retirement", _drop_unread_index("graph.person_name_trgm")),
        _table("media_family", "name text PRIMARY KEY"),
        _table(
            "medium",
            """
    medium_id text PRIMARY KEY,
    family    text,
    label     text
""",
        ),
        # The producer's identity rule for a company is the loader's to apply and
        # is deliberately NOT recomputed here: a whole Discogs id of at least one
        # when the source supplies one, otherwise `name:` followed by the name
        # case-folded with inner whitespace collapsed and punctuation left alone.
        # The phase 0 view approximated Python's `casefold` with SQL `lower`,
        # which disagrees on the German eszett and a handful of other characters.
        # `discogs-sql-loader` writes the rule's own answer, so the approximation
        # retires with the view rather than being carried forward as a generated
        # column that would re-introduce it. That `name:` branch is why the key is
        # free text and goes through `_FREE_TEXT_KEYS` as `:Person` does.
        _table(
            "company",
            """
    company_id       text NOT NULL,
    name             text,
    discogs_label_id text
""",
        ),
        *_free_text_key_statements("company"),
    ]


# Table 2 of the coverage spike, in its own order. Each entry is the relation,
# its column block, the reverse index that makes the target-end walk cheap, and
# any extra index the table lists. `part_of`, `in_family`, and `sublabel_of` are
# absent on purpose and stay views; see `_discogs_edge_views` and `_credit_views`.
# A relation with no reverse index here takes its directions from `_FREE_TEXT_KEYS`: the
# unique key is the walk from the fixed-size end, and a lookup index, where there is one,
# the walk from the free-text end.
_EDGE_TABLES: list[tuple[str, str, str | None, tuple[tuple[str, str], ...]]] = [
    (
        "by_artist",
        """
    release_id text NOT NULL,
    artist_id  text NOT NULL,
    PRIMARY KEY (release_id, artist_id)
""",
        "artist_id, release_id",
        (),
    ),
    (
        "on_label",
        """
    release_id text NOT NULL,
    label_id   text NOT NULL,
    PRIMARY KEY (release_id, label_id)
""",
        "label_id, release_id",
        (),
    ),
    (
        "derived_from",
        """
    release_id text NOT NULL,
    master_id  text NOT NULL,
    PRIMARY KEY (release_id, master_id)
""",
        "master_id, release_id",
        (),
    ),
    (
        "in_genre",
        """
    release_id text NOT NULL,
    genre_name text NOT NULL,
    PRIMARY KEY (release_id, genre_name)
""",
        "genre_name, release_id",
        (),
    ),
    (
        "in_style",
        """
    release_id text NOT NULL,
    style_name text NOT NULL,
    PRIMARY KEY (release_id, style_name)
""",
        "style_name, release_id",
        (),
    ),
    (
        "master_by_artist",
        """
    master_id text NOT NULL,
    artist_id text NOT NULL,
    PRIMARY KEY (master_id, artist_id)
""",
        "artist_id, master_id",
        (),
    ),
    (
        "master_in_genre",
        """
    master_id  text NOT NULL,
    genre_name text NOT NULL,
    PRIMARY KEY (master_id, genre_name)
""",
        "genre_name, master_id",
        (),
    ),
    (
        "master_in_style",
        """
    master_id  text NOT NULL,
    style_name text NOT NULL,
    PRIMARY KEY (master_id, style_name)
""",
        "style_name, master_id",
        (),
    ),
    # Read in both directions by `expand_artist_aliases` and
    # `count_artist_aliases`, which is the whole reason it cannot stay a view.
    (
        "member_of",
        """
    member_artist_id text NOT NULL,
    group_artist_id  text NOT NULL,
    PRIMARY KEY (member_artist_id, group_artist_id)
""",
        "group_artist_id, member_artist_id",
        (),
    ),
    (
        "alias_of",
        """
    alias_artist_id text NOT NULL,
    artist_id       text NOT NULL,
    PRIMARY KEY (alias_artist_id, artist_id)
""",
        "artist_id, alias_artist_id",
        (),
    ),
    # One person credited twice on a release under two roles is two edges, so
    # `role` is in the key. `role_category` is generated rather than written:
    # nine credits functions read it and a loader that forgot to set it would
    # produce a silent null rather than a failure. The expression is bound to
    # `graph.credit_role_category` at creation time, so re-rendering that
    # function from a newer runtime pin does not recompute stored rows; a
    # taxonomy move is a backfill, which is the same thing it is in Neo4j.
    (
        "credited_on",
        """
    person_name   text NOT NULL,
    release_id    text NOT NULL,
    role          text NOT NULL,
    role_category text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED
""",
        None,
        (("role_category", "role_category, release_id"),),
    ),
    (
        "same_as",
        """
    person_name text NOT NULL,
    artist_id   text NOT NULL
""",
        None,
        (),
    ),
    # Follow-up from the analytics-engine pipeline (maintainer decision 2026-09-25).
    # `graphinator` has never projected a track into Neo4j — `credited_on` and
    # `by_artist` above are release-level only — but the FastRP embedding
    # pipeline needs the credit and performer edges Discogs states per track and
    # sub-track, sized on the 2026-08 dump at ~96.5M credit edges against 51.0M
    # release-level and 24,370,971 track performer edges naming 1,271,244
    # artists beyond the release's own credit. Companion bead
    # The discogs-sql-loader writes the rows; this schema only declares the
    # two relations, their bootstrap projection, and their indexes.
    #
    # **Resolution mirrors what each source array already gives, exactly as the
    # release-level pair above does.** Track credits come from
    # `tracklist[].extraartists` (and each track's `sub_tracks[].extraartists`),
    # the same free-text credit shape `_CREDIT_SOURCE` reads at release level: a
    # name, a role, and an id that is sometimes absent or wrong. `credited_on`
    # never stores that id — `person_name` is the key that joins to `:Person`,
    # and `graph.same_as` is the one relation that resolves a person to an
    # artist id — so `track_credited_on` follows the same rule rather than
    # inventing a second resolution path: it stores `person_name` and `role`,
    # never `artist_id`. `graph.same_as` needs no DDL change to serve it: it is
    # keyed on `(person_name, artist_id)`, not on where the credit was found, so
    # a loader that also reads track-level ids into it converges on the same
    # row a release-level credit would produce. Track performers come from
    # `tracklist[].artists` (and `sub_tracks[].artists`), the same formal,
    # id-bearing shape `by_artist` reads from `releases.data->'artists'`, so
    # `track_by_artist` stores `artist_id` directly, exactly as `by_artist`
    # does, with no name-based resolution step.
    #
    # **Track identity is `(release_id, track_ordinal, sub_track_ordinal)`,
    # nothing minted here.** Neither is keyed on the dump's own `position`
    # string: a heading entry's `position` is empty and two entries can share
    # one, so a key built from it would drop the first case and collapse the
    # second. The ordinals are `WITH ORDINALITY`'s own count of what
    # `_xmltodict_array` unwraps, stable for one dump's document, which is all
    # a key needs; `track_position` is kept as a plain column rather than
    # dropped, so a consumer that wants the dump's own string for display still
    # can. `sub_track_ordinal` is `0` for a credit on the track itself and the
    # sub-track's own 1-based ordinal otherwise, rather than `NULL`, because a
    # primary key column cannot be `NULL`.
    #
    # **`tracklist` keeps the raw xmltodict wrapper `_xmltodict_array` unwraps.**
    # `discogs-ingestion`'s `normalize_release` flattens `extraartists`,
    # `artists`, and every other release-level array this schema reads, but
    # never recurses into `tracklist` — so it, `sub_tracks`, and a track's or
    # sub-track's own `extraartists`/`artists` are still `{"track": {...}}` for
    # one child or `{"track": [...]}` for several, not a plain JSON array. See
    # `_xmltodict_array`'s docstring for the exact shape and the four cases it
    # handles.
    #
    # **Indexes for the embedding pipeline's block reads.** The release-led
    # direction leads with `release_id` (then the two ordinals), because the
    # pipeline's dominant access pattern is a block read walking release by
    # release — the same "indexed in both directions" rule every edge table here
    # follows, applied to the direction this consumer actually reads; in
    # `track_credited_on` that index is the unique key `_FREE_TEXT_KEYS` declares.
    # `track_credited_on` carries the
    # same `role_category` fan-out index `credited_on` does, for the
    # categorized block reads the chw.2 spike calls for; `track_by_artist`
    # needs no equivalent, mirroring `by_artist`.
    (
        "track_credited_on",
        """
    person_name       text NOT NULL,
    release_id        text NOT NULL,
    track_ordinal     bigint NOT NULL,
    sub_track_ordinal bigint NOT NULL,
    track_position    text,
    role              text NOT NULL,
    role_category     text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED
""",
        None,
        (("role_category", "role_category, release_id, track_ordinal, sub_track_ordinal"),),
    ),
    (
        "track_by_artist",
        """
    release_id        text NOT NULL,
    track_ordinal     bigint NOT NULL,
    sub_track_ordinal bigint NOT NULL,
    track_position    text,
    artist_id         text NOT NULL,
    PRIMARY KEY (release_id, track_ordinal, sub_track_ordinal, artist_id)
""",
        None,
        (),
    ),
    # `source` stays in the key, as ADR 0011 and the phase 0 view already have
    # it, and carries its own index because each loader prunes its own rows.
    (
        "credited_to",
        """
    release_id    text NOT NULL,
    company_id    text NOT NULL,
    role          text NOT NULL,
    role_category text NOT NULL DEFAULT 'other',
    source        text NOT NULL
""",
        None,
        (("source", "source"),),
    ),
    # `:Medium` and `:MediaFamily` are shared across catalogs and each provider
    # writes its own edge to them, so `source` is part of the key rather than a
    # property — precisely so `discogs-sql-loader` writing `source='discogs'`
    # and `musicbrainz-sql-loader` writing `source='musicbrainz'` do not
    # collide, and so each one's source-scoped prune reaches only its own rows.
    # The key leads `(release_id, source)`, not `(release_id, medium_id, source)`: the per-release
    # `DELETE ... WHERE release_id = $1 AND source = $2` must be one prefix search. See
    # `_ISSUED_ON_KEY_MIGRATION`.
    (
        "issued_on",
        """
    release_id text NOT NULL,
    medium_id  text NOT NULL,
    source     text NOT NULL,
    qty        bigint NOT NULL DEFAULT 1,
    PRIMARY KEY (release_id, source, medium_id)
""",
        "medium_id, release_id",
        (("source", "source"),),
    ),
]


# `graph.issued_on` was keyed `(release_id, medium_id, source)`. `medium_id` has 38 distinct values, so
# `WHERE release_id = $1 AND source = $2` could not be a prefix lookup on that key: `source` sits behind
# `medium_id`, so the scan must skip-scan every medium (an array of 38 values per release; 74 index
# searches and 333 buffers, 13.9 ms cold on production 2026-11-09). PostgreSQL 18 costs that skip-scan on the
# primary key above the smaller `issued_on_reverse (medium_id, release_id)` skip-scan, so the planner picked
# the latter. Leading the key with both equality columns makes the same lookup one search of a few
# buffers on the key itself, and cannot be mis-costed. The set of key columns is unchanged, so every
# `ON CONFLICT (release_id, medium_id, source)` target still infers it and no loader changes.
#
# An existing table swaps its key without a table or index rebuild under lock when the new unique index
# was built first, so the operator runs, with the loaders still running:
#
#     CREATE UNIQUE INDEX CONCURRENTLY issued_on_pkey_new ON graph.issued_on (release_id, source, medium_id);
#
# then the schema initializer. The swap is one `ALTER TABLE` that drops the old constraint and adds the
# new one `USING INDEX`: a catalog change under a short ACCESS EXCLUSIVE lock. With no pre-built index
# the migration builds it itself, a plain `CREATE UNIQUE INDEX` that blocks writes for the build, so
# the loaders should be stopped then. An INVALID index left by a failed concurrent build is dropped and
# rebuilt, never swapped in. Applying it twice changes nothing; a fresh table is created with the new key.
_ISSUED_ON_KEY_MIGRATION = """DO $rekey_issued_on$
DECLARE
    primary_key name;
    key_columns text;
BEGIN
    SELECT constraint_row.conname, pg_get_indexdef(constraint_row.conindid) INTO primary_key, key_columns
    FROM pg_constraint AS constraint_row
    WHERE constraint_row.conrelid = to_regclass('graph.issued_on')
      AND constraint_row.contype = 'p';
    IF NOT FOUND OR key_columns LIKE '%(release_id, source, medium_id)' THEN
        RETURN;
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_index
        WHERE indexrelid = to_regclass('graph.issued_on_pkey_new') AND NOT (indisvalid AND indisready)
    ) THEN
        DROP INDEX graph.issued_on_pkey_new;
    END IF;
    CREATE UNIQUE INDEX IF NOT EXISTS issued_on_pkey_new ON graph.issued_on (release_id, source, medium_id);
    EXECUTE format(
        'ALTER TABLE graph.issued_on DROP CONSTRAINT %I, ADD CONSTRAINT %I PRIMARY KEY USING INDEX issued_on_pkey_new',
        primary_key, primary_key
    );
END
$rekey_issued_on$"""


def _edge_table_statements() -> list[tuple[str, str]]:
    """Return the sixteen Discogs edge tables with both directions indexed."""
    statements: list[tuple[str, str]] = []
    for relation, columns, reverse, extras in _EDGE_TABLES:
        statements.append(_table(relation, columns))
        statements.extend(_free_text_key_statements(relation))
        if relation == "issued_on":
            statements.append(("graph.issued_on key-order migration", _ISSUED_ON_KEY_MIGRATION))
        if reverse is not None:
            statements.append(_table_index(relation, "reverse", reverse))
        if relation == "track_by_artist":
            # No consumer walks it from the artist end (docs/audits/2026-11-14-unread-index-drops.md).
            statements.append(("graph.track_by_artist_reverse retirement", _drop_unread_index("graph.track_by_artist_reverse")))
        statements.extend(_table_index(relation, suffix, index_columns) for suffix, index_columns in extras)
        if relation in _RELEASE_ID_DISTINCT_FRACTIONS:
            statements.append(_release_id_distinct_statement(relation))
    return statements


# ── The cross-provenance MEMBER_OF union ─────────────────────────────────────
# `graph.artist_member_of` is the one relation here derived from two others
# rather than projected from a document, and it exists because Neo4j holds a
# Discogs band membership and a MusicBrainz "member of band" assertion in ONE
# relationship type. `shortestPath((a)-[:...|MEMBER_OF|...]-(b))` traverses
# both without knowing which is which.
#
# On the relational side they are two relations in two key spaces.
# `graph.member_of` is Discogs-only, derived from the artist documents and keyed
# on Discogs artist ids. The MusicBrainz ones live in `musicbrainz.relationships`
# keyed on MBIDs, and reach a Discogs id only through
# `musicbrainz.artists.discogs_artist_id`. The procedural pathfinder spike
# measured the split at 22,577 Discogs rows against 36,189 MusicBrainz ones, so
# **61.6% of that edge class is MusicBrainz provenance**: a traversal reading
# `graph.member_of` alone does not return the paths the Cypher it replaces
# returns. Both spikes say the same thing — the variable-length paths spike
# `augment.sql` prototyped exactly this union and gkt.1 records it as "not
# optional".
#
# The key-space crossing is therefore paid once at build time rather than per
# traversal step, which is itself the spike's recommendation. `source` is in the
# key so the same membership asserted by both providers is two rows rather than
# a collision, and so a consumer can ask what a path is evidenced by; a
# traversal that does not care simply does not read the column.
#
# This is a relation for the path functions, NOT a new label: `graph.catalog`
# goes on binding `member_of` alone, because a second artist-to-artist edge
# label overlapping it would double-count every Discogs membership in a pattern
# that matched both, and Neo4j has no relationship type this union corresponds
# to.
_DERIVED_EDGE_TABLES: list[tuple[str, str, str]] = [
    (
        "artist_member_of",
        """
    member_artist_id text NOT NULL,
    group_artist_id  text NOT NULL,
    source           text NOT NULL,
    PRIMARY KEY (member_artist_id, group_artist_id, source)
""",
        "group_artist_id, member_artist_id",
    ),
]

# How each derived relation is rebuilt, in the same form `_COUNTER_BOOTSTRAP`
# uses: one body, read by the refresh function and by `graph.bootstrap_fill()`
# alike, so the two cannot disagree about what a row means.
#
# The Discogs branch is `graph.member_of` verbatim — the relation is the
# provenance, and filtering it here would make the union disagree with the
# relation it unions. The MusicBrainz branch reads the shipped views rather
# than `musicbrainz.relationships` directly, so "artist-to-artist", "both
# endpoints are stored", and "the type the enricher would have written" stay
# stated once, in `graph.mb_rel_artist_artist`.
#
# Two filters are the crossing's own. `DISTINCT` is required because several
# MusicBrainz relationships — two membership spans of the same band, or two
# MBIDs mapped to one Discogs artist — collapse to one Discogs pair, and the
# primary key would reject the second. Self-membership is dropped for the same
# reason and only on this branch: two MBIDs resolving to one Discogs id would
# manufacture an edge from an artist to itself that nobody asserted.
_DERIVED_EDGE_BOOTSTRAP: dict[str, str] = {
    "artist_member_of": """
SELECT member_of.member_artist_id       AS member_artist_id,
       member_of.group_artist_id        AS group_artist_id,
       'discogs'::text                  AS source
FROM graph.member_of AS member_of
UNION ALL
SELECT DISTINCT
       member.discogs_artist_id::text   AS member_artist_id,
       band.discogs_artist_id::text     AS group_artist_id,
       'musicbrainz'::text              AS source
FROM graph.mb_rel_artist_artist AS relationship
JOIN graph.mb_artist AS member ON member.mbid = relationship.source_mbid
JOIN graph.mb_artist AS band ON band.mbid = relationship.target_mbid
WHERE relationship.relationship_type = 'MEMBER_OF'
  AND member.discogs_artist_id IS NOT NULL
  AND band.discogs_artist_id IS NOT NULL
  AND member.discogs_artist_id <> band.discogs_artist_id
""",
}

# The columns each derived relation is filled with, in the order its table
# declares them.
_DERIVED_EDGE_COLUMNS: dict[str, tuple[str, ...]] = {
    "artist_member_of": ("member_artist_id", "group_artist_id", "source"),
}


def _derived_edge_table_statements() -> list[tuple[str, str]]:
    """Return the derived artist-to-artist tables with both directions indexed."""
    statements: list[tuple[str, str]] = []
    for relation, columns, reverse in _DERIVED_EDGE_TABLES:
        statements.append(_table(relation, columns))
        statements.append(_table_index(relation, "reverse", reverse))
    return statements


# Table 3 of the coverage spike: the pre-computed node properties `graphinator`
# writes in a post-import pass and that eight catalog-api functions read as if
# they were free. A graph declared over views has nowhere to put them.
#
# `discogs-sql-loader` refreshes all of these on the `extraction_complete`
# message it already handles, which is the same latch `graphinator` uses to
# start its own post-import pass — so they cost no new scheduler. The degree
# relations are sums over the edge tables above and never re-read a JSONB
# document.
#
# `graph.release_degree_base` is the one relation in the whole edge model split
# across two owners. Neo4j's release degree counts COLLECTED and WANTS edges,
# which catalog-api writes and the loader never sees. The loader writes the base
# count here and `graph.release_degree` adds the live counts; see
# `_counter_views`.
def _counter_table_statements() -> list[tuple[str, str]]:
    """Return the counter, degree, and genre-aggregate relations and their indexes."""
    return [
        _table(
            "genre_stats",
            """
    name          text PRIMARY KEY,
    release_count bigint NOT NULL DEFAULT 0,
    artist_count  bigint NOT NULL DEFAULT 0,
    label_count   bigint NOT NULL DEFAULT 0,
    style_count   bigint NOT NULL DEFAULT 0,
    first_year    integer
""",
        ),
        _table_index("genre_stats", "first_year", "first_year"),
        _table(
            "style_stats",
            """
    name          text PRIMARY KEY,
    release_count bigint NOT NULL DEFAULT 0,
    artist_count  bigint NOT NULL DEFAULT 0,
    label_count   bigint NOT NULL DEFAULT 0,
    genre_count   bigint NOT NULL DEFAULT 0,
    first_year    integer
""",
        ),
        _table_index("style_stats", "first_year", "first_year"),
        _table(
            "label_stats",
            """
    label_id      text PRIMARY KEY,
    release_count bigint NOT NULL DEFAULT 0,
    artist_count  bigint NOT NULL DEFAULT 0,
    genre_count   bigint NOT NULL DEFAULT 0
""",
        ),
        _table_index("label_stats", "release_count", "release_count"),
        # `size([(a)-[]-() | 1])` and `COUNT { (a)--() }` are documented memory
        # hazards in Neo4j; an indexed counter read replaces a list-materializing
        # scan. The descending index is what the leaderboard reads order on.
        _table(
            "artist_degree",
            """
    artist_id text PRIMARY KEY,
    degree    bigint NOT NULL DEFAULT 0
""",
        ),
        _table_index("artist_degree", "degree", "degree DESC"),
        _table(
            "release_degree_base",
            """
    release_id text PRIMARY KEY,
    degree     bigint NOT NULL DEFAULT 0
""",
        ),
        # One row per vertex of the path traversal surface. `(kind, key)` is the
        # pathfinder's node identity and therefore the key; no secondary index,
        # because every read is a point lookup on that pair and the whole reason
        # this relation is affordable is that it holds nothing else.
        _table(
            "vertex_degree",
            """
    kind   "char" NOT NULL,
    key    text   NOT NULL,
    degree bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, key)
""",
        ),
        # The two aggregates that have no Neo4j counterpart at all. Both are
        # keyed on the pair and carry the reverse index, so "which genres does
        # this artist release in" and "which artists release in this genre" are
        # both index-only reads.
        _table(
            "artist_genre",
            """
    artist_id     text NOT NULL,
    genre_name    text NOT NULL,
    release_count bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (artist_id, genre_name)
""",
        ),
        _table_index("artist_genre", "reverse", "genre_name, artist_id"),
        _table(
            "label_genre",
            """
    label_id      text NOT NULL,
    genre_name    text NOT NULL,
    release_count bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (label_id, genre_name)
""",
        ),
        _table_index("label_genre", "reverse", "genre_name, label_id"),
    ]


# Every relation that stops being a view, in the order its table is created.
_MATERIALIZED_VERTICES = ("genre", "style", "person", "media_family", "medium", "company")
_MATERIALIZED_EDGES = tuple(relation for relation, _columns, _reverse, _extras in _EDGE_TABLES)
# Derived from the relations above rather than from a document, and therefore
# never a view: nothing retires to make room for one of these names.
_DERIVED_EDGES = tuple(relation for relation, _columns, _reverse in _DERIVED_EDGE_TABLES)

# The relations that stay views but republish a key column as `text`. The four
# Discogs vertices do it because a property-graph vertex key cannot be
# `character varying`; `sublabel_of` does it because a UNION takes the type of
# its first branch and that branch reads `labels.data_id`, so the column came
# out `character varying` while every other edge key in the schema is `text`;
# `collected` and `wants` do it because every Discogs graph key is text so that
# ordinary joins against `graph.release.release_id` need no cast.
_TEXT_KEY_RETYPES: tuple[tuple[str, str], ...] = (
    ("artist", "artist_id"),
    ("label", "label_id"),
    ("master", "master_id"),
    ("release", "release_id"),
    ("sublabel_of", "sublabel_id"),
    ("collected", "release_id"),
    ("wants", "release_id"),
)


def _graph_relation_statements() -> list[tuple[str, str]]:
    """Return every loader-owned table, preceded by the migrations that free its name."""
    migrations = [_view_to_table_migration(relation) for relation in (*_MATERIALIZED_VERTICES, *_MATERIALIZED_EDGES)]
    migrations.extend(_key_retype_migration(relation, column) for relation, column in _TEXT_KEY_RETYPES)
    migrations.extend(_free_text_key_migration(relation) for relation in _FREE_TEXT_KEYS)
    migrations.extend(_two_hash_key_migration(relation) for relation in _COMBINED_KEY_RELATIONS)
    return [
        *migrations,
        *_vertex_table_statements(),
        *_edge_table_statements(),
        *_derived_edge_table_statements(),
        *_counter_table_statements(),
    ]
