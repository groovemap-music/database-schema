"""The ordered statement list of the `graph` schema."""

from __future__ import annotations

from groovemap_schema.pg.graph_bootstrap import _bootstrap_fill_function, _refresh_artist_member_of_function, _refresh_vertex_degree_function
from groovemap_schema.pg.graph_paths import _explore_traversal_function, _find_shortest_path_function
from groovemap_schema.pg.graph_tables import _graph_relation_statements
from groovemap_schema.pg.graph_views import (
    _GRAPH_SCHEMA_STATEMENT,
    _PG_TRGM_STATEMENT,
    _collection_views,
    _discogs_edge_views,
    _discogs_vertex_views,
    _musicbrainz_edge_views,
    _musicbrainz_vertex_views,
)
from groovemap_schema.pg.graph_vocabulary import (
    _counter_views,
    _credit_key_function,
    _credit_role_category_function,
    _credit_views,
    _mb_relationship_type_function,
    _medium_label_function,
    _strip_person_name_function,
    _text_key_function,
)


def _build_graph_statements() -> list[tuple[str, str]]:
    """Return the ordered graph-schema statements: schema, functions, tables, views.

    The order is load-bearing four times over. The rendered vocabulary
    functions precede everything, because `graph.credited_on` generates a column
    with one of them and four views call the others, and `graph.text_key` and
    `graph.credit_key` precede the unique indexes that call them. The tables precede the
    views, because `part_of`, `in_family`, and `release_degree` now read tables
    rather than documents. Every migration that frees a name precedes the
    relation that takes it, which is what `_graph_relation_statements` returns. And
    the two writing functions come last, after every relation they write or read
    — `graph.refresh_artist_member_of` reads two MusicBrainz views,
    `graph.refresh_vertex_degree` reads the ten path relations including the
    union that function writes, and `graph.bootstrap_fill` reads all of it — a plpgsql body resolves its names at
    first call rather than at creation, so the position is a statement about what
    each function means rather than a requirement, and it is kept honest by a
    test.
    """
    return [
        _GRAPH_SCHEMA_STATEMENT,
        _PG_TRGM_STATEMENT,
        # The rendered vocabulary functions precede the relations that call them.
        ("graph.credit_role_category function", _credit_role_category_function()),
        ("graph.text_key function", _text_key_function()),
        ("graph.credit_key function", _credit_key_function()),
        ("graph.strip_person_name function", _strip_person_name_function()),
        ("graph.medium_label function", _medium_label_function()),
        ("graph.mb_relationship_type function", _mb_relationship_type_function()),
        *_graph_relation_statements(),
        *_discogs_vertex_views(),
        *_discogs_edge_views(),
        *_musicbrainz_vertex_views(),
        *_musicbrainz_edge_views(),
        *_collection_views(),
        *_credit_views(),
        *_counter_views(),
        # All three of these read the relations above rather than being read by
        # one, so they come after all of them: the union's body reads two
        # MusicBrainz views, the degree's reads ten relations including that
        # union, and the fill writes every table and reads `graph.part_of`.
        ("graph.refresh_artist_member_of function", _refresh_artist_member_of_function()),
        ("graph.refresh_vertex_degree function", _refresh_vertex_degree_function()),
        # The one declared object that READS the traversal surface rather than
        # writing it, and the only one that reads `graph.vertex_degree` at all.
        # It comes after the two refreshes because it reads what they write —
        # the MEMBER_OF union is one of the ten relations it walks and the
        # degree is what orders the walk — and before the fill, which is last
        # because it writes every table in the schema.
        ("graph.find_shortest_path function", _find_shortest_path_function()),
        ("graph.explore_traversal function", _explore_traversal_function()),
        ("graph.bootstrap_fill function", _bootstrap_fill_function()),
    ]


_GRAPH_STATEMENTS: list[tuple[str, str]] = _build_graph_statements()


# SQL/PGQ support was removed after PostgreSQL 19 reverted the feature.
# The ordinary graph relations above remain the supported relational contract.
