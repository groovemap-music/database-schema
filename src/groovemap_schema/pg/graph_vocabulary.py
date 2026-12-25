"""The rendered vocabulary functions and the credit, company, media and counter views."""

from __future__ import annotations

from common.credit_roles import ROLE_CATEGORIES
from common.media import medium_ids, medium_label

from groovemap_schema.pg._sql import _sql_literal
from groovemap_schema.pg.graph_views import _jsonb_array, _non_empty, _usable_id, _view, _xmltodict_array


# ── Credit, company, and media graph relations (ADR 0007, ADR 0011) ───────────
# The remaining Neo4j projections read structure the catalog stores but the
# entity tables do not key on: the person credits in `releases.data->'extraartists'`,
# the manufacturing credits in the canonical `companies` block, and the canonical
# `media` block on both providers' release tables.
#
# Two vocabularies live in `groovemap-runtime` and are owned there: the credit-role
# taxonomy behind `common.credit_roles.categorize_role`, and the media taxonomy
# behind `common.media.medium_label`. A view cannot call Python, so each is
# rendered into an IMMUTABLE SQL function at statement-build time, from the
# runtime's own data rather than a second copy of it. When the runtime pin moves,
# the rendered CASE moves with it; nothing here restates a role or a label.


def _role_category_branches() -> list[tuple[str, str]]:
    """Return every (role fragment, category) in the order `categorize_role` scans.

    `categorize_role` tries an exact match on the lowered, stripped role and then
    scans fragments longest-first — globally, across categories, so a generic
    fragment declared in an earlier category cannot pre-empt a longer, more
    specific one declared later. The same ordering is reproduced here so the
    rendered CASE resolves a compound credit ("Recorded By, Mastered By") the way
    the Python does.
    """
    fragments = {role: category for category, roles in ROLE_CATEGORIES.items() for role in roles}
    return sorted(fragments.items(), key=lambda pair: (-len(pair[0]), pair[0]))


# PL/pgSQL rather than SQL, because this function backs a STORED generated column
# and so runs once per credit row on every insert. A LANGUAGE sql function with a
# FROM clause is never inlined, and each call then re-enters the SQL-function
# executor to evaluate the CASE: measured at 154 us per call against 2.3 us here,
# 67x, on a per-row input mix (a constant argument folds at plan time and measures
# nothing). PL/pgSQL plans the CASE once per session and normalizes the role once
# per call. `CREATE OR REPLACE` may change the language of a function a generated
# column already uses, and does not recompute or rewrite the stored rows.
#
# `SET search_path` pins `btrim`, `lower`, `strpos` and the comparison operators to
# pg_catalog, so a caller's search_path cannot change what a role resolves to;
# pg_temp is listed last so a temporary object cannot shadow them.
def _credit_role_category_function() -> str:
    """Return the IMMUTABLE function rendering the shared credit-role taxonomy."""
    branches = _role_category_branches()
    exact = "\n".join(f"        WHEN normalized_role = {_sql_literal(fragment)} THEN {_sql_literal(category)}" for fragment, category in branches)
    contained = "\n".join(
        f"        WHEN strpos(normalized_role, {_sql_literal(fragment)}) > 0 THEN {_sql_literal(category)}" for fragment, category in branches
    )
    return f"""
        CREATE OR REPLACE FUNCTION graph.credit_role_category(raw_role text)
        RETURNS text
        LANGUAGE plpgsql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        SET search_path = pg_catalog, pg_temp
        AS $credit_role_category$
        DECLARE
            normalized_role text := btrim(lower(raw_role));
        BEGIN
            RETURN CASE
{exact}
{contained}
                ELSE 'other'
            END;
        END
        $credit_role_category$
        """


# A btree entry cannot exceed 2704 bytes after compression, and PostgreSQL refuses
# the row rather than the index: a Discogs credit whose name compressed to 2888 bytes
# stopped the first SQL load on `person_pkey` on 2026-11-04. The credit text is
# free-form and Discogs bounds neither its name nor its role, so every key over
# such a column hashes that column instead of storing it. SHA-256 rather than
# `hashtextextended` or `md5`: a collision would make `ON CONFLICT DO NOTHING` drop
# a real credit in silence, so the hash has to be one a collision is not a
# possibility of, and 32 bytes is a fixed cost however long the name gets.
#
# `convert_to` is STABLE only because its source encoding is the database's, which
# cannot change under a table; naming the destination encoding fixes the bytes the
# hash reads, which is what lets this be IMMUTABLE and so usable in an index. The
# equality this enforces is byte equality, the same as a deterministic collation's
# and therefore the same as the btree keys it replaces: two names differing only in
# Unicode normalization or case stay two rows, as `Person.name` does in Neo4j.
def _text_key_function() -> str:
    """Return the IMMUTABLE function turning a free-text value into a fixed-size key."""
    return """
        CREATE OR REPLACE FUNCTION graph.text_key(value text)
        RETURNS bytea
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        AS $text_key$
        SELECT pg_catalog.sha256(pg_catalog.convert_to(value, 'UTF8'))
        $text_key$
        """


