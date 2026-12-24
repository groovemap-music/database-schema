"""The phase 0 view bodies, the bootstrap fill, and the two refresh functions."""

from __future__ import annotations

from groovemap_schema.pg.graph_degree import _VERTEX_KINDS, _vertex_degree_body
from groovemap_schema.pg.graph_tables import (
    _DERIVED_EDGE_BOOTSTRAP,
    _DERIVED_EDGE_COLUMNS,
    _DERIVED_EDGES,
    _MATERIALIZED_EDGES,
    _MATERIALIZED_VERTICES,
)
from groovemap_schema.pg.graph_views import _TAGGED_DOCUMENTS, _jsonb_array, _non_empty, _usable_id
from groovemap_schema.pg.graph_vocabulary import _COMPANY_SOURCE, _CREDIT_SOURCE, _MEDIA_SOURCE, _TRACK_CREDIT_SOURCE, _TRACK_PERFORMER_SOURCE


def _refresh_vertex_degree_function() -> str:
    """Return `graph.refresh_vertex_degree()`, the degree relation's own rebuild.

    The third shipped function that writes a graph row, and the second with a
    named refresh owner: like the MEMBER_OF union and the counter relations it
    sums, **`discogs-sql-loader` and `musicbrainz-sql-loader` each rebuild it on
    the `extraction_complete` latch they already handle**, after `graph.refresh_artist_member_of()` and with the
    rest of the post-import pass. It is a sum over relations a loader writes a
    row at a time, so no loader can maintain it incrementally, and it costs no
    new scheduler. The contract records that owner under
    `graph_schema.vertex_degree`; nothing in this repository calls it.

    `TRUNCATE` then `INSERT`, for the reason `graph.bootstrap_fill()` has it: a
    vertex whose last edge was removed has to lose its row, and an upsert
    converges upward only — it would leave that vertex looking like a hub
    forever and the search would keep expanding the wrong frontier. The whole
    body is one statement's worth of work in one transaction, so a failure
    leaves the previous contents rather than an emptied relation.

    It reports a row per vertex kind rather than one row for the relation,
    always every kind, so a rebuild that finds no masters — an environment where
    the masters dump has not been ingested — says so with a zero instead of
    looking like a relation that is simply smaller than expected.

    The body is `_COUNTER_BOOTSTRAP`'s, the same text `graph.bootstrap_fill()`
    inlines, so the one-off fill and the refresh cannot disagree about what a
    degree counts.
    """
    body = _COUNTER_BOOTSTRAP["vertex_degree"]
    indented = "\n".join(f"        {line}" if line.strip() else "" for line in body.strip().splitlines())
    kinds = ", ".join(f"""('{kind}'::"char")""" for kind in _VERTEX_KINDS)
    return f"""CREATE OR REPLACE FUNCTION graph.refresh_vertex_degree()
RETURNS TABLE (kind "char", row_count bigint)
LANGUAGE plpgsql
AS $refresh_vertex_degree$
#variable_conflict use_column
-- `kind` is both an output column and a column of the relation being built, so
-- the body resolves it to the column rather than failing on the ambiguity.
BEGIN
    -- Two loaders own this refresh, so concurrent calls queue here and each one
    -- rebuilds from the sources as the other left them. Transaction-scoped: the
    -- lock is held to the caller's commit, so a refresh pair run in one
    -- transaction cannot be interleaved by the other loader's.
    PERFORM pg_advisory_xact_lock(hashtextextended('graph.refresh_vertex_degree', 0));
    TRUNCATE graph.vertex_degree;
    INSERT INTO graph.vertex_degree (kind, key, degree)
    SELECT kind, key, degree
    FROM (
{indented}
    ) AS refresh;

    -- Counted back off the relation rather than off the insert, so a kind that
    -- contributed nothing still reports, as a zero.
    FOR kind, row_count IN
        SELECT vertex.kind,
               (SELECT count(*) FROM graph.vertex_degree AS degree WHERE degree.kind = vertex.kind)
        FROM (VALUES {kinds}) AS vertex(kind)
        ORDER BY vertex.kind
    LOOP
        RAISE NOTICE 'refresh_vertex_degree: % <- % row(s)', kind, row_count;
        RETURN NEXT;
    END LOOP;
END
$refresh_vertex_degree$"""  # noqa: S608 -- composed of module constants only


