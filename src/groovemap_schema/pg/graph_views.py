"""The `graph` schema itself and its vertex and edge views over the entity documents."""

from __future__ import annotations


# ── Graph schema (vertex and edge views) ──────────────────────────────────────
# The `graph` schema re-presents the catalog tables as the vertex and edge
# relations that mirror the graph the Neo4j enrichers already build, without
# copying a byte: every object here is a view over a table `entities` or `musicbrainz` defines.
#
# Naming is the contract. A vertex view is named for the Neo4j label it mirrors
# (`graph.artist` for `:Artist`) and an edge view for the relationship type
# (`graph.by_artist` for `[:BY]`), lowercased and de-reserved — `:User` becomes
# `graph.app_user`, the label ADR 0012 records for it, because `user` is a
# reserved word, and `[:BY]`, `[:ON]` and `[:IS]` become `by_artist`,
# `on_label`, `in_genre` and `in_style` so each relation has an unambiguous SQL
# name. Where ADR 0012 names a label, its
# mapping table is the contract and this schema follows it.
#
# Every edge view exposes a stable key column set, catalogued in
# docs/architecture/graph.md, plus the source and target key columns that join to the
# corresponding vertex views. Discogs ids live inside JSONB documents as numbers
# while the catalog tables key on `data_id VARCHAR`, so every id is read with
# `->>` and compared as text. Base tables are schema-qualified so a view's
# meaning does not depend on the search_path in force when it was created.
#
# Several bodies are composed with f-strings and carry an S608 suppression. Every
# interpolated value is a module-level constant — a table name, a JSON key, a
# fragment built by the helpers below — and none of it reaches this module from
# a caller, a request, or a row. There is no runtime input to inject.
_GRAPH_SCHEMA_STATEMENT = ("graph schema", "CREATE SCHEMA IF NOT EXISTS graph")

# Trigram search is what the six full-text query functions the coverage spike
# found need, and it is one of the two reasons the name-keyed vertex relations
# had to stop being views. Creating the extension can need a privilege a
# hardened deployment withholds, so every index that uses it is guarded on the
# extension being present rather than on this statement having succeeded: the
# worst case is a deployment without trigram search, not a deployment without a
# schema.
_PG_TRGM_STATEMENT = ("pg_trgm extension", "CREATE EXTENSION IF NOT EXISTS pg_trgm")


def _jsonb_array(expression: str) -> str:
    """Return the JSONB array at EXPRESSION, or an empty array when it is not one.

    Discogs documents are not schema-checked, so `data->'artists'` can be absent,
    null, or — for a malformed record — a scalar. `jsonb_array_elements` raises on
    all three, which would take down a whole view rather than skip one row, so
    every unnest in this schema goes through this guard.
    """
    return f"CASE WHEN jsonb_typeof({expression}) = 'array' THEN {expression} ELSE '[]'::jsonb END"


def _text_array(expression: str) -> str:
    """Return the JSONB string array at EXPRESSION as `text[]`, empty when absent.

    The guard is the subquery's own WHERE rather than a surrounding CASE: with no
    row qualifying, the set-returning function in the target list is never
    reached, and `ARRAY()` over zero rows is an empty array rather than NULL.
    """
    return f"ARRAY(SELECT jsonb_array_elements_text({expression}) WHERE jsonb_typeof({expression}) = 'array')"


def _usable_id(expression: str) -> str:
    """Return the predicate keeping the ids the graph enricher keeps.

    `graphinator` drops every array element whose `id` is falsy, so a missing id
    and the Discogs "no entity" sentinel `0` both drop the element rather than
    producing an edge to a vertex that does not exist.
    """
    return f"NULLIF(btrim({expression}), '') IS NOT NULL AND btrim({expression}) <> '0'"


def _non_empty(expression: str) -> str:
    """Return the predicate keeping a non-null, non-empty text value."""
    return f"NULLIF({expression}, '') IS NOT NULL"