# Two hashes per credit row cost 66 bytes of key to say what one says in 33, so the two
# credit relations key on one hash over both values. Concatenating them alone would make
# `('ab', 'c')` and `('a', 'bc')` the same credit, and a shared key drops the second in
# silence, so the name's length goes first: the text up to the first `:` says where the
# name ends. The body is one expression, so it inlines into the caller.
def _credit_key_function() -> str:
    """Return the IMMUTABLE function keying one credit on a single fixed-size hash."""
    return """
        CREATE OR REPLACE FUNCTION graph.credit_key(person_name text, role text)
        RETURNS bytea
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        AS $credit_key$
        SELECT graph.text_key(pg_catalog.length(person_name)::text || ':' || person_name || role)
        $credit_key$
        """


# The padding `common.person_names.strip_person_name` removes from the two ends of a Person name, as
# inclusive code point ranges: Unicode whitespace plus the separator (Zs, Zl, Zp), control (Cc) and
# format (Cf) categories. It is a committed list, not computed from the interpreter at build time, so
# the schema text does not change with the Python that renders it; `test_graph_schema.py` compares it
# with the live rule, so a Unicode release that adds a character fails there instead of splitting the
# stores. U+0000 is left out because a PostgreSQL text value cannot contain it.
_PERSON_NAME_PADDING: tuple[tuple[int, int], ...] = (
    (0x0001, 0x0020),
    (0x007F, 0x00A0),
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x1680, 0x1680),
    (0x180E, 0x180E),
    (0x2000, 0x200F),
    (0x2028, 0x202F),
    (0x205F, 0x2064),
    (0x2066, 0x206F),
    (0x3000, 0x3000),
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0001, 0xE0001),
    (0xE0020, 0xE007F),
)


def _person_name_padding_class() -> str:
    """Return the regular-expression bracket body matching `_PERSON_NAME_PADDING`."""
    return "".join(f"\\U{low:08X}" if low == high else f"\\U{low:08X}-\\U{high:08X}" for low, high in _PERSON_NAME_PADDING)


# `Person.name` keys a Neo4j node and `graph.person.name` keys the same person here, so the
# padding rule must be the same in both stores. This is `common.person_names.strip_person_name` in
# SQL: nothing but the two ends is touched, interior runs and marks stay, and a name that is all
# padding becomes the empty string, which the credit sources then drop as they drop an empty name.
def _strip_person_name_function() -> str:
    """Return the IMMUTABLE function stripping the padding of a Person name at both ends."""
    padding = _person_name_padding_class()
    return f"""
        CREATE OR REPLACE FUNCTION graph.strip_person_name(name text)
        RETURNS text
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        AS $strip_person_name$
        SELECT pg_catalog.regexp_replace(name, '^[{padding}]+|[{padding}]+$', '', 'g')
        $strip_person_name$
        """


# The MusicBrainz relationship vocabulary, copied verbatim from
# `musicbrainz-graph-enricher`'s `brainzgraphinator/_projections.py`. The two
# stores disagree today and that disagreement is the gap this closes:
# `musicbrainz-sql-loader` stores the raw MusicBrainz string while the graph
# enricher maps it to a Neo4j relationship type before it writes an edge, so a
# query ported from Cypher asks for `MEMBER_OF` and finds `member of band`.
#
# The enricher resolves an unmapped string to None and writes no edge at all.
# The relational side cannot drop the row — `musicbrainz.relationships` holds
# every relationship the loader ingested, not only the eight the enricher
# projects — so the mapped column is NULL there and the raw string stays
# readable beside it. A consumer filtering on the mapped name therefore sees
# exactly the edges Neo4j carries, and one filtering on the raw string sees
# everything.
MUSICBRAINZ_RELATIONSHIP_TYPES: dict[str, str] = {
    "member of band": "MEMBER_OF",
    "collaboration": "COLLABORATED_WITH",
    "teacher": "TAUGHT",
    "tribute": "TRIBUTE_TO",
    "founder": "FOUNDED",
    "supporting musician": "SUPPORTED",
    "subgroup": "SUBGROUP_OF",
    "artist rename": "RENAMED_TO",
}