# ── Phase 0 definitions, retained for the table-versus-view comparison ───────
# Everything below builds the view bodies the twenty materialized relations had
# before they became tables. NOTHING HERE IS SHIPPED AS A RELATION: none of it
# is reachable from `_schema_statements()`, the initializer never creates it,
# and `graph` never holds one of these views again after the view-to-table
# migration in `graph_tables` retires it. `tests/test_graph_schema.py` pins that.
#
# It is kept, rather than copied into the test tree, because two things read it
# and neither is worth having if the two sides can drift. The parity harness
# creates these definitions in a throwaway schema and compares them with the
# table-backed projections. And `graph.bootstrap_fill()` below — a shipped
# function that writes graph rows — inlines the same bodies
# to populate an environment once, so the fill is the phase 0 projection by
# construction rather than by inspection. A hand-copied body would turn a real
# disagreement into a stale-copy artifact the first time a projection rule moved.


def _phase0_relation_bodies() -> dict[str, str]:
    """Return the phase 0 view body of every relation that is now a table."""
    genres = "source.document -> 'genres'"
    styles = "source.document -> 'styles'"
    bodies = {
        "genre": f"""
SELECT DISTINCT genre.value AS name
FROM ({_TAGGED_DOCUMENTS.strip()}) AS source
CROSS JOIN LATERAL jsonb_array_elements_text({_jsonb_array(genres)}) AS genre(value)
WHERE {_non_empty("genre.value")}
""",  # noqa: S608 -- composed of module constants only
        "style": f"""
SELECT DISTINCT style.value AS name
FROM ({_TAGGED_DOCUMENTS.strip()}) AS source
CROSS JOIN LATERAL jsonb_array_elements_text({_jsonb_array(styles)}) AS style(value)
WHERE {_non_empty("style.value")}
""",  # noqa: S608 -- composed of module constants only
        # Union with the track-level source (gm-database-schema-ug3v): a person
        # credited only on a track, never on the release itself, still has to be
        # a `:Person` row, or `graph.track_credited_on` would reference a vertex
        # this table never publishes.
        "person": f"""
SELECT DISTINCT credit.person_name AS name
FROM ({_CREDIT_SOURCE.strip()}) AS credit
UNION
SELECT DISTINCT credit.person_name AS name
FROM ({_TRACK_CREDIT_SOURCE.strip()}) AS credit
""",  # noqa: S608 -- composed of module constants only
        "company": f"""
SELECT DISTINCT ON (credit.company_id)
       credit.company_id                                      AS company_id,
       COALESCE(credit.company_name, credit.company_id)       AS name,
       CASE WHEN credit.company_id ~ '^[0-9]+$' THEN credit.company_id END AS discogs_label_id
FROM ({_COMPANY_SOURCE.strip()}) AS credit
WHERE credit.company_id IS NOT NULL
  AND credit.role IS NOT NULL
ORDER BY credit.company_id, COALESCE(credit.company_name, credit.company_id)
""",  # noqa: S608 -- composed of module constants only
        "medium": f"""
SELECT DISTINCT ON (media.medium_id)
       media.medium_id                       AS medium_id,
       media.family_name                     AS family,
       graph.medium_label(media.medium_id)   AS label
FROM ({_MEDIA_SOURCE.strip()}) AS media
ORDER BY media.medium_id, media.family_name
""",  # noqa: S608 -- composed of module constants only
        "media_family": f"""
SELECT DISTINCT media.family_name AS name
FROM ({_MEDIA_SOURCE.strip()}) AS media
""",  # noqa: S608 -- composed of module constants only
        "derived_from": f"""
SELECT releases.data_id::text                 AS release_id,
       btrim(releases.data ->> 'master_id')   AS master_id
FROM public.releases AS releases
WHERE {_usable_id("releases.data ->> 'master_id'")}
""",  # noqa: S608 -- composed of module constants only
        # Discogs states band membership from both ends — the band lists
        # `members`, the member lists `groups` — so the two unnests become one
        # directed edge and UNION collapses the duplicate a reciprocal pair makes.
        "member_of": f"""
SELECT btrim(element.value ->> 'id') AS member_artist_id,
       artists.data_id::text         AS group_artist_id
FROM public.artists AS artists
CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("artists.data -> 'members'")}) AS element(value)
WHERE {_usable_id("element.value ->> 'id'")}
UNION
SELECT artists.data_id::text         AS member_artist_id,
       btrim(element.value ->> 'id') AS group_artist_id
FROM public.artists AS artists
CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("artists.data -> 'groups'")}) AS element(value)
WHERE {_usable_id("element.value ->> 'id'")}
""",  # noqa: S608 -- composed of module constants only
        "alias_of": f"""
SELECT DISTINCT btrim(element.value ->> 'id') AS alias_artist_id,
       artists.data_id::text                  AS artist_id
FROM public.artists AS artists
CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("artists.data -> 'aliases'")}) AS element(value)
WHERE {_usable_id("element.value ->> 'id'")}
""",  # noqa: S608 -- composed of module constants only
        # CREDITED_ON is keyed on (person, release, role): one person credited
        # twice on a release under two roles is two edges.
        "credited_on": f"""
SELECT DISTINCT credit.person_name                          AS person_name,
       credit.release_id                                    AS release_id,
       credit.role                                          AS role,
       graph.credit_role_category(credit.role)              AS role_category
FROM ({_CREDIT_SOURCE.strip()}) AS credit
""",  # noqa: S608 -- composed of module constants only
        # A person resolves to an artist id the same way whether the credit that
        # names both was found on the release or on one of its tracks — `graph.
        # same_as` has one key, `(person_name, artist_id)`, with no release_id or
        # track_position in it, so the two sources converge on the same row
        # rather than needing two relations.
        "same_as": f"""
SELECT DISTINCT credit.person_name AS person_name,
       credit.artist_id            AS artist_id
FROM ({_CREDIT_SOURCE.strip()}) AS credit
WHERE {_usable_id("credit.artist_id")}
UNION
SELECT DISTINCT credit.person_name AS person_name,
       credit.artist_id            AS artist_id
FROM ({_TRACK_CREDIT_SOURCE.strip()}) AS credit
WHERE {_usable_id("credit.artist_id")}
""",  # noqa: S608 -- composed of module constants only
        # TRACK_CREDITED_ON is keyed on (person, release, track_ordinal,
        # sub_track_ordinal, role): the track-level counterpart of
        # CREDITED_ON, one row per credit named on a track or a sub-track of
        # it, identified by ordinal position rather than the dump's own
        # (sometimes empty, sometimes repeated) `position` string.
        "track_credited_on": f"""
SELECT DISTINCT credit.person_name         AS person_name,
       credit.release_id                   AS release_id,
       credit.track_ordinal                AS track_ordinal,
       credit.sub_track_ordinal            AS sub_track_ordinal,
       credit.track_position               AS track_position,
       credit.role                         AS role,
       graph.credit_role_category(credit.role) AS role_category
FROM ({_TRACK_CREDIT_SOURCE.strip()}) AS credit
""",  # noqa: S608 -- composed of module constants only
        # TRACK_BY_ARTIST is keyed on (release, track_ordinal,
        # sub_track_ordinal, artist): the track-level counterpart of
        # BY_ARTIST, one row per formal performer named on a track or a
        # sub-track of it.
        "track_by_artist": f"""
SELECT DISTINCT performer.release_id     AS release_id,
       performer.track_ordinal          AS track_ordinal,
       performer.sub_track_ordinal      AS sub_track_ordinal,
       performer.track_position         AS track_position,
       performer.artist_id              AS artist_id
FROM ({_TRACK_PERFORMER_SOURCE.strip()}) AS performer
""",  # noqa: S608 -- composed of module constants only
        # CREDITED_TO is keyed on (release, company, role, source); the same entry
        # repeated in the document is one edge, and the first occurrence wins so
        # the row reads the way the release does.
        "credited_to": f"""
SELECT DISTINCT ON (credit.release_id, credit.company_id, credit.role)
       credit.release_id    AS release_id,
       credit.company_id    AS company_id,
       credit.role          AS role,
       credit.role_category AS role_category,
       'discogs'::text      AS source
FROM ({_COMPANY_SOURCE.strip()}) AS credit
WHERE credit.company_id IS NOT NULL
  AND credit.role IS NOT NULL
ORDER BY credit.release_id, credit.company_id, credit.role, credit.entry_position
""",  # noqa: S608 -- composed of module constants only
        # Two format entries resolving to the same canonical medium — a 2xLP split
        # across two Discogs entries — are one edge whose qty is their sum.
        "issued_on": f"""
SELECT media.release_id       AS release_id,
       media.medium_id        AS medium_id,
       media.provider         AS source,
       SUM(media.qty)::bigint AS qty
FROM ({_MEDIA_SOURCE.strip()}) AS media
GROUP BY media.release_id, media.medium_id, media.provider
""",  # noqa: S608 -- composed of module constants only
    }
    for relation, table, source_column, json_key, target_column in (
        ("by_artist", "releases", "release_id", "artists", "artist_id"),
        ("on_label", "releases", "release_id", "labels", "label_id"),
        ("master_by_artist", "masters", "master_id", "artists", "artist_id"),
    ):
        bodies[relation] = f"""
SELECT DISTINCT entity.data_id::text          AS {source_column},
       btrim(element.value ->> 'id')          AS {target_column}
FROM public.{table} AS entity
CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array(f"entity.data -> '{json_key}'")}) AS element(value)
WHERE {_usable_id("element.value ->> 'id'")}
"""  # noqa: S608 -- composed of module constants only
    for relation, table, source_column, json_key, target_column in (
        ("in_genre", "releases", "release_id", "genres", "genre_name"),
        ("in_style", "releases", "release_id", "styles", "style_name"),
        ("master_in_genre", "masters", "master_id", "genres", "genre_name"),
        ("master_in_style", "masters", "master_id", "styles", "style_name"),
    ):
        bodies[relation] = f"""
SELECT DISTINCT entity.data_id::text AS {source_column},
       tag.value                     AS {target_column}
FROM public.{table} AS entity
CROSS JOIN LATERAL jsonb_array_elements_text({_jsonb_array(f"entity.data -> '{json_key}'")}) AS tag(value)
WHERE {_non_empty("tag.value")}
"""  # noqa: S608 -- composed of module constants only
    return bodies