def _xmltodict_array(container: str, key: str) -> str:
    """Return the JSONB array CONTAINER's xmltodict wrapper unwraps to under KEY.

    Mirrors `discogs-ingestion`'s `unwrap_container` (`src/discogs/normalize.rs`)
    exactly, because `normalize_release` calls it on every release field this
    schema reads at release level (`artists`, `labels`, `extraartists`,
    `companies`, `identifiers`, `formats`, `genres`, `styles`) but never on
    `tracklist` or on anything nested inside a track — `sub_tracks`, and a
    track's or sub-track's own `extraartists`/`artists`. Those stay exactly as
    the raw Discogs XML converts: one child collapses to a bare object under
    KEY (`{"track": {...}}`) rather than a one-element array, several children
    are a real array under KEY (`{"track": [...]}`), and a track or sub-track
    with none of the relevant child has no KEY at all. Reading that shape with
    `_jsonb_array`'s plain "is it an array" guard sees an object, not an array,
    and unnests nothing — every track-level relation would be silently empty
    against a real dump while looking correct against a synthetic fixture that
    happened to store a plain array.

    - CONTAINER already an array: returned as-is (a future producer that
      normalizes tracklist the way it normalizes everything else costs this
      function nothing).
    - CONTAINER an object carrying KEY: that value, itself unwrapped the same
      way `ensure_list` unwraps it -- an array kept, a JSON `null` emptied, and
      anything else (the single-child case) wrapped as one element.
    - CONTAINER an object without KEY, or null, or absent: empty array.
    - Anything else (a bare scalar where an object was expected): wrapped as a
      single-element array, which is `unwrap_container`'s own fallback and
      only a defensive mirror -- no known Discogs shape reaches it.
    """
    inner = f"({container}) -> '{key}'"
    return (
        f"CASE WHEN jsonb_typeof({container}) = 'array' THEN {container} "
        f"WHEN jsonb_typeof({container}) = 'object' AND ({container}) ? '{key}' THEN "
        f"CASE WHEN jsonb_typeof({inner}) = 'array' THEN {inner} "
        f"WHEN jsonb_typeof({inner}) = 'null' THEN '[]'::jsonb "
        f"ELSE jsonb_build_array({inner}) END "
        f"WHEN {container} IS NULL OR jsonb_typeof({container}) IN ('object', 'null') THEN '[]'::jsonb "
        f"ELSE jsonb_build_array({container}) END"
    )


def _view(name: str, body: str) -> tuple[str, str]:
    """Return the named CREATE OR REPLACE VIEW statement for one graph relation.

    CREATE OR REPLACE is the idempotency spelling PostgreSQL offers for a view:
    re-running it against an identical definition is a no-op, and nothing here
    ever drops a relation a consumer may be reading.
    """
    return (f"graph.{name} view", f"CREATE OR REPLACE VIEW graph.{name} AS\n{body.strip()}")


# Genre and Style vertices are the distinct tag names across both documents that
# carry them; the enricher MERGEs the same node from a release and from a master.
_TAGGED_DOCUMENTS = """
    SELECT releases.data AS document FROM public.releases AS releases
    UNION ALL
    SELECT masters.data AS document FROM public.masters AS masters
"""


# The native catalog identity ADR 0009 mints, read from the one table
# catalog-api's `gm_id` projection job reads. `provider_aliases` carries a
# partial UNIQUE index on `(provider, entity_kind, external_id) WHERE valid_to
# IS NULL`, so this is a single index probe per entity row and cannot turn one
# vertex into two. A Discogs id is stringified into `external_id`, which is what
# makes the comparison against `data_id` a text comparison rather than a cast.
_NATIVE_IDENTITY_JOIN = """
LEFT JOIN public.provider_aliases AS alias
       ON alias.provider = 'discogs'
      AND alias.entity_kind = '{kind}'
      AND alias.external_id = {table}.data_id
      AND alias.valid_to IS NULL
"""


def _native_identity_join(table: str, kind: str) -> str:
    """Return the LEFT JOIN exposing one entity table's native `gm_id`."""
    return _NATIVE_IDENTITY_JOIN.format(table=table, kind=kind).strip()