def _mb_relationship_type_function() -> str:
    """Return the IMMUTABLE function rendering the enricher's relationship map."""
    branches = "\n".join(
        f"            WHEN {_sql_literal(raw)} THEN {_sql_literal(mapped)}" for raw, mapped in sorted(MUSICBRAINZ_RELATIONSHIP_TYPES.items())
    )
    return f"""
        CREATE OR REPLACE FUNCTION graph.mb_relationship_type(raw_relationship_type text)
        RETURNS text
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        AS $mb_relationship_type$
        SELECT CASE raw_relationship_type
{branches}
        END
        $mb_relationship_type$
        """


def _medium_label_function() -> str:
    """Return the IMMUTABLE function rendering the vendored media taxonomy's labels.

    An id the vendored vocabulary does not carry falls back to the id itself,
    which is what the enricher does: a release whose producer ran a newer taxonomy
    keeps its media in the graph, with a cosmetic label a later pass corrects.
    """
    branches = "\n".join(f"            WHEN {_sql_literal(medium)} THEN {_sql_literal(medium_label(medium))}" for medium in sorted(medium_ids()))
    return f"""
        CREATE OR REPLACE FUNCTION graph.medium_label(medium_id text)
        RETURNS text
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        RETURNS NULL ON NULL INPUT
        AS $medium_label$
        SELECT CASE medium_id
{branches}
            ELSE medium_id
        END
        $medium_label$
        """


# One row per `extraartists` credit that names both a person and a role — the two
# the enricher requires before it MERGEs a `:Person` or a `[:CREDITED_ON]`. A name is
# stripped of its surrounding padding and nothing else (`graph.strip_person_name`, the
# rule `common.person_names.strip_person_name` applies in both loaders): `Person.name`
# is the Neo4j key, so folding or otherwise normalizing it here would key the vertex
# differently from the node it mirrors, and leaving the padding would re-create the
# padded rows the loaders no longer write. A name that is all padding is dropped.
_CREDIT_SOURCE = f"""
    SELECT releases.data_id              AS release_id,
           graph.strip_person_name(credit.value ->> 'name') AS person_name,
           credit.value ->> 'role'       AS role,
           btrim(credit.value ->> 'id')  AS artist_id
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("releases.data -> 'extraartists'")}) AS credit(value)
    WHERE {_non_empty("graph.strip_person_name(credit.value ->> 'name')")}
      AND {_non_empty("credit.value ->> 'role'")}
"""  # noqa: S608 -- composed of module constants only