# The columns the bootstrap copies into each table. `credited_on.role_category`
# is absent on purpose: it is a generated column, and naming it in an INSERT is
# an error rather than an overwrite.
_BOOTSTRAP_COLUMNS: dict[str, tuple[str, ...]] = {
    "genre": ("name",),
    "style": ("name",),
    "person": ("name",),
    "media_family": ("name",),
    "medium": ("medium_id", "family", "label"),
    "company": ("company_id", "name", "discogs_label_id"),
    "by_artist": ("release_id", "artist_id"),
    "on_label": ("release_id", "label_id"),
    "derived_from": ("release_id", "master_id"),
    "in_genre": ("release_id", "genre_name"),
    "in_style": ("release_id", "style_name"),
    "master_by_artist": ("master_id", "artist_id"),
    "master_in_genre": ("master_id", "genre_name"),
    "master_in_style": ("master_id", "style_name"),
    "member_of": ("member_artist_id", "group_artist_id"),
    "alias_of": ("alias_artist_id", "artist_id"),
    "credited_on": ("person_name", "release_id", "role"),
    "same_as": ("person_name", "artist_id"),
    "track_credited_on": ("person_name", "release_id", "track_ordinal", "sub_track_ordinal", "track_position", "role"),
    "track_by_artist": ("release_id", "track_ordinal", "sub_track_ordinal", "track_position", "artist_id"),
    "credited_to": ("release_id", "company_id", "role", "role_category", "source"),
    "issued_on": ("release_id", "medium_id", "source", "qty"),
}