# `Release.formats` is read by six catalog-api functions and is what
# `graphinator` flattens out of `data->'formats'[].name`. The same array-typed
# guard the tag arrays use applies, because a malformed document must skip a row
# rather than fail the view.
_FORMAT_NAMES = f"""ARRAY(SELECT format.value ->> 'name'
             FROM jsonb_array_elements({_jsonb_array("releases.data -> 'formats'")}) AS format(value)
             WHERE {_non_empty("btrim(format.value ->> 'name')")})"""  # noqa: S608 -- composed of module constants only

# `Release.catalog_number` is written twice in the graph today — by `graphinator`
# from `labels[0].catno` and again by catalog-api's syncer — and neither
# `user_collections` nor `user_wantlists` has a column for it. The Discogs copy
# is the one with a relational home. Subscripting a non-array by an integer
# yields NULL, so a flattened `labels` block contributes nothing rather than
# raising.
_CATALOG_NUMBER = "NULLIF(btrim(releases.data -> 'labels' -> 0 ->> 'catno'), '')"


def _discogs_vertex_views() -> list[tuple[str, str]]:
    """Return the four vertex views over the Discogs entity tables.

    Each publishes its key as `text` rather than the `character varying` the
    catalog table keys on, because PostgreSQL 19 cannot resolve an equality
    operator for a `character varying` property-graph vertex key. That retires
    the appended `<entity>_key` restatements the phase 0 views carried for the
    same reason: with the published key already `text` there is nothing left for
    a second column to restate. `_key_retype_migration` is what lets the
    republished view land on a database that still holds the old shape.

    Each also appends `gm_id`, the native catalog identity ADR 0009 mints. It is
    read from `provider_aliases` — the one table catalog-api's `gm_id`
    projection job reads — through the partial unique index on
    `(provider, entity_kind, external_id) WHERE valid_to IS NULL`, so the join
    is a single index probe and cannot multiply a row. Exposing it here is what
    makes the projection job's cross-store copy unnecessary: a consumer that
    wants the native id of a Discogs entity reads it off the vertex.

    `graph.genre` and `graph.style` are no longer here. They are tables now; see
    `_vertex_table_statements`.
    """
    return [
        _view(
            "artist",
            f"""
SELECT artists.data_id::text   AS artist_id,
       artists.data ->> 'name' AS name,
       artists.gm_item_id      AS gm_item_id,
       artists.hash            AS hash,
       artists.updated_at      AS updated_at,
       alias.native_id         AS gm_id
FROM public.artists AS artists
{_native_identity_join("artists", "artist")}
""",  # noqa: S608 -- composed of module constants only
        ),
        _view(
            "label",
            f"""
SELECT labels.data_id::text   AS label_id,
       labels.data ->> 'name' AS name,
       labels.gm_item_id      AS gm_item_id,
       labels.hash            AS hash,
       labels.updated_at      AS updated_at,
       alias.native_id        AS gm_id
FROM public.labels AS labels
{_native_identity_join("labels", "label")}
""",  # noqa: S608 -- composed of module constants only
        ),
        _view(
            "master",
            f"""
SELECT masters.data_id::text    AS master_id,
       masters.data ->> 'title' AS title,
       masters.data ->> 'year'  AS year,
       {_text_array("masters.data -> 'genres'")} AS genres,
       {_text_array("masters.data -> 'styles'")} AS styles,
       masters.gm_item_id       AS gm_item_id,
       masters.hash             AS hash,
       masters.updated_at       AS updated_at,
       alias.native_id          AS gm_id
FROM public.masters AS masters
{_native_identity_join("masters", "master")}
""",  # noqa: S608 -- composed of module constants only
        ),
        _view(
            "release",
            f"""
SELECT releases.data_id::text    AS release_id,
       releases.data ->> 'title' AS title,
       releases.data ->> 'year'  AS year,
       NULLIF(btrim(releases.data ->> 'country'), '') AS country,
       {_text_array("releases.data -> 'genres'")} AS genres,
       {_text_array("releases.data -> 'styles'")} AS styles,
       {_text_array("releases.media -> 'families'")} AS media_families,
       releases.gm_item_id       AS gm_item_id,
       releases.hash             AS hash,
       releases.updated_at       AS updated_at,
       {_FORMAT_NAMES}           AS formats,
       {_CATALOG_NUMBER}         AS catalog_number,
       alias.native_id           AS gm_id
FROM public.releases AS releases
{_native_identity_join("releases", "release")}
""",  # noqa: S608 -- composed of module constants only
        ),
    ]