# One row per `extraartists` credit on a track, or on one of its sub-tracks (a
# medley or suite indexed under a parent track). `tracklist` and `sub_tracks`
# are Discogs' own field names for this nesting, and both -- like a track's own
# `extraartists`/`artists` -- keep the raw xmltodict wrapper `_xmltodict_array`
# unwraps: `discogs-ingestion`'s `normalize_release` flattens `extraartists` at
# release level but never recurses into `tracklist`, so everything nested
# inside a track is still `{"track": {...}}` for one, `{"track": [...]}` for
# several, exactly as `_xmltodict_array`'s docstring has it.
#
# The track and the sub-track branches key on ordinal position, not on the
# dump's own `position` string: a heading entry's `position` is empty, and two
# entries sharing a `position` are not unheard of, so keying on it would drop
# the first case and collapse the second. `WITH ORDINALITY` costs one bigint
# per unnest and is stable for one dump's document, which is the only stretch
# a key inside one row's projection needs to survive. `sub_track_ordinal` is
# `0` for a credit on the track itself and the sub-track's own 1-based ordinal
# otherwise, rather than `NULL`, because a primary key column cannot be
# `NULL`; `track_position` still carries the dump's own string, kept as a
# plain column so a consumer that wants it for display still can.
#
# Same rule as `_CREDIT_SOURCE`: names are stripped of padding only, and this is the
# release-level rule extended one level deeper, not a new one. `artist_id` is
# carried through exactly as `_CREDIT_SOURCE` carries it — unused by
# `track_credited_on`, which never stores it, and read instead by `same_as`'s
# own body below, so a track-level credit resolves to an artist id the same
# way a release-level one does.
_TRACK_CREDIT_SOURCE = f"""
    SELECT releases.data_id                AS release_id,
           track.ordinality                AS track_ordinal,
           0::bigint                       AS sub_track_ordinal,
           track.value ->> 'position'      AS track_position,
           graph.strip_person_name(credit.value ->> 'name') AS person_name,
           credit.value ->> 'role'         AS role,
           btrim(credit.value ->> 'id')    AS artist_id
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("releases.data -> 'tracklist'", "track")})
        WITH ORDINALITY AS track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("track.value -> 'extraartists'", "artist")}) AS credit(value)
    WHERE {_non_empty("graph.strip_person_name(credit.value ->> 'name')")}
      AND {_non_empty("credit.value ->> 'role'")}
    UNION ALL
    SELECT releases.data_id                    AS release_id,
           track.ordinality                    AS track_ordinal,
           sub_track.ordinality                AS sub_track_ordinal,
           sub_track.value ->> 'position'      AS track_position,
           graph.strip_person_name(credit.value ->> 'name') AS person_name,
           credit.value ->> 'role'             AS role,
           btrim(credit.value ->> 'id')        AS artist_id
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("releases.data -> 'tracklist'", "track")})
        WITH ORDINALITY AS track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("track.value -> 'sub_tracks'", "track")})
        WITH ORDINALITY AS sub_track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("sub_track.value -> 'extraartists'", "artist")}) AS credit(value)
    WHERE {_non_empty("graph.strip_person_name(credit.value ->> 'name')")}
      AND {_non_empty("credit.value ->> 'role'")}
"""  # noqa: S608 -- composed of module constants only

# One row per formal `<artists>` performer on a track or sub-track — the same
# id-bearing shape `by_artist` reads from `releases.data->'artists'` at release
# level, most often naming a different artist than the release's own credit on
# a various-artists compilation. `_usable_id` drops the same falsy id and
# Discogs "no entity" `0` sentinel `by_artist` drops, for the same reason, and
# the ordinal keying and xmltodict unwrap are `_TRACK_CREDIT_SOURCE`'s own.
_TRACK_PERFORMER_SOURCE = f"""
    SELECT releases.data_id                AS release_id,
           track.ordinality                AS track_ordinal,
           0::bigint                       AS sub_track_ordinal,
           track.value ->> 'position'      AS track_position,
           btrim(artist.value ->> 'id')    AS artist_id
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("releases.data -> 'tracklist'", "track")})
        WITH ORDINALITY AS track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("track.value -> 'artists'", "artist")}) AS artist(value)
    WHERE {_usable_id("artist.value ->> 'id'")}
    UNION ALL
    SELECT releases.data_id                    AS release_id,
           track.ordinality                    AS track_ordinal,
           sub_track.ordinality                AS sub_track_ordinal,
           sub_track.value ->> 'position'      AS track_position,
           btrim(artist.value ->> 'id')        AS artist_id
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("releases.data -> 'tracklist'", "track")})
        WITH ORDINALITY AS track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("track.value -> 'sub_tracks'", "track")})
        WITH ORDINALITY AS sub_track(value, ordinality)
    CROSS JOIN LATERAL jsonb_array_elements({_xmltodict_array("sub_track.value -> 'artists'", "artist")}) AS artist(value)
    WHERE {_usable_id("artist.value ->> 'id'")}
"""  # noqa: S608 -- composed of module constants only

# One row per entry of the canonical companies block (ADR 0011). A pre-cutover
# record whose `companies` key still holds the RAW Discogs list contributes
# nothing: subscripting a JSON array by a text key yields NULL, so the guard
# resolves it to an empty array. That is the intended reading — such a record is
# silent about company credits rather than asserting it has none.
#
# The identity rule is the producer's: a whole Discogs id of at least one when the
# source supplies one, otherwise `name:` followed by the name case-folded with
# inner whitespace collapsed. PostgreSQL's `lower` is an approximation of Python's
# `casefold` — they differ for a handful of characters such as the German eszett —
# and punctuation is deliberately left alone, so two spellings differing by a comma
# stay two companies a later reconciliation can merge.
_COMPANY_SOURCE = f"""
    SELECT releases.data_id AS release_id,
           item.ordinality  AS entry_position,
           CASE
               WHEN btrim(item.value ->> 'discogs_id') ~ '^0*[1-9][0-9]*$' THEN btrim(item.value ->> 'discogs_id')
               WHEN {_non_empty("btrim(item.value ->> 'name')")}
                   THEN 'name:' || lower(regexp_replace(btrim(item.value ->> 'name'), '\\s+', ' ', 'g'))
           END AS company_id,
           NULLIF(btrim(item.value ->> 'name'), '') AS company_name,
           NULLIF(btrim(item.value ->> 'role'), '') AS role,
           COALESCE(NULLIF(btrim(item.value ->> 'role_category'), ''), 'other') AS role_category
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("releases.data -> 'companies' -> 'items'")}) WITH ORDINALITY AS item(value, ordinality)
"""  # noqa: S608 -- composed of module constants only