# The earliest positive year of any release carrying a tag, for every tag in one
# pass. `genre_stats` and `style_stats` used to find it with a correlated
# subquery per tag, which read each release's document once for every tag it
# carries (the `graph.release` view also probes `provider_aliases` for a `gm_id`
# nothing here reads). This reads each release document once, keeps the rows
# whose year counts, and joins them to the tag edges. The year test is the one
# the correlated form used: any positive decimal, because importer normalization
# owns plausibility bounds. A tag with no dated release has no row here, so the
# LEFT JOIN yields NULL, as the correlated form's empty `min()` did.
def _first_year_by_tag(edge: str, tag_column: str) -> str:
    return f"""    SELECT edge.{tag_column} AS name, min(btrim(release.year)::integer) AS first_year
      FROM graph.{edge} AS edge
      JOIN (SELECT releases.data_id::text AS release_id, releases.data ->> 'year' AS year
              FROM public.releases AS releases) AS release ON release.release_id = edge.release_id
     WHERE btrim(release.year) ~ '^[0-9]+$'
       AND btrim(release.year)::numeric > 0
     GROUP BY edge.{tag_column}"""  # noqa: S608


# How `discogs-sql-loader` computes each counter relation on the
# `extraction_complete` latch. These are sums over the edge tables and never
# re-read a JSONB document, which is the property that makes the post-import
# pass affordable. They are written here because the loader needs one definition
# to implement rather than five readings of a prose table, and because the
# parity harness fills the relations with them.
_COUNTER_BOOTSTRAP: dict[str, str] = {
    "genre_stats": f"""
SELECT genre.name AS name,
       (SELECT count(*) FROM graph.in_genre AS edge WHERE edge.genre_name = genre.name) AS release_count,
       (SELECT count(DISTINCT by_artist.artist_id)
          FROM graph.in_genre AS edge
          JOIN graph.by_artist AS by_artist ON by_artist.release_id = edge.release_id
         WHERE edge.genre_name = genre.name) AS artist_count,
       (SELECT count(DISTINCT on_label.label_id)
          FROM graph.in_genre AS edge
          JOIN graph.on_label AS on_label ON on_label.release_id = edge.release_id
         WHERE edge.genre_name = genre.name) AS label_count,
       (SELECT count(DISTINCT in_style.style_name)
          FROM graph.in_genre AS in_genre
          JOIN graph.in_style AS in_style ON in_style.release_id = in_genre.release_id
         WHERE in_genre.genre_name = genre.name) AS style_count,
       first_year.first_year AS first_year
FROM graph.genre AS genre
LEFT JOIN (
{_first_year_by_tag("in_genre", "genre_name")}
) AS first_year ON first_year.name = genre.name
""",  # noqa: S608
    "style_stats": f"""
SELECT style.name AS name,
       (SELECT count(*) FROM graph.in_style AS edge WHERE edge.style_name = style.name) AS release_count,
       (SELECT count(DISTINCT by_artist.artist_id)
          FROM graph.in_style AS edge
          JOIN graph.by_artist AS by_artist ON by_artist.release_id = edge.release_id
         WHERE edge.style_name = style.name) AS artist_count,
       (SELECT count(DISTINCT on_label.label_id)
          FROM graph.in_style AS edge
          JOIN graph.on_label AS on_label ON on_label.release_id = edge.release_id
         WHERE edge.style_name = style.name) AS label_count,
       (SELECT count(DISTINCT in_genre.genre_name)
          FROM graph.in_style AS in_style
          JOIN graph.in_genre AS in_genre ON in_genre.release_id = in_style.release_id
         WHERE in_style.style_name = style.name) AS genre_count,
       first_year.first_year AS first_year
FROM graph.style AS style
LEFT JOIN (
{_first_year_by_tag("in_style", "style_name")}
) AS first_year ON first_year.name = style.name
""",  # noqa: S608
    "label_stats": """
SELECT label.label_id AS label_id,
       (SELECT count(DISTINCT on_label.release_id)
          FROM graph.on_label AS on_label
         WHERE on_label.label_id = label.label_id) AS release_count,
       (SELECT count(DISTINCT by_artist.artist_id)
          FROM graph.on_label AS on_label
          JOIN graph.by_artist AS by_artist ON by_artist.release_id = on_label.release_id
         WHERE on_label.label_id = label.label_id) AS artist_count,
       (SELECT count(DISTINCT in_genre.genre_name)
          FROM graph.on_label AS on_label
          JOIN graph.in_genre AS in_genre ON in_genre.release_id = on_label.release_id
         WHERE on_label.label_id = label.label_id) AS genre_count
FROM graph.label AS label
""",
    # Every edge a Neo4j `:Artist` node carries, counted undirected exactly as
    # `COUNT { (a)--() }` does.
    "artist_degree": """
SELECT endpoint.artist_id AS artist_id, count(*) AS degree
FROM (
    SELECT artist_id FROM graph.by_artist
    UNION ALL SELECT artist_id FROM graph.master_by_artist
    UNION ALL SELECT artist_id FROM graph.same_as
    UNION ALL SELECT member_artist_id AS artist_id FROM graph.member_of
    UNION ALL SELECT group_artist_id AS artist_id FROM graph.member_of
    UNION ALL SELECT alias_artist_id AS artist_id FROM graph.alias_of
    UNION ALL SELECT artist_id FROM graph.alias_of
) AS endpoint
GROUP BY endpoint.artist_id
""",
    # The catalog half of release degree. The personal half is counted live by
    # `graph.release_degree`, which is the one relation split across two owners.
    "release_degree_base": """
SELECT endpoint.release_id AS release_id, count(*) AS degree
FROM (
    SELECT release_id FROM graph.by_artist
    UNION ALL SELECT release_id FROM graph.on_label
    UNION ALL SELECT release_id FROM graph.in_genre
    UNION ALL SELECT release_id FROM graph.in_style
    UNION ALL SELECT release_id FROM graph.derived_from
    UNION ALL SELECT release_id FROM graph.credited_on
    UNION ALL SELECT release_id FROM graph.credited_to
    UNION ALL SELECT release_id FROM graph.issued_on
) AS endpoint
GROUP BY endpoint.release_id
""",
    # Not a Neo4j node property at all, and the only entry here that is an
    # ordering heuristic rather than a counter a query reads. It is refreshed
    # with the counters because it is the same kind of thing operationally — a
    # sum over the edge tables, on the same latch — and the body is rendered
    # rather than written out so the twenty branches cannot drift from the ten
    # relations they are supposed to cover.
    "vertex_degree": _vertex_degree_body(),
    "artist_genre": """
SELECT by_artist.artist_id AS artist_id,
       in_genre.genre_name AS genre_name,
       count(DISTINCT by_artist.release_id) AS release_count
FROM graph.by_artist AS by_artist
JOIN graph.in_genre AS in_genre ON in_genre.release_id = by_artist.release_id
GROUP BY by_artist.artist_id, in_genre.genre_name
""",
    "label_genre": """
SELECT on_label.label_id AS label_id,
       in_genre.genre_name AS genre_name,
       count(DISTINCT on_label.release_id) AS release_count
FROM graph.on_label AS on_label
JOIN graph.in_genre AS in_genre ON in_genre.release_id = on_label.release_id
GROUP BY on_label.label_id, in_genre.genre_name
""",
}