def _discogs_edge_views() -> list[tuple[str, str]]:
    """Return the two Discogs edge relations that stay views.

    The other thirteen are tables now; see `_EDGE_TABLES`. These two are the
    ones Table 2 of the coverage spike keeps as views, and for the same reason
    in both cases: the relation is bounded by a taxonomy rather than by the
    catalog. `part_of` is bounded by 757 styles times 16 genres and `sublabel_of`
    is not read by anything in `api/queries/` at all, so neither pays for a
    write path. Table 2 says to materialize `sublabel_of` only when a caller
    appears, and none has.

    Both now inner-join the vertex tables their endpoints resolve to, which is
    the discipline the MusicBrainz relationship views already follow: an edge
    appears once both of its endpoints are loaded, and never points at a vertex
    row that is not there. `sublabel_of` is the exception — both its endpoints
    are `public.labels`, which is a real table the loader writes directly, so
    there is nothing to wait for.
    """
    genres = "source.document -> 'genres'"
    styles = "source.document -> 'styles'"
    return [
        # PART_OF is unambiguous only when the source record carries exactly one
        # genre: with two, nothing in the document says which genre a style sits
        # under. Release and master documents both assert it and the enricher
        # projects both, so both are unioned here. The single-genre guard is
        # carried over verbatim from the phase 0 view — it is the whole
        # correctness argument for the relation and materializing the two
        # endpoint vertices around it must not weaken it.
        _view(
            "part_of",
            f"""
SELECT asserted.style_name AS style_name,
       asserted.genre_name AS genre_name
FROM (
    SELECT DISTINCT style.value   AS style_name,
           genre.genre_name       AS genre_name
    FROM ({_TAGGED_DOCUMENTS.strip()}) AS source
    CROSS JOIN LATERAL (
        SELECT single.value AS genre_name
        FROM jsonb_array_elements_text({_jsonb_array(genres)}) AS single(value)
    ) AS genre
    CROSS JOIN LATERAL jsonb_array_elements_text({_jsonb_array(styles)}) AS style(value)
    WHERE jsonb_array_length({_jsonb_array(genres)}) = 1
      AND {_non_empty("genre.genre_name")}
      AND {_non_empty("style.value")}
) AS asserted
JOIN graph.style AS style ON style.name = asserted.style_name
JOIN graph.genre AS genre ON genre.name = asserted.genre_name
""",  # noqa: S608 -- composed of module constants only
        ),
        # A label hierarchy is stated from both ends: `parentLabel` on the child
        # and `sublabels` on the parent.
        _view(
            "sublabel_of",
            f"""
SELECT labels.data_id::text                            AS sublabel_id,
       btrim(labels.data -> 'parentLabel' ->> 'id')    AS parent_label_id
FROM public.labels AS labels
WHERE {_usable_id("labels.data -> 'parentLabel' ->> 'id'")}
UNION
SELECT btrim(element.value ->> 'id') AS sublabel_id,
       labels.data_id::text          AS parent_label_id
FROM public.labels AS labels
CROSS JOIN LATERAL jsonb_array_elements({_jsonb_array("labels.data -> 'sublabels'")}) AS element(value)
WHERE {_usable_id("element.value ->> 'id'")}
""",  # noqa: S608 -- composed of module constants only
        ),
    ]


# The MusicBrainz entity types the loader writes into `musicbrainz.relationships`,
# each paired with the table keyed on that type's mbid and the fragment used in
# view names. `release-group` is the spelling the loader normalizes onto, so it is
# matched verbatim and spelled `release_group` in identifiers.
_MUSICBRAINZ_GRAPH_ENTITIES: list[tuple[str, str, str]] = [
    ("artist", "musicbrainz.artists", "artist"),
    ("label", "musicbrainz.labels", "label"),
    ("release", "musicbrainz.releases", "release"),
    ("release-group", "musicbrainz.release_groups", "release_group"),
]


