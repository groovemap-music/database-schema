"""The path traversal surface and the per-vertex degree that orders its expansion."""

from __future__ import annotations


# ── The traversal surface's per-vertex degree ────────────────────────────────
# `graph.vertex_degree` is one `bigint` per vertex of the path traversal
# surface, and it exists to decide EXPANSION ORDER — which side of a
# bidirectional search to expand next, and which vertex of that side's frontier
# to expand first. It is not an access path and it changes no answer.
#
# The procedural pathfinder spike measured it. Expanding the smaller-degree
# frontier first removed the distance-5 variance outright, 1,774 ms to 334 ms,
# while returning the same paths; it does not help distance 6 and made it
# slightly worse, so this is a variance reducer and must not be sold as a fix.
# What makes it worth building anyway is the price: one bigint per vertex is
# 97 MB at catalog scale, against the 1,649 MB the earlier spike
# The variable-length paths spike priced for a dense adjacency copy that bought 1.3x.
# `docs/spikes/gm-database-schema-gkt.1/sql/degree.sql` is the prototype and
# this is the same relation, keyed the same way.
#
# **`kind` is a single-character discriminator, not a prefix on the key.** The
# pathfinder's node identity is the pair `(kind, key)`, because an equality on a
# concatenated token — `'a:' || artist_id` — cannot use the text indexes the
# edge tables carry, so every frontier step would degrade to a scan. `"char"` is
# PostgreSQL's one-byte internal type: the whole point of a 97 MB relation is
# that a vertex costs a byte and a bigint rather than a row of text.
#
# **It is storage-only, like `graph.artist_member_of`.** It binds no
# property-graph label. There is no Neo4j node property it corresponds to,
# nothing in `graph.catalog` would read it, and a label over it would publish a
# second identity for every vertex the graph already binds under its own label.
_VERTEX_KIND_NAMES: dict[str, str] = {
    "a": "artist",
    "g": "genre",
    "l": "label",
    "m": "master",
    "r": "release",
    "s": "style",
}

# The ten relations the spike's pathfinder traverses, each as (relation, source
# kind, source column, target kind, target column). Eight are the Discogs
# relations `docs/spikes/gm-database-schema-9c8.1/materialize.sql` builds both
# directions of; the other two are the artist-to-artist pair, `alias_of` and the
# cross-provenance MEMBER_OF union.
#
# This list is exactly `pf.edge` in
# `docs/spikes/gm-database-schema-gkt.1/sql/edges.sql`, which is exactly the six
# relationship types `_PATH_REL_TYPES` names in `catalog-api` — BY, ON, IS,
# ALIAS_OF, MEMBER_OF, DERIVED_FROM. `part_of`, `sublabel_of`, `same_as`,
# `credited_on`, `credited_to`, and `issued_on` are deliberately absent: a path
# query does not traverse them, so an endpoint of one is not a neighbour the
# expansion would ever have to visit and counting it would misorder the
# frontier rather than describe it.
_PATH_RELATIONS: tuple[tuple[str, str, str, str, str], ...] = (
    ("by_artist", "r", "release_id", "a", "artist_id"),
    ("master_by_artist", "m", "master_id", "a", "artist_id"),
    ("on_label", "r", "release_id", "l", "label_id"),
    ("in_genre", "r", "release_id", "g", "genre_name"),
    ("in_style", "r", "release_id", "s", "style_name"),
    ("master_in_genre", "m", "master_id", "g", "genre_name"),
    ("master_in_style", "m", "master_id", "s", "style_name"),
    ("derived_from", "r", "release_id", "m", "master_id"),
    ("alias_of", "a", "alias_artist_id", "a", "artist_id"),
    ("artist_member_of", "a", "member_artist_id", "a", "group_artist_id"),
)

# Every vertex kind that can carry an edge, in the order the refresh reports
# them. Read out of the relation list rather than restated, so a relation added
# with a new kind reports without anything else moving.
_VERTEX_KINDS: tuple[str, ...] = tuple(sorted({kind for _relation, source, _sc, target, _tc in _PATH_RELATIONS for kind in (source, target)}))


def _vertex_degree_endpoints() -> list[tuple[str, str, str]]:
    """Return every (kind, column, relation) endpoint the degree sums, both directions."""
    return [
        (kind, column, relation)
        for relation, source_kind, source_column, target_kind, target_column in _PATH_RELATIONS
        for kind, column in ((source_kind, source_column), (target_kind, target_column))
    ]


def _vertex_degree_body() -> str:
    """Return the body summing both directions of the ten path relations.

    Twenty branches over ten relations, each relation once per direction, so a
    row of an edge table contributes one to each of its two endpoints and the
    result is the undirected degree. It is the spike's
    `SELECT src_kind, src_key, count(*) FROM pf.edge GROUP BY 1, 2` over a view
    that already listed both directions, written out here because this schema
    has no such view and does not want one.

    Only vertices that carry an edge get a row. A genre nothing is filed under
    has no row rather than a zero, which is what keeps the relation the size of
    the traversal surface rather than the size of the catalog; a lookup that
    misses reads as degree zero, which is what it is.

    **A membership both provenances assert counts twice**, because
    `graph.artist_member_of` carries `source` in its key and really does return
    two rows for it. The number is therefore the rows an expansion of that
    vertex will scan, which is the quantity the ordering decision is comparing;
    counting the distinct neighbour instead would understate the work by exactly
    the rows the scan still has to read. The spike's prototype counts it twice
    for the same reason — its `pf.edge` unions `path.member_of` and
    `path.mb_member_of` with `UNION ALL` — so this relation reproduces the
    measurement rather than a variant of it. The cost of the choice is that a
    dual-provenance artist looks marginally busier than it is, which can only
    make the search expand the other side first; no answer moves.
    """
    endpoints = _vertex_degree_endpoints()
    width = max(len(column) for _kind, column, _relation in endpoints)
    (first_kind, first_column, first_relation), rest = endpoints[0], endpoints[1:]
    branches = [f"""    SELECT '{first_kind}'::"char" AS kind, {first_column:<{width}} AS key FROM graph.{first_relation}"""]  # noqa: S608 -- composed of module constants only
    branches.extend(
        f"""    UNION ALL SELECT '{kind}'::"char", {column:<{width}}       FROM graph.{relation}"""  # noqa: S608 -- composed of module constants only
        for kind, column, relation in rest
    )
    rendered = "\n".join(branches)
    return f"""
SELECT endpoint.kind AS kind,
       endpoint.key  AS key,
       count(*)      AS degree
FROM (
{rendered}
) AS endpoint
GROUP BY endpoint.kind, endpoint.key
"""  # noqa: S608 -- composed of module constants only