def phase0_comparison_statements(schema: str) -> list[tuple[str, str]]:
    """Return the statements creating the retained phase 0 views in SCHEMA.

    Test-only. `_schema_statements()` never yields any of this and the shipped
    `graph` schema never holds one of these views once the view-to-table migration
    in `graph_tables` has run. SCHEMA is a caller-chosen identifier, not input from a row or a request.
    """
    statements = [(f"{schema} schema", f"CREATE SCHEMA IF NOT EXISTS {schema}")]
    statements.extend(
        (f"{schema}.{relation} view", f"CREATE OR REPLACE VIEW {schema}.{relation} AS\n{body.strip()}")
        for relation, body in sorted(_phase0_relation_bodies().items())
    )
    return statements


def graph_bootstrap_statements(schema: str) -> list[tuple[str, str]]:
    """Return the statements filling every loader-owned table once, from SCHEMA.

    Test-only, and the reference the loaders implement rather than a shipped
    refresh: `discogs-sql-loader` writes these rows incrementally, in the same
    transaction as the document they came from, and recomputes the counter
    relations on the `extraction_complete` message it already handles.
    """
    statements = [
        (
            f"graph.{relation} bootstrap",
            f"INSERT INTO graph.{relation} ({', '.join(columns)}) "  # noqa: S608 -- composed of module constants only
            f"SELECT {', '.join(columns)} FROM {schema}.{relation} ON CONFLICT DO NOTHING",
        )
        for relation, columns in _BOOTSTRAP_COLUMNS.items()
    ]
    # The derived relations read the tables filled above rather than SCHEMA, so
    # they come after them and before the counters, which read neither.
    statements.extend(
        (f"graph.{relation} bootstrap", f"INSERT INTO graph.{relation}\n{body.strip()}\nON CONFLICT DO NOTHING")
        for relation, body in _DERIVED_EDGE_BOOTSTRAP.items()
    )
    statements.extend(
        (f"graph.{relation} bootstrap", f"INSERT INTO graph.{relation}\n{body.strip()}\nON CONFLICT DO NOTHING")
        for relation, body in _COUNTER_BOOTSTRAP.items()
    )
    return statements