def _musicbrainz_vertex_views() -> list[tuple[str, str]]:
    """Return the vertex views over the four MusicBrainz catalog tables.

    Each publishes its table's `gm_item_id` last, under the name and `uuid` type
    the Discogs vertices already use, so a reader can relate an `mb_release` to
    the Discogs `release` it describes by native id (design ADR 0012's
    amendment, section 3). It is appended because `CREATE OR REPLACE VIEW` may
    only add a column at the end; `discogs_release_id` and its siblings stay as
    the catalog's own assertion.
    """
    return [
        _view(
            "mb_artist",
            """
SELECT artists.mbid              AS mbid,
       artists.name              AS name,
       artists.sort_name         AS sort_name,
       artists.type              AS type,
       artists.gender            AS gender,
       artists.begin_date        AS begin_date,
       artists.end_date          AS end_date,
       artists.ended             AS ended,
       artists.area              AS area,
       artists.begin_area        AS begin_area,
       artists.end_area          AS end_area,
       artists.disambiguation    AS disambiguation,
       artists.discogs_artist_id AS discogs_artist_id,
       artists.updated_at        AS updated_at,
       artists.gm_item_id        AS gm_item_id
FROM musicbrainz.artists AS artists
""",
        ),
        _view(
            "mb_label",
            """
SELECT labels.mbid             AS mbid,
       labels.name             AS name,
       labels.type             AS type,
       labels.label_code       AS label_code,
       labels.begin_date       AS begin_date,
       labels.end_date         AS end_date,
       labels.ended            AS ended,
       labels.area             AS area,
       labels.disambiguation   AS disambiguation,
       labels.discogs_label_id AS discogs_label_id,
       labels.updated_at       AS updated_at,
       labels.gm_item_id       AS gm_item_id
FROM musicbrainz.labels AS labels
""",
        ),
        _view(
            "mb_release",
            f"""
SELECT releases.mbid               AS mbid,
       releases.name               AS name,
       releases.barcode            AS barcode,
       releases.status             AS status,
       releases.release_group_mbid AS release_group_mbid,
       releases.discogs_release_id AS discogs_release_id,
       {_text_array("releases.media -> 'families'")} AS media_families,
       releases.updated_at         AS updated_at,
       releases.gm_item_id         AS gm_item_id
FROM musicbrainz.releases AS releases
""",  # noqa: S608 -- composed of module constants only
        ),
        _view(
            "mb_release_group",
            """
SELECT release_groups.mbid               AS mbid,
       release_groups.name               AS name,
       release_groups.type               AS type,
       release_groups.secondary_types    AS secondary_types,
       release_groups.first_release_date AS first_release_date,
       release_groups.disambiguation     AS disambiguation,
       release_groups.discogs_master_id  AS discogs_master_id,
       release_groups.updated_at         AS updated_at,
       release_groups.gm_item_id         AS gm_item_id
FROM musicbrainz.release_groups AS release_groups
""",
        ),
    ]


def _musicbrainz_edge_views() -> list[tuple[str, str]]:
    """Return one edge view per ordered MusicBrainz endpoint-type pair.

    `musicbrainz.relationships` is polymorphic — one table holding every
    (source type, target type) combination — and carries no foreign keys, so a
    row can name an mbid the loader has not stored yet. A property graph needs
    the opposite: one typed edge relation per endpoint pair, every row of which
    resolves to a vertex. Each view therefore filters on its pair and inner-joins
    both endpoint tables, which is what drops the dangling rows.

    All sixteen ordered pairs over the four modelled entity types are declared
    rather than only the pairs some catalog happens to hold today, so the set of
    relations is a property of the schema and not of the data loaded into it.

    `relationship_type` publishes the Neo4j type name, so a query ported from
    Cypher reads the vocabulary it was written against; `raw_relationship_type`
    is appended after it and publishes the MusicBrainz string the loader stored.
    Both are text and both are present on all sixteen views, which is what lets
    them keep sharing one `mb_related` label.
    """
    views: list[tuple[str, str]] = []
    for source_type, source_table, source_name in _MUSICBRAINZ_GRAPH_ENTITIES:
        for target_type, target_table, target_name in _MUSICBRAINZ_GRAPH_ENTITIES:
            views.append(
                _view(
                    f"mb_rel_{source_name}_{target_name}",
                    f"""
SELECT relationship.id                AS relationship_id,
       relationship.source_mbid       AS source_mbid,
       relationship.target_mbid       AS target_mbid,
       graph.mb_relationship_type(relationship.relationship_type) AS relationship_type,
       relationship.begin_date        AS begin_date,
       relationship.end_date          AS end_date,
       relationship.ended             AS ended,
       relationship.attributes        AS attributes,
       relationship.relationship_type AS raw_relationship_type
FROM musicbrainz.relationships AS relationship
JOIN {source_table} AS source_entity ON source_entity.mbid = relationship.source_mbid
JOIN {target_table} AS target_entity ON target_entity.mbid = relationship.target_mbid
WHERE relationship.source_entity_type = '{source_type}'
  AND relationship.target_entity_type = '{target_type}'
""",  # noqa: S608 -- composed of module constants only
                )
            )
    return views