# A medium entry's unit count, defaulting to one exactly as the enricher does for
# an absent, non-integer, boolean, or non-positive `qty`. The digit bound keeps a
# pathological value from overflowing the cast rather than defaulting.
_MEDIUM_QUANTITY = (
    "CASE WHEN jsonb_typeof(item.value -> 'qty') = 'number' "
    "AND (item.value ->> 'qty') ~ '^[0-9]{1,9}$' "
    "AND (item.value ->> 'qty')::bigint >= 1 "
    "THEN (item.value ->> 'qty')::bigint ELSE 1 END"
)

# One row per canonical media item, from both providers' release tables. `:Medium`
# and `:MediaFamily` nodes are shared across catalogs and each provider writes its
# own `[:ISSUED_ON]` edge to them, so `source` is part of the edge key rather than
# a property, and the MusicBrainz side joins down to the Discogs release id the
# enricher keys `:Release` on.
_MEDIA_SOURCE = f"""
    SELECT releases.data_id          AS release_id,
           'discogs'::text           AS provider,
           item.value ->> 'medium'   AS medium_id,
           item.value ->> 'family'   AS family_name,
           {_MEDIUM_QUANTITY}        AS qty
    FROM public.releases AS releases
    CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("releases.media -> 'items'")}) AS item(value)
    WHERE {_non_empty("item.value ->> 'medium'")}
      AND {_non_empty("item.value ->> 'family'")}
    UNION ALL
    SELECT releases.data_id          AS release_id,
           'musicbrainz'::text       AS provider,
           item.value ->> 'medium'   AS medium_id,
           item.value ->> 'family'   AS family_name,
           {_MEDIUM_QUANTITY}        AS qty
    FROM musicbrainz.releases AS mb_release
    JOIN public.releases AS releases ON releases.data_id = mb_release.discogs_release_id::text
    CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("mb_release.media -> 'items'")}) AS item(value)
    WHERE {_non_empty("item.value ->> 'medium'")}
      AND {_non_empty("item.value ->> 'family'")}
"""  # noqa: S608 -- composed of module constants only


def _credit_views() -> list[tuple[str, str]]:
    """Return the one credit-and-media relation that stays a view.

    `person`, `company`, `medium`, and `media_family` are vertex tables now, and
    `credited_on`, `same_as`, `credited_to`, and `issued_on` are edge tables; the
    sources above are retained because the phase 0 comparison schema still
    renders them, not because the initializer creates them.

    `in_family` is bounded by the media taxonomy — a few dozen rows — so Table 2
    of the coverage spike keeps it a view, now over `graph.medium` rather than
    over a re-unnest of both providers' media blocks. The `medium` table already
    carries the family each medium belongs to, so the relation is a projection
    of one small table joined to the family vertex it resolves to.
    """
    return [
        _view(
            "in_family",
            """
SELECT medium.medium_id AS medium_id,
       medium.family    AS family_name
FROM graph.medium AS medium
JOIN graph.media_family AS family ON family.name = medium.family
""",
        ),
    ]


# The four labels Neo4j carries counters on, each paired with the relation
# holding its own rows and the relation holding its counters. A property graph
# admits ONE element table per label — two tables sharing a label must expose an
# identical property set, and PostgreSQL 19 beta 3 refuses the pair outright
# with `mismatching number of properties in definition of label "genre"` — so
# the counters cannot be attached to the label as a second element table. A view
# that joins the two is one element table, which is what makes
# `MATCH (g IS genre) COLUMNS (g.release_count)` read exactly as the Cypher it
# replaces.
_COUNTER_BEARING_VERTICES: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("genre_vertex", "genre", "genre_stats", ("name",), ("release_count", "artist_count", "label_count", "style_count")),
    ("style_vertex", "style", "style_stats", ("name",), ("release_count", "artist_count", "label_count", "genre_count")),
    (
        "label_vertex",
        "label",
        "label_stats",
        ("label_id", "name", "gm_item_id", "hash", "updated_at", "gm_id"),
        ("release_count", "artist_count", "genre_count"),
    ),
    ("artist_vertex", "artist", "artist_degree", ("artist_id", "name", "gm_item_id", "hash", "updated_at", "gm_id"), ("degree",)),
)