# ── The bootstrap fill (shipped) ─────────────────────────────────────────────
# Everything above this line, but `graph.refresh_vertex_degree()` at the top of this
# module, is a definition. `graph.bootstrap_fill()` is one of the three things in the
# schema that write a graph row — the others are `graph.refresh_artist_member_of()`
# below it and `graph.refresh_vertex_degree()` — and all three are deliberately functions nobody calls rather than
# statements the initializer runs: applying the schema must stay a declaration,
# and an environment that wants rows asks for them.
#
# **It is not authoritative.** The SQL loaders own every relation it touches —
# `discogs-sql-loader` writes an edge in the same transaction as the document it
# came from and recomputes the counters on the `extraction_complete` latch, and
# `musicbrainz-sql-loader` upserts its half of the shared medium vocabulary.
# This fill exists so an environment can be populated once, before a loader has
# run, so a read rewrite in `catalog-api` is not blocked on the dual-write. The
# first loader pass supersedes it.
#
# The two refresh functions are the exception to "nobody calls it", and only in
# the sense that they have a named owner: both are derived rather than loaded,
# so no loader can write either a row at a time, and `discogs-sql-loader`
# rebuilds both on the `extraction_complete` latch it already handles.

# The counter relations' column lists, in the order each table declares them.
# The vertex and edge lists are `_BOOTSTRAP_COLUMNS` above; these are separate
# because the counter bodies are computed from the edge tables rather than
# projected from a retained view, and only the fill needs them named.
_COUNTER_COLUMNS: dict[str, tuple[str, ...]] = {
    "genre_stats": ("name", "release_count", "artist_count", "label_count", "style_count", "first_year"),
    "style_stats": ("name", "release_count", "artist_count", "label_count", "genre_count", "first_year"),
    "label_stats": ("label_id", "release_count", "artist_count", "genre_count"),
    "artist_degree": ("artist_id", "degree"),
    "release_degree_base": ("release_id", "degree"),
    "vertex_degree": ("kind", "key", "degree"),
    "artist_genre": ("artist_id", "genre_name", "release_count"),
    "label_genre": ("label_id", "genre_name", "release_count"),
}