def _collection_views() -> list[tuple[str, str]]:
    """Return the account, catalog-item, and personal-collection graph relations.

    `user_collections` and `user_wantlists` hold the raw Discogs release id as a
    BIGINT and carry no foreign key to `releases`, so both edge views cast it to
    text and inner-join the catalog. That cast is the join the whole graph turns
    on: `releases.data_id` is the Discogs id as a string.

    `graph.app_user` is named for the vertex label ADR 0012 records for the Neo4j
    `:User` node; `user` itself is reserved. It deliberately omits `email` and
    every credential column. The `:User` node carries only an id, and a graph
    relation is the wrong surface on which to widen personal data.
    """
    return [
        _view(
            "app_user",
            """
SELECT users.id         AS user_id,
       users.is_active  AS is_active,
       users.is_admin   AS is_admin,
       users.created_at AS created_at,
       users.updated_at AS updated_at
FROM public.users AS users
""",
        ),
        # A currently superseded item is a tombstone, not a live entity (ADR 0009,
        # 2026-09-25 amendment), so this vertex never exposes one; the merge
        # re-points `owned_copies` to the survivor, so an `owns` edge never names
        # one either. A reverted supersession has a `valid_to`, and the item
        # reappears.
        _view(
            "catalog_item",
            """
SELECT catalog_items.id         AS item_id,
       catalog_items.kind       AS kind,
       catalog_items.created_at AS created_at
FROM public.catalog_items AS catalog_items
WHERE NOT EXISTS (
    SELECT 1
    FROM public.catalog_item_supersessions AS supersession
    WHERE supersession.superseded_id = catalog_items.id
      AND supersession.valid_to IS NULL
)
""",
        ),
        _view(
            "collected",
            """
SELECT collection.id          AS collection_id,
       collection.user_id     AS user_id,
       releases.data_id::text AS release_id,
       collection.instance_id AS instance_id,
       collection.folder_id   AS folder_id,
       collection.condition   AS condition,
       collection.rating      AS rating,
       collection.date_added  AS date_added
FROM public.user_collections AS collection
JOIN public.releases AS releases ON releases.data_id = collection.release_id::text
""",
        ),
        _view(
            "wants",
            """
SELECT wantlist.id         AS wantlist_id,
       wantlist.user_id    AS user_id,
       releases.data_id::text AS release_id,
       wantlist.rating     AS rating,
       wantlist.date_added AS date_added
FROM public.user_wantlists AS wantlist
JOIN public.releases AS releases ON releases.data_id = wantlist.release_id::text
""",
        ),
        # `owned_copies` is foreign-keyed to both endpoints, so no join is needed
        # to prove the edge resolves.
        _view(
            "owns",
            """
SELECT owned_copies.id                AS owned_copy_id,
       owned_copies.user_id           AS user_id,
       owned_copies.item_id           AS item_id,
       owned_copies.artifact_id       AS artifact_id,
       owned_copies.collection_row_id AS collection_row_id,
       owned_copies.acquired_at       AS acquired_at
FROM public.owned_copies AS owned_copies
""",
        ),
    ]