# The join column of each, which is also the key of both relations either side
# of it. That the counter relation is UNIQUE on it is the whole reason this
# shape is free: the planner removes a LEFT JOIN to a uniquely-keyed relation
# outright when no column of it is selected, so a traversal that never names a
# counter plans exactly as it did against the storage relation alone.
_COUNTER_JOIN_COLUMNS = {"genre_vertex": "name", "style_vertex": "name", "label_vertex": "label_id", "artist_vertex": "artist_id"}


def _counter_vertex_view(relation: str, storage: str, counters: str, carried: tuple[str, ...], counted: tuple[str, ...]) -> tuple[str, str]:
    """Return the vertex projection joining one storage relation to its counters.

    A count reads zero where the loader has not computed one yet, because every
    caller of these does arithmetic on it and a null would propagate through a
    ratio or a sum. `first_year` is deliberately not defaulted: an unknown first
    year must not read as year zero, and every caller of it tests for null
    already.
    """
    join = _COUNTER_JOIN_COLUMNS[relation]
    columns = [f"       {storage}.{column:<14} AS {column}," for column in carried]
    columns.extend(f"       COALESCE({counters}.{column}, 0)::bigint AS {column}," for column in counted)
    if counters.endswith("_stats") and counters != "label_stats":
        columns.append(f"       {counters}.first_year AS first_year,")
    body = "\n".join(columns).rstrip(",")
    return _view(
        relation,
        f"""
SELECT
{body}
FROM graph.{storage} AS {storage}
LEFT JOIN graph.{counters} AS {counters} ON {counters}.{join} = {storage}.{join}
""",  # noqa: S608 -- composed of module constants only
    )


def _counter_views() -> list[tuple[str, str]]:
    """Return the vertex projections carrying the counters, and release degree.

    Eight `catalog-api` functions read counters that `graphinator` writes onto
    `:Genre`, `:Style`, `:Label`, and `:Artist` nodes in a post-import pass.
    `explore_genre`'s own docstring records that reading `g.release_count`
    replaces four traversal queries — roughly 200 million database hits for Rock
    — with one property read, and re-aggregating on request is the failure that
    took the rarity pipeline down for thirty-three days. So these have to stay
    properties of the label the Cypher names, not a second label a rewrite has
    to learn.

    Each label therefore binds a projection that joins its storage relation to
    its counter relation. The counter relations stay exactly as the loaders
    write them; nothing here duplicates a row.

    `graph.release_degree` is the one counter that is NOT folded onto its label,
    and the reason is a measurement rather than a rule. Its live half is a pair
    of lateral counts over `user_collections` and `user_wantlists`, which no
    unique key makes removable, so folding it onto the `release` vertex would
    make every release binding in every traversal count collection and wantlist
    rows even where degree is never read — a nine-line plan becomes nineteen.
    It stays its own label, and `MATCH (r IS release_degree WHERE r.release_id =
    …)` is the one spelling a rewrite has to carry forward.
    """
    views = [_counter_vertex_view(*entry) for entry in _COUNTER_BEARING_VERTICES]
    views.append(
        _view(
            "release_degree",
            """
SELECT base.release_id                                             AS release_id,
       (base.degree + collected.tally + wanted.tally)::bigint      AS degree
FROM graph.release_degree_base AS base
CROSS JOIN LATERAL (
    SELECT CASE WHEN base.release_id ~ '^[0-9]+$' THEN base.release_id::bigint END AS discogs_id
) AS numeric_id
CROSS JOIN LATERAL (
    SELECT count(*) AS tally
    FROM public.user_collections AS collection
    WHERE collection.release_id = numeric_id.discogs_id
) AS collected
CROSS JOIN LATERAL (
    SELECT count(*) AS tally
    FROM public.user_wantlists AS wantlist
    WHERE wantlist.release_id = numeric_id.discogs_id
) AS wanted
""",
        )
    )
    return views