# The order the fill runs in, and every group boundary in it is load-bearing.
#
# - **Vertices before edges.** `part_of` and `in_family` inner-join the vertex
#   tables, so an edge written before its endpoints exist is silently absent
#   rather than wrong; `label_stats` also drives from the complete label vertex.
# - **Edges before counters.** Every counter's count is a sum over the edge
#   tables — genre_stats and style_stats also join graph.release for
#   first_year, a document-backed view, but the counts themselves read no
#   document; filled first they would sum an empty relation and report a
#   converged zero.
# - **`artist_genre` and `label_genre` last**, with the other counters, because
#   both join `by_artist`/`on_label` to `in_genre`.
# - **`artist_member_of` between the two**, because its Discogs half reads
#   `graph.member_of` — filled before it as an edge table — and its MusicBrainz
#   half reads the `musicbrainz` tables directly, which no step here writes.
#   Filled with the edges it would union an empty relation and converge on the
#   MusicBrainz half alone.
# - **`vertex_degree` after `artist_member_of`**, which the group above already
#   gives it: the union is one of the ten relations it sums, so filled with the
#   counters it is filled after the union in any case, and filled earlier it
#   would count a MEMBER_OF class that was still empty.
_BOOTSTRAP_FILL_ORDER: tuple[str, ...] = (
    *_MATERIALIZED_VERTICES,
    *_MATERIALIZED_EDGES,
    *_DERIVED_EDGES,
    *tuple(_COUNTER_BOOTSTRAP),
)


def _bootstrap_fill_source(relation: str) -> tuple[tuple[str, ...], str]:
    """Return the columns one relation is filled with, and the body they come from.

    The body is the phase 0 view's own, read out of `_phase0_relation_bodies()`
    rather than copied, which is the whole reason those definitions are retained
    in this module instead of in the test tree: the fill and the parity
    comparison cannot disagree about what a relation projects, because there is
    one text and both read it. The counters and the derived relations never had
    a view; their bodies are the definitions the loaders implement, shared with
    `graph.refresh_artist_member_of()` the same way and for the same reason.
    """
    if relation in _COUNTER_BOOTSTRAP:
        return _COUNTER_COLUMNS[relation], _COUNTER_BOOTSTRAP[relation]
    if relation in _DERIVED_EDGE_BOOTSTRAP:
        return _DERIVED_EDGE_COLUMNS[relation], _DERIVED_EDGE_BOOTSTRAP[relation]
    return _BOOTSTRAP_COLUMNS[relation], _phase0_relation_bodies()[relation]


def _bootstrap_fill_step(relation: str) -> str:
    """Return the plpgsql that empties one relation, refills it, and reports the count.

    `TRUNCATE` then `INSERT`, rather than an upsert: `ON CONFLICT DO NOTHING`
    converges upward only. A row the documents no longer justify — a release
    whose genre was corrected, a credit that was removed — would survive every
    re-run, so the relation would drift away from its own definition instead of
    toward it. Emptying it first makes the relation exactly the projection of
    the documents present, which is what "idempotent" has to mean here.

    Nothing names a conflict target because nothing can conflict: every body is
    unique on its table's key, by a `DISTINCT`, a `DISTINCT ON`, a `GROUP BY`, or
    a `UNION` over exactly those columns. `artist_member_of` is unique the same
    way one branch at a time — the Discogs branch reads a relation already keyed
    on the pair, the MusicBrainz branch deduplicates the crossing with
    `DISTINCT` — and the two branches cannot meet, because `source` is in the key
    and each branch writes its own literal into it. A duplicate would raise
    rather than be dropped in silence, which is the right failure for a
    projection that claims to be the key.
    """
    columns, body = _bootstrap_fill_source(relation)
    indented = "\n".join(f"        {line}" if line.strip() else "" for line in body.strip().splitlines())
    projection = ", ".join(columns)
    return f"""    TRUNCATE graph.{relation};
    INSERT INTO graph.{relation} ({projection})
    SELECT {projection}
    FROM (
{indented}
    ) AS bootstrap;
    GET DIAGNOSTICS row_count = ROW_COUNT;
    relation := 'graph.{relation}';
    RAISE NOTICE 'bootstrap_fill: % <- % row(s)', relation, row_count;
    RETURN NEXT;
"""  # noqa: S608 -- composed of module constants only


def _bootstrap_fill_function() -> str:
    """Return `graph.bootstrap_fill()`, the one-off fill of every loader-owned table.

    One transaction, because the caller's statement is one: `SELECT * FROM
    graph.bootstrap_fill()` either replaces all thirty-one relations or
    replaces none, so a failure half way through cannot leave edges pointing at
    vertices that were truncated and never refilled.

    It reports a row per relation, in fill order, and raises the same line as a
    `NOTICE` so a psql session watching a long fill sees progress rather than
    silence until the end.

    `credited_on.role_category` is projected away rather than written: it is a
    generated column, and naming it in an `INSERT` is an error rather than an
    overwrite. Dropping it from the outer list costs nothing — it is a function
    of `role`, which is in the key, so the `DISTINCT` inside the body yields the
    same rows with or without it.

    One known difference from what the loaders write. `graph.company` keys a
    company with no Discogs id on `name:` followed by the name case-folded, and
    this fill folds it with SQL `lower`, which is only an approximation of
    Python's `str.casefold` — they disagree on the German eszett and a handful
    of other characters. `discogs-sql-loader` applies the rule itself, so for
    those few names the loader's id is the right one and this fill's is not.
    The loader's row wins, as it does for every relation here.
    """
    steps = "\n".join(_bootstrap_fill_step(relation) for relation in _BOOTSTRAP_FILL_ORDER)
    return f"""CREATE OR REPLACE FUNCTION graph.bootstrap_fill()
RETURNS TABLE (relation text, row_count bigint)
LANGUAGE plpgsql
AS $bootstrap_fill$
#variable_conflict use_column
-- The two output columns are in scope for every statement below, so a body
-- free to publish either name resolves to its own column rather than failing.
BEGIN
{steps}END
$bootstrap_fill$"""


def _refresh_artist_member_of_function() -> str:
    """Return `graph.refresh_artist_member_of()`, the union's own rebuild.

    The second shipped function that writes a graph row, and one of the two with
    a named refresh owner: **`discogs-sql-loader` and `musicbrainz-sql-loader`
    call it on the `extraction_complete` latch each already handles**, which is the same latch
    the counter relations are recomputed on and the same one `graphinator` uses
    to start its post-import pass. So the union costs no new scheduler, and it is
    rebuilt on the pass that has just finished moving the rows it reads. The
    contract records that owner under `graph_schema.member_of_union`; nothing in
    this repository calls it either.

    `TRUNCATE` then `INSERT`, for the reason `graph.bootstrap_fill()` has it:
    the union is a derivation, so a membership the sources no longer state has
    to leave, and an upsert converges upward only. The whole body is one
    statement's worth of work in one transaction, so a failure leaves the
    previous contents rather than an emptied relation.

    It reports one row per provenance rather than one row for the relation,
    always both, so a rebuild that finds no MusicBrainz half — an environment
    where `musicbrainz-sql-loader` has not run, or one whose artists carry no
    `discogs_artist_id` — says so with a zero instead of looking like a relation
    that is simply smaller than expected.

    The body is `_DERIVED_EDGE_BOOTSTRAP`'s, the same text `graph.bootstrap_fill`
    inlines, so the one-off fill and the refresh cannot disagree about what a
    membership is.
    """
    body = _DERIVED_EDGE_BOOTSTRAP["artist_member_of"]
    indented = "\n".join(f"        {line}" if line.strip() else "" for line in body.strip().splitlines())
    return f"""CREATE OR REPLACE FUNCTION graph.refresh_artist_member_of()
RETURNS TABLE (source text, row_count bigint)
LANGUAGE plpgsql
AS $refresh_artist_member_of$
#variable_conflict use_column
-- `source` is both an output column and a column of the relation being built,
-- so the body resolves it to the column rather than failing on the ambiguity.
BEGIN
    -- Two loaders own this refresh, so concurrent calls queue here and each one
    -- rebuilds from the sources as the other left them. Transaction-scoped: the
    -- lock is held to the caller's commit, so a refresh pair run in one
    -- transaction cannot be interleaved by the other loader's.
    PERFORM pg_advisory_xact_lock(hashtextextended('graph.refresh_artist_member_of', 0));
    TRUNCATE graph.artist_member_of;
    INSERT INTO graph.artist_member_of (member_artist_id, group_artist_id, source)
    SELECT member_artist_id, group_artist_id, source
    FROM (
{indented}
    ) AS refresh;

    -- Counted back off the relation rather than off the insert, so a provenance
    -- that contributed nothing still reports, as a zero.
    FOR source, row_count IN
        SELECT provenance.name,
               (SELECT count(*) FROM graph.artist_member_of AS edge WHERE edge.source = provenance.name)
        FROM (VALUES ('discogs'), ('musicbrainz')) AS provenance(name)
        ORDER BY provenance.name
    LOOP
        RAISE NOTICE 'refresh_artist_member_of: % <- % row(s)', source, row_count;
        RETURN NEXT;
    END LOOP;
END
$refresh_artist_member_of$"""  # noqa: S608 -- composed of module constants only
