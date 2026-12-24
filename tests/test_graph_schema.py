"""Tests for the `graph` schema of vertex and edge views."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import ClassVar

from common.credit_roles import ROLE_CATEGORIES, categorize_role
from common.media import medium_ids, medium_label

from groovemap_schema.postgres import (
    _COMBINED_KEY_RELATIONS,
    _COUNTER_BOOTSTRAP,
    _DERIVED_EDGE_BOOTSTRAP,
    _EDGE_TABLES,
    _FREE_TEXT_KEYS,
    _GRAPH_STATEMENTS,
    _IDENTITY_LEDGER_STATEMENTS,
    _PATH_RELATIONS,
    _PATH_RELATIONSHIP_TYPES,
    _REVOKE_DEFINER_EXECUTE_STATEMENT,
    _SCHEMA_VERSION_STATEMENT,
    _TEXT_KEY_RETYPES,
    _UNREAD_INDEX_DROPS,
    _VERTEX_KIND_NAMES,
    _VERTEX_KINDS,
    EXPLORE_DEFAULT_HOPS,
    EXPLORE_DEFAULT_ROW_LIMIT,
    EXPLORE_MAX_HOPS,
    EXPLORE_MIN_HOPS,
    MUSICBRAINZ_RELATIONSHIP_TYPES,
    PATH_DEFAULT_DEPTH,
    PATH_MAX_DEPTH,
    PATH_MIN_DEPTH,
    PATH_SEEN_RELATION,
    _first_year_by_tag,
    _path_neighbour_branches,
    _role_category_branches,
    _schema_statements,
    graph_bootstrap_statements,
    phase0_comparison_statements,
)


GRAPH_STATEMENTS = dict(_GRAPH_STATEMENTS)

# The relations spike gm-database-schema-9c8.1 turned into loader-written
# tables. Everything else in the schema is still a view.
MATERIALIZED_VERTICES = ("genre", "style", "person", "media_family", "medium", "company")
MATERIALIZED_EDGES = tuple(relation for relation, _columns, _reverse, _extras in _EDGE_TABLES)

# The relations derived from other relations rather than from a document.
# Neither ever published a view, so neither has a phase 0 body or a migration.
DERIVED_TABLES = ("artist_member_of",)

# Table 3 relations, which replace node properties rather than a phase 0 view.
COUNTER_TABLES = (
    "genre_stats",
    "style_stats",
    "label_stats",
    "artist_degree",
    "release_degree_base",
    # Not a Table 3 relation and not a node property at all: the per-vertex
    # degree that orders frontier expansion. It is grouped with the counters
    # because it is refreshed with them, on the same latch, from the same edge
    # tables, and therefore has to fill after every one of them.
    "vertex_degree",
    "artist_genre",
    "label_genre",
)

MATERIALIZED = frozenset((*MATERIALIZED_VERTICES, *MATERIALIZED_EDGES, *DERIVED_TABLES, *COUNTER_TABLES))

# The relations that were never a view, and so have no retained phase 0 body
# and no guarded migration freeing their name.
NEVER_A_VIEW = frozenset((*DERIVED_TABLES, *COUNTER_TABLES))

# The phase 0 view bodies, retained so the projection rules stay under test
# after the relation that published them became a table.
PHASE0_STATEMENTS = dict(phase0_comparison_statements("graph_phase0"))

# Every vertex view, with the column that keys it. This is the contract the
# relational graph contract and catalog-api read against, so it is spelled out
# here rather than derived from the statements it is meant to police.
VERTEX_KEYS = {
    "artist": ("artist_id",),
    "label": ("label_id",),
    "master": ("master_id",),
    "release": ("release_id",),
    "genre": ("name",),
    "style": ("name",),
    "mb_artist": ("mbid",),
    "mb_label": ("mbid",),
    "mb_release": ("mbid",),
    "mb_release_group": ("mbid",),
    "app_user": ("user_id",),
    "catalog_item": ("item_id",),
    "person": ("name",),
    "company": ("company_id",),
    "medium": ("medium_id",),
    "media_family": ("name",),
    # Neo4j carries release degree on `:Release`, but its live half is two
    # lateral counts no unique key makes removable, so it is the one counter
    # that stays a label of its own rather than a property of the label it
    # describes. The other four are properties of `genre`, `style`, `label`,
    # and `artist`; see `COUNTER_PROPERTIES`.
    "release_degree": ("release_id",),
}

# The relation each counter-bearing label binds, and the counter properties it
# has to publish. This is the parity claim: `graphinator` writes these onto the
# Neo4j node of the same name, so a ported Cypher query reads them off the same
# label rather than off a second one it would have to learn.
COUNTER_PROPERTIES = {
    "genre": ("genre_vertex", ("release_count", "artist_count", "label_count", "style_count", "first_year")),
    "style": ("style_vertex", ("release_count", "artist_count", "label_count", "genre_count", "first_year")),
    "label": ("label_vertex", ("release_count", "artist_count", "genre_count")),
    "artist": ("artist_vertex", ("degree",)),
}

# The relations that hold rows or counters but bind no label of their own,
# because the label that describes them binds a projection joining the two.
STORAGE_ONLY = frozenset(
    {
        # The cross-provenance MEMBER_OF union binds no label of its own for a
        # different reason: Neo4j has no relationship type it corresponds to, and
        # a second artist-to-artist edge label overlapping `member_of` would
        # double-count every Discogs membership a pattern matching both saw.
        "artist_member_of",
        # The per-vertex degree binds none for a third reason: it is an ordering
        # heuristic for the path functions, not a property of any Neo4j node, and
        # a label over it would publish a second identity for every vertex the
        # graph already binds under its own label.
        "vertex_degree",
        "genre",
        "style",
        "artist",
        "label",
        "genre_stats",
        "style_stats",
        "label_stats",
        "artist_degree",
        "release_degree_base",
    }
)

# Every edge view, with its key column set and the (source, target) columns that
# join to the vertex views above.
EDGE_KEYS = {
    "by_artist": (("release_id", "artist_id"), "release_id", "artist_id"),
    "on_label": (("release_id", "label_id"), "release_id", "label_id"),
    "derived_from": (("release_id", "master_id"), "release_id", "master_id"),
    "in_genre": (("release_id", "genre_name"), "release_id", "genre_name"),
    "in_style": (("release_id", "style_name"), "release_id", "style_name"),
    "master_by_artist": (("master_id", "artist_id"), "master_id", "artist_id"),
    "master_in_genre": (("master_id", "genre_name"), "master_id", "genre_name"),
    "master_in_style": (("master_id", "style_name"), "master_id", "style_name"),
    "part_of": (("style_name", "genre_name"), "style_name", "genre_name"),
    "member_of": (("member_artist_id", "group_artist_id"), "member_artist_id", "group_artist_id"),
    "alias_of": (("alias_artist_id", "artist_id"), "alias_artist_id", "artist_id"),
    "sublabel_of": (("sublabel_id", "parent_label_id"), "sublabel_id", "parent_label_id"),
    "collected": (("collection_id",), "user_id", "release_id"),
    "wants": (("wantlist_id",), "user_id", "release_id"),
    "owns": (("owned_copy_id",), "user_id", "item_id"),
    "credited_on": (("person_name", "release_id", "role"), "person_name", "release_id"),
    "same_as": (("person_name", "artist_id"), "person_name", "artist_id"),
    "track_credited_on": (
        ("person_name", "release_id", "track_ordinal", "sub_track_ordinal", "role"),
        "person_name",
        "release_id",
    ),
    "track_by_artist": (("release_id", "track_ordinal", "sub_track_ordinal", "artist_id"), "release_id", "artist_id"),
    "credited_to": (("release_id", "company_id", "role", "source"), "release_id", "company_id"),
    "issued_on": (("release_id", "source", "medium_id"), "release_id", "medium_id"),
    "in_family": (("medium_id", "family_name"), "medium_id", "family_name"),
    "artist_genre": (("artist_id", "genre_name"), "artist_id", "genre_name"),
    "label_genre": (("label_id", "genre_name"), "label_id", "genre_name"),
}

# The functions rendered from the runtime's shared vocabularies. Every one is
# called from a relation body, so all three have to precede the relations.
VOCABULARY_FUNCTIONS = {"credit_role_category", "medium_label", "mb_relationship_type"}

# `graph.bootstrap_fill` is the fourth and is not one of them: nothing calls it,
# it reads and writes the relations rather than being read by one, and it is the
# only thing the schema declares that writes a graph row.
#
# `graph.find_shortest_path` is the fifth, and the only one that READS the
# traversal surface rather than writing it: the one Cypher call this schema
# cannot express as a view, ported from spike gm-database-schema-gkt.1.
EXPECTED_FUNCTIONS = VOCABULARY_FUNCTIONS | {
    "bootstrap_fill",
    "refresh_artist_member_of",
    "refresh_vertex_degree",
    "find_shortest_path",
    "explore_traversal",
    "text_key",
    "credit_key",
    "strip_person_name",
}

MUSICBRAINZ_PAIRS = [
    (source, target) for source in ("artist", "label", "release", "release_group") for target in ("artist", "label", "release", "release_group")
]

# Reserved in SQL:2016 or in PostgreSQL, and therefore unusable as a bare
# relation name or as a future property-graph label.
RESERVED_WORDS = frozenset(
    {
        "all",
        "and",
        "any",
        "as",
        "between",
        "both",
        "case",
        "cast",
        "check",
        "column",
        "constraint",
        "create",
        "current_user",
        "default",
        "desc",
        "distinct",
        "do",
        "else",
        "end",
        "except",
        "false",
        "for",
        "from",
        "grant",
        "group",
        "having",
        "in",
        "initially",
        "intersect",
        "into",
        "is",
        "like",
        "limit",
        "not",
        "null",
        "offset",
        "on",
        "only",
        "or",
        "order",
        "primary",
        "references",
        "returning",
        "select",
        "session_user",
        "some",
        "symmetric",
        "table",
        "then",
        "to",
        "trailing",
        "true",
        "union",
        "unique",
        "user",
        "using",
        "when",
        "where",
        "window",
        "with",
    }
)


def view_names() -> set[str]:
    """Return every relation the graph schema declares, whatever its shape."""
    return {name.removeprefix("graph.").rsplit(" ", 1)[0] for name in GRAPH_STATEMENTS if name.endswith((" view", " table"))}


def table_names() -> set[str]:
    """Return every relation the graph schema declares as a table."""
    return {name.removeprefix("graph.").removesuffix(" table") for name in GRAPH_STATEMENTS if name.endswith(" table")}


def function_names() -> set[str]:
    """Return every function name the graph schema declares."""
    return {name.removeprefix("graph.").removesuffix(" function") for name in GRAPH_STATEMENTS if name.endswith(" function")}


def statement_for(relation: str) -> str:
    """Return the SQL that defines one relation's projection.

    For a relation that is still a view this is its shipped body. For one that
    is now a loader-written table it is the retained phase 0 body, which is the
    definition the bootstrap fills the table from and therefore still the
    statement of what a row in it means. Keeping one accessor is what lets the
    projection-rule tests below go on testing the rule rather than the shape.
    """
    if relation in MATERIALIZED:
        return PHASE0_STATEMENTS[f"graph_phase0.{relation} view"]
    return GRAPH_STATEMENTS[f"graph.{relation} view"]


def ddl_for(relation: str) -> str:
    """Return the CREATE TABLE statement for one loader-written relation."""
    return GRAPH_STATEMENTS[f"graph.{relation} table"]


def index_statements_for(relation: str) -> list[str]:
    """Return every index statement declared against one graph relation."""
    return [statement for name, statement in _GRAPH_STATEMENTS if name.endswith(" index") and f"ON graph.{relation} " in statement]


def projection_statements() -> list[tuple[str, str]]:
    """Return every statement whose body projects a catalog table."""
    return [*_GRAPH_STATEMENTS, *phase0_comparison_statements("graph_phase0")]


class TestGraphSchemaStatement:
    """The schema itself is created once, first, and is never dropped."""

    def test_schema_statement_is_idempotent(self) -> None:
        assert GRAPH_STATEMENTS["graph schema"] == "CREATE SCHEMA IF NOT EXISTS graph"

    def test_schema_is_the_first_graph_statement(self) -> None:
        assert _GRAPH_STATEMENTS[0][0] == "graph schema"

    def test_graph_statements_run_after_every_table(self) -> None:
        """A view can only be created once the table it reads exists.

        Only the Identity Ledger's statements follow them, because its views
        read `graph.derived_from`, then the version table, which nothing reads.
        """
        names = [name for name, _statement in _schema_statements()]
        graph_names = [name for name, _statement in _GRAPH_STATEMENTS]
        ledger_names = [name for name, _statement in _IDENTITY_LEDGER_STATEMENTS]
        tail = [*graph_names, *ledger_names, _SCHEMA_VERSION_STATEMENT[0], _REVOKE_DEFINER_EXECUTE_STATEMENT[0]]
        # The EXECUTE sweep is last.
        assert names[-len(tail) :] == tail

    def test_only_a_guarded_migration_drops_anything(self) -> None:
        """A relation is dropped only by the statement replacing it, and only if it is still there."""
        for name, statement in _GRAPH_STATEMENTS:
            if "DROP" not in statement.upper():
                continue
            if name.endswith(" retirement"):
                assert statement == f"DROP INDEX IF EXISTS {name.removesuffix(' retirement')}", name  # an unread index, guarded
                continue
            assert name.endswith(" migration"), f"{name} contains a DROP"
            if name.endswith((" free-text key migration", " two-hash key migration", " key-order migration")):
                continue  # `test_a_free_text_key_migration_...` and its sibling hold these to their own guards.
            relation = name.removeprefix("graph.").rsplit(" ", 2)[0]
            assert f"DROP VIEW graph.{relation} CASCADE;" in statement, name
            assert ("IF EXISTS (" in statement and "relkind = 'v'" in statement) or "data_type <> 'text'" in statement, name

    def test_every_migration_is_guarded_and_names_one_relation(self) -> None:
        migrations = [name for name, _statement in _GRAPH_STATEMENTS if name.endswith(" migration")]
        expected = {f"graph.{relation} view-to-table migration" for relation in MATERIALIZED - NEVER_A_VIEW}
        expected |= {f"graph.{relation} key-type migration" for relation, _column in _TEXT_KEY_RETYPES}
        expected |= {f"graph.{relation} free-text key migration" for relation in _FREE_TEXT_KEYS}
        expected |= {f"graph.{relation} two-hash key migration" for relation in _COMBINED_KEY_RELATIONS}
        expected.add("graph.issued_on key-order migration")
        assert set(migrations) == expected
        assert len(migrations) == len(expected)

    def test_a_counter_relation_never_replaces_a_view(self) -> None:
        """Table 3 and the derived relations are new; none was ever a view."""
        names = {name for name, _statement in _GRAPH_STATEMENTS}
        for relation in NEVER_A_VIEW:
            assert f"graph.{relation} view-to-table migration" not in names

    def test_every_migration_precedes_the_relation_it_frees(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        last_migration = max(index for index, name in enumerate(names) if name.endswith(" migration") and "key-order" not in name)
        for relation in MATERIALIZED_VERTICES:
            assert names.index(f"graph.{relation} table") > last_migration

    def test_every_table_uses_if_not_exists(self) -> None:
        for relation in table_names():
            assert ddl_for(relation).startswith(f"CREATE TABLE IF NOT EXISTS graph.{relation} (")

    def test_every_index_uses_if_not_exists(self) -> None:
        for name, statement in _GRAPH_STATEMENTS:
            if name.endswith(" index"):
                assert "INDEX IF NOT EXISTS" in statement, name

    def test_the_tables_precede_the_views_that_read_them(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        last_table = max(index for index, name in enumerate(names) if name.endswith(" table"))
        for view in ("part_of", "in_family", "release_degree"):
            assert names.index(f"graph.{view} view") > last_table

    def test_every_view_uses_create_or_replace(self) -> None:
        for name, statement in _GRAPH_STATEMENTS:
            if not name.endswith(" view"):
                continue
            view = name.removeprefix("graph.").removesuffix(" view")
            assert statement.startswith(f"CREATE OR REPLACE VIEW graph.{view} AS\n")

    def test_every_function_uses_create_or_replace(self) -> None:
        for name, statement in _GRAPH_STATEMENTS:
            if not name.endswith(" function"):
                continue
            function = name.removeprefix("graph.").removesuffix(" function")
            assert f"CREATE OR REPLACE FUNCTION graph.{function}(" in statement

    def test_functions_precede_the_relations_that_call_them(self) -> None:
        """`graph.credited_on` generates a column with one of them, so it is not only views."""
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        last_vocabulary = max(names.index(f"graph.{function} function") for function in VOCABULARY_FUNCTIONS)
        for relation in ("credited_on", "medium"):
            assert names.index(f"graph.{relation} table") > last_vocabulary
        assert names.index("graph.mb_rel_artist_artist view") > last_vocabulary

    def test_the_bootstrap_fill_is_declared_after_everything_it_touches(self) -> None:
        """Its counter bodies read the populated vertex and edge relations."""
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert names[-1] == "graph.bootstrap_fill function"

    def test_statement_names_are_unique(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert len(names) == len(set(names))


class TestRelationNames:
    """Names are the contract: they become property-graph labels verbatim."""

    def test_declared_relations_are_exactly_the_documented_set(self) -> None:
        expected = set(VERTEX_KEYS) | set(EDGE_KEYS) | {f"mb_rel_{source}_{target}" for source, target in MUSICBRAINZ_PAIRS}
        assert view_names() == expected | STORAGE_ONLY | {relation for relation, _columns in COUNTER_PROPERTIES.values()}

    def test_every_materialized_relation_is_a_table_and_nothing_else_is(self) -> None:
        assert table_names() == MATERIALIZED

    def test_the_relations_table_2_keeps_as_views_are_still_views(self) -> None:
        """Table 2 materializes an edge only where a caller pays for it."""
        for relation in ("part_of", "in_family", "sublabel_of", "collected", "wants", "owns"):
            assert f"graph.{relation} view" in GRAPH_STATEMENTS
            assert relation not in table_names()

    def test_no_relation_name_is_reserved(self) -> None:
        assert not (view_names() & RESERVED_WORDS)

    def test_no_relation_name_exceeds_the_identifier_limit(self) -> None:
        for name in view_names():
            assert len(name.encode()) <= 63, name

    def test_the_account_vertex_avoids_the_reserved_user_spelling(self) -> None:
        assert "user" not in view_names()
        assert "app_user" in view_names()


class TestVertexViews:
    """Every vertex view exposes the key column its edges join to."""

    def test_each_vertex_exposes_its_key_column(self) -> None:
        for view, keys in VERTEX_KEYS.items():
            if view in COUNTER_TABLES or view == "release_degree":
                continue
            statement = statement_for(view)
            for key in keys:
                assert f"AS {key}\n" in statement or f"AS {key}," in statement, f"{view} is missing {key}"

    def test_each_vertex_table_keys_on_its_documented_column(self) -> None:
        for relation in table_names():
            if relation not in VERTEX_KEYS:
                continue
            (key,) = VERTEX_KEYS[relation]
            if relation in _FREE_TEXT_KEYS:
                assert re.search(rf"^\s+{key}\s+text NOT NULL", ddl_for(relation), re.MULTILINE), relation
                assert f"graph.text_key({key})" in _FREE_TEXT_KEYS[relation].key, relation
                continue
            assert re.search(rf"^\s+{key}\s+text PRIMARY KEY", ddl_for(relation), re.MULTILINE), relation

    def test_every_counter_relation_carries_the_columns_table_3_lists(self) -> None:
        columns = {
            "genre_stats": ("name", "release_count", "artist_count", "label_count", "style_count", "first_year"),
            "style_stats": ("name", "release_count", "artist_count", "label_count", "genre_count", "first_year"),
            "label_stats": ("label_id", "release_count", "artist_count", "genre_count"),
            "artist_degree": ("artist_id", "degree"),
            "release_degree_base": ("release_id", "degree"),
            "vertex_degree": ("kind", "key", "degree"),
            "artist_genre": ("artist_id", "genre_name", "release_count"),
            "label_genre": ("label_id", "genre_name", "release_count"),
        }
        for relation, expected in columns.items():
            statement = ddl_for(relation)
            for column in expected:
                assert re.search(rf"^\s+{column}\s", statement, re.MULTILINE), f"{relation} is missing {column}"

    def test_the_counter_indexes_table_3_lists_exist(self) -> None:
        expected = {
            "genre_stats": "(first_year)",
            "style_stats": "(first_year)",
            "label_stats": "(release_count)",
            "artist_degree": "(degree DESC)",
        }
        for relation, columns in expected.items():
            assert any(statement.endswith(columns) for statement in index_statements_for(relation)), relation

    def test_release_degree_sums_a_loader_base_against_live_personal_counts(self) -> None:
        """The one relation split across two owners."""
        statement = statement_for("release_degree")
        assert "graph.release_degree_base" in statement
        assert "public.user_collections" in statement
        assert "public.user_wantlists" in statement
        assert "::bigint" in statement

    def test_release_degree_never_casts_a_non_numeric_catalog_id(self) -> None:
        """A cast that can raise would take the whole relation down on one bad row."""
        statement = statement_for("release_degree")
        assert "CASE WHEN base.release_id ~ '^[0-9]+$' THEN base.release_id::bigint END" in statement

    def test_the_genre_aggregates_are_keyed_on_the_pair_and_indexed_in_reverse(self) -> None:
        for relation, reverse in (("artist_genre", "(genre_name, artist_id)"), ("label_genre", "(genre_name, label_id)")):
            assert "PRIMARY KEY (" in ddl_for(relation), relation
            assert any(statement.endswith(reverse) for statement in index_statements_for(relation)), relation

    def test_autocomplete_relations_carry_a_guarded_trigram_index(self) -> None:
        """A view cannot carry an index at all, which is half of why these are tables."""
        for relation in ("genre", "style"):
            trigram = [statement for statement in index_statements_for(relation) if "gin_trgm_ops" in statement]
            assert len(trigram) == 1, relation
            assert "WHERE extname = 'pg_trgm'" in trigram[0], relation

    def test_the_person_trigram_index_is_retired_in_its_place(self) -> None:
        """Person autocomplete is a Neo4j read; the PostgreSQL read it was built for is gone (gm-database-schema-ntr5)."""
        assert not [statement for statement in index_statements_for("person") if "gin_trgm_ops" in statement]
        assert GRAPH_STATEMENTS["graph.person_name_trgm retirement"] == "DROP INDEX IF EXISTS graph.person_name_trgm"
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert names.index("graph.person_key index") < names.index("graph.person_name_trgm retirement") < names.index("graph.media_family table")

    def test_the_trigram_extension_is_created_before_the_indexes_that_need_it(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert names.index("pg_trgm extension") < names.index("graph.genre_name_trgm index")

    def test_the_company_table_does_not_recompute_the_producers_identity_rule(self) -> None:
        """SQL `lower` only approximates Python `casefold`; the loader owns the rule."""
        statement = ddl_for("company")
        assert "lower(" not in statement
        assert "regexp_replace" not in statement
        assert "company_id       text NOT NULL" in statement

    def test_discogs_vertices_publish_their_key_as_text(self) -> None:
        """A `character varying` vertex key has no equality operator in PostgreSQL 19 beta 3."""
        for view, column in (("artist", "artist_id"), ("label", "label_id"), ("master", "master_id"), ("release", "release_id")):
            statement = statement_for(view)
            assert re.search(rf"data_id::text\s+AS {column}\b", statement), view
            assert f"{view}_key" not in statement

    def test_no_relation_carries_an_appended_key_restatement(self) -> None:
        for name, statement in _GRAPH_STATEMENTS:
            for retired in ("artist_key", "label_key", "master_key", "release_key"):
                assert retired not in statement, f"{name} still carries {retired}"

    def test_the_discogs_vertices_expose_the_native_identity(self) -> None:
        """`gm_id` comes from the one table catalog-api's projection job reads."""
        for view, table in (("artist", "artists"), ("label", "labels"), ("master", "masters"), ("release", "releases")):
            statement = statement_for(view)
            assert "alias.native_id" in statement, view
            assert "AS gm_id" in statement, view
            assert "LEFT JOIN public.provider_aliases AS alias" in statement, view
            assert f"alias.external_id = {table}.data_id" in statement, view
            assert "alias.valid_to IS NULL" in statement, view

    def test_release_exposes_the_two_columns_the_graph_wrote_twice(self) -> None:
        statement = statement_for("release")
        assert "AS formats" in statement
        assert "data -> 'formats'" in statement
        assert "AS catalog_number" in statement
        assert "data -> 'labels' -> 0 ->> 'catno'" in statement

    def test_release_exposes_the_indexed_scalar_fields(self) -> None:
        statement = statement_for("release")
        for fragment in ("data ->> 'title'", "data ->> 'year'", "data ->> 'country'"):
            assert fragment in statement

    def test_release_and_master_expose_their_tag_arrays(self) -> None:
        for view in ("release", "master"):
            statement = statement_for(view)
            assert "AS genres" in statement
            assert "AS styles" in statement

    def test_release_exposes_the_canonical_media_families(self) -> None:
        assert "releases.media -> 'families'" in statement_for("release")

    def test_genre_and_style_span_releases_and_masters(self) -> None:
        for view in ("genre", "style"):
            statement = statement_for(view)
            assert "public.releases" in statement
            assert "public.masters" in statement
            assert statement.count("SELECT DISTINCT") == 1

    def test_account_view_exposes_no_personal_or_credential_column(self) -> None:
        statement = statement_for("app_user").lower()
        for column in ("email", "hashed_password", "totp_secret", "totp_recovery_codes"):
            assert column not in statement


class TestEdgeViews:
    """Every edge view exposes a stable key set and resolvable endpoints."""

    def test_each_edge_exposes_its_key_and_endpoint_columns(self) -> None:
        for view, (keys, source, target) in EDGE_KEYS.items():
            if view in COUNTER_TABLES:
                continue
            statement = statement_for(view)
            for column in {*keys, source, target}:
                assert f"AS {column}\n" in statement or f"AS {column}," in statement, f"{view} is missing {column}"

    def test_every_edge_table_keys_on_the_forward_pair(self) -> None:
        for relation, (keys, _source, _target) in EDGE_KEYS.items():
            if relation not in table_names():
                continue
            if relation in _FREE_TEXT_KEYS:
                # A free-text key column is hashed; every natural key column is still in it.
                for key in keys:
                    assert key in _FREE_TEXT_KEYS[relation].key, (relation, key)
                continue
            assert f"PRIMARY KEY ({', '.join(keys)})" in ddl_for(relation), relation

    def test_every_edge_table_indexes_the_reverse_pair(self) -> None:
        """A table indexed one way only is a sequential scan in the other.

        `credited_on` and `track_credited_on` are the two exceptions, by decision: no consumer
        reads them by person, and a hash index there costs more than it could serve.
        """
        for relation, _columns, reverse, _extras in _EDGE_TABLES:
            if relation in _FREE_TEXT_KEYS:
                assert reverse is None, relation
                indexes = index_statements_for(relation)
                assert any(statement.startswith(f"CREATE UNIQUE INDEX IF NOT EXISTS {relation}_key") for statement in indexes), relation
                assert any(" USING hash (" in statement for statement in indexes) == (_FREE_TEXT_KEYS[relation].lookup is not None), relation
                continue
            if reverse is None:  # `track_by_artist`: its reverse index is retired, and nothing may recreate it
                assert relation == "track_by_artist"
                assert not any("CREATE" in statement and f"{relation}_reverse" in statement for statement in index_statements_for(relation))
                continue
            assert f"CREATE INDEX IF NOT EXISTS {relation}_reverse ON graph.{relation} ({reverse})" in index_statements_for(relation), relation

    def test_every_edge_key_column_is_text(self) -> None:
        """Every declared column is `text` or `bigint`, whether `NOT NULL` or not.

        `track_credited_on`/`track_by_artist`'s `track_position` is the one
        nullable column across every edge table here -- descriptive, not part
        of the key -- so the check is on the type token itself rather than on
        the `NOT NULL` phrase every other column happens to carry too.
        """
        for relation, columns, _reverse, _extras in _EDGE_TABLES:
            for line in columns.strip().splitlines():
                stripped = line.strip()
                if stripped.startswith("PRIMARY KEY") or not stripped:
                    continue
                column_type = stripped.split()[1].rstrip(",")
                assert column_type in ("text", "bigint"), f"{relation}: {stripped}"

    def test_no_edge_table_declares_a_foreign_key(self) -> None:
        """A loader writes an edge before it has necessarily ingested the endpoint."""
        for relation in table_names():
            assert "REFERENCES" not in ddl_for(relation), relation

    def test_credited_on_generates_its_category_rather_than_trusting_the_writer(self) -> None:
        statement = ddl_for("credited_on")
        assert "role_category text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED" in statement
        assert any(statement.endswith("(role_category, release_id)") for statement in index_statements_for("credited_on"))

    def test_credited_on_pins_its_release_id_distinct_estimate_as_a_row_fraction(self) -> None:
        """A sampled `ANALYZE` under-counts clustered release ids 5x on lux, so the fraction is declared."""
        statements = [sql for name, sql in _GRAPH_STATEMENTS if name == "graph.credited_on.release_id n_distinct"]
        assert statements == ["ALTER TABLE graph.credited_on ALTER COLUMN release_id SET (n_distinct = -0.145)"]
        table = next(index for index, (name, _) in enumerate(_GRAPH_STATEMENTS) if name == "graph.credited_on table")
        pinned = next(index for index, (name, _) in enumerate(_GRAPH_STATEMENTS) if name == "graph.credited_on.release_id n_distinct")
        assert table < pinned

    def test_track_credited_on_pins_its_release_id_distinct_estimate_as_a_row_fraction(self) -> None:
        """Lux stored 561k release ids against about 6.8M (0.074 a row), so the fraction is declared."""
        name = "graph.track_credited_on.release_id n_distinct"
        statements = [sql for stmt_name, sql in _GRAPH_STATEMENTS if stmt_name == name]
        assert statements == ["ALTER TABLE graph.track_credited_on ALTER COLUMN release_id SET (n_distinct = -0.074)"]
        names = [stmt_name for stmt_name, _ in _GRAPH_STATEMENTS]
        assert names.index("graph.track_credited_on table") < names.index(name)

    def test_source_stays_in_the_key_of_both_provider_written_edges(self) -> None:
        """Two providers write the same edge and must not collide, as ADR 0011 has it."""
        for relation in ("credited_to", "issued_on"):
            statement = ddl_for(relation)
            assert "source        text NOT NULL" in statement or "source     text NOT NULL" in statement, relation
            key = _FREE_TEXT_KEYS[relation].key + ")" if relation in _FREE_TEXT_KEYS else statement
            assert "source" in key, relation
            assert any(candidate.endswith("(source)") for candidate in index_statements_for(relation)), relation

    def test_reference_edges_skip_elements_without_a_usable_id(self) -> None:
        """A falsy id and the Discogs `0` sentinel both drop the element."""
        for view in ("by_artist", "on_label", "master_by_artist", "member_of", "alias_of", "sublabel_of", "derived_from"):
            statement = statement_for(view)
            assert "NULLIF(btrim(" in statement
            assert "<> '0'" in statement

    def test_repeatable_arrays_are_deduplicated(self) -> None:
        """A release lists a label once per catalogue number; the key holds it once."""
        for view in ("by_artist", "on_label", "in_genre", "in_style", "master_by_artist", "master_in_genre", "master_in_style", "alias_of"):
            assert "SELECT DISTINCT" in statement_for(view)

    def test_two_sided_relations_are_unioned_rather_than_appended(self) -> None:
        """UNION, not UNION ALL: a reciprocal pair states the same edge twice."""
        for view in ("member_of", "sublabel_of"):
            statement = statement_for(view)
            assert "\nUNION\n" in statement
            assert "UNION ALL" not in statement

    def test_derived_from_needs_no_deduplication(self) -> None:
        """`master_id` is a scalar, so the unnest that would repeat it is absent."""
        assert "DISTINCT" not in statement_for("derived_from")

    def test_part_of_only_fires_on_a_single_genre_record(self) -> None:
        statement = statement_for("part_of")
        assert "jsonb_array_length" in statement
        assert ") = 1" in statement

    def test_part_of_reads_releases_and_masters(self) -> None:
        statement = statement_for("part_of")
        assert "public.releases" in statement
        assert "public.masters" in statement


class TestFreeTextKeys:
    """A key over text nothing bounds must not store that text in a btree."""

    # Discogs states these as free text: the credit name and role, and a company's
    # `name:` fallback identity. Every other text key is a numeric id or a closed
    # vocabulary, which is what docs/architecture/graph.md records for each.
    FREE_TEXT_COLUMNS: ClassVar[dict[str, tuple[str, ...]]] = {
        "person": ("name",),
        "company": ("company_id",),
        "credited_on": ("person_name", "role"),
        "same_as": ("person_name",),
        "track_credited_on": ("person_name", "role"),
        "credited_to": ("company_id",),
    }

    def test_every_free_text_relation_is_keyed_through_the_hash(self) -> None:
        assert set(_FREE_TEXT_KEYS) == set(self.FREE_TEXT_COLUMNS)
        for relation, columns in self.FREE_TEXT_COLUMNS.items():
            key = _FREE_TEXT_KEYS[relation].key
            if relation in _COMBINED_KEY_RELATIONS:
                assert "graph.credit_key(person_name, role)" in key, relation
                assert "graph.text_key" not in key, relation
                continue
            for column in columns:
                assert f"graph.text_key({column})" in key, (relation, column)

    def test_no_btree_over_a_free_text_relation_stores_the_raw_column(self) -> None:
        for relation, columns in self.FREE_TEXT_COLUMNS.items():
            assert "PRIMARY KEY" not in ddl_for(relation), relation
            for statement in index_statements_for(relation):
                if " USING hash (" in statement or "gin_trgm_ops" in statement:
                    continue
                definition = re.sub(r"graph\.credit_key\([^)]*\)", "hashed", statement.split(f"ON graph.{relation} ", 1)[1])
                definition = definition.replace("graph.text_key(", "hashed(")
                members = [member.strip() for member in definition.strip("()").split(",")]
                for column in columns:
                    assert column not in members, (relation, statement)

    def test_a_lookup_index_exists_only_where_a_consumer_reads_by_the_column(self) -> None:
        """`same_as` is read by `person_name`; nothing reads the others by their free-text column."""
        assert [relation for relation, entry in _FREE_TEXT_KEYS.items() if entry.lookup is not None] == ["same_as"]
        for relation, entry in _FREE_TEXT_KEYS.items():
            hash_indexes = [statement for statement in index_statements_for(relation) if " USING hash (" in statement]
            if entry.lookup is None:
                assert hash_indexes == [], relation
                continue
            column = entry.lookup
            assert hash_indexes == [f"CREATE INDEX IF NOT EXISTS {relation}_{column}_hash ON graph.{relation} USING hash ({column})"], relation

    def test_a_retired_lookup_keeps_its_place_as_a_guarded_drop(self) -> None:
        """gm-database-schema-ntr5: the index statement became the drop, in the same slot."""
        retired = {"person": "name", "company": "company_id", "credited_to": "company_id"}
        for relation, column in retired.items():
            name = f"graph.{relation}_{column}_hash"
            assert name in _UNREAD_INDEX_DROPS, relation
            assert GRAPH_STATEMENTS[f"{name} retirement"] == f"DROP INDEX IF EXISTS {name}", relation
            assert f"{name} index" not in GRAPH_STATEMENTS, relation
            names = [statement_name for statement_name, _statement in _GRAPH_STATEMENTS]
            assert names.index(f"graph.{relation}_key index") + 1 == names.index(f"{name} retirement"), relation
        assert "graph.same_as_person_name_hash" not in _UNREAD_INDEX_DROPS

    def test_not_null_restoration_is_declared_apart_from_the_lookup(self) -> None:
        """Each column that was NOT NULL only through the primary key gets it back, index or not."""
        restored = {relation: entry.not_null for relation, entry in _FREE_TEXT_KEYS.items() if entry.not_null is not None}
        assert restored == {"person": "name", "company": "company_id", "same_as": "person_name", "credited_to": "company_id"}

    def test_a_free_text_key_migration_is_atomic_and_guarded_on_the_primary_key(self) -> None:
        for relation, entry in _FREE_TEXT_KEYS.items():
            statement = GRAPH_STATEMENTS[f"graph.{relation} free-text key migration"]
            assert statement.startswith("DO $"), relation
            assert "constraint_row.contype = 'p'" in statement, relation
            built = statement.index(f"CREATE UNIQUE INDEX IF NOT EXISTS {relation}_key")
            dropped = statement.index("DROP CONSTRAINT")
            assert built < dropped, f"{relation} must never be without a uniqueness rule"
            if entry.not_null is None:
                assert "SET NOT NULL" not in statement, relation
            else:
                restored = statement.index(f"ALTER TABLE graph.{relation} ALTER COLUMN {entry.not_null} SET NOT NULL;")
                assert restored < dropped, relation
            # A lookup index is built only where one is declared: a retired lookup is never rebuilt.
            assert ("USING hash" in statement) == (entry.lookup is not None), relation
            for index in entry.stale:
                assert f"DROP INDEX IF EXISTS graph.{index};" in statement, relation

    def test_a_two_hash_key_migration_is_atomic_and_guarded_on_the_old_key(self) -> None:
        assert _COMBINED_KEY_RELATIONS == ("credited_on", "track_credited_on")
        for relation in _COMBINED_KEY_RELATIONS:
            statement = GRAPH_STATEMENTS[f"graph.{relation} two-hash key migration"]
            assert statement.startswith("DO $"), relation
            assert f"pg_get_indexdef(to_regclass('graph.{relation}_key')) LIKE '%text_key(role)%'" in statement, relation
            built = statement.index(f"CREATE UNIQUE INDEX {relation}_key_combined ON graph.{relation} ({_FREE_TEXT_KEYS[relation].key})")
            dropped = statement.index(f"DROP INDEX graph.{relation}_key;")
            renamed = statement.index(f"ALTER INDEX graph.{relation}_key_combined RENAME TO {relation}_key;")
            hash_dropped = statement.index(f"DROP INDEX IF EXISTS graph.{relation}_person_name_hash;")
            assert built < dropped < renamed < statement.index("END IF;") < hash_dropped, f"{relation} must never be without a uniqueness rule"

    def test_the_migrations_follow_the_function_their_indexes_call(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        function = names.index("graph.text_key function")
        combined = names.index("graph.credit_key function")
        assert function < combined
        for relation in _FREE_TEXT_KEYS:
            assert combined < names.index(f"graph.{relation} free-text key migration"), relation
            assert names.index(f"graph.{relation} free-text key migration") < names.index(f"graph.{relation} table"), relation
        for relation in _COMBINED_KEY_RELATIONS:
            migration = names.index(f"graph.{relation} two-hash key migration")
            assert names.index(f"graph.{relation} free-text key migration") < migration < names.index(f"graph.{relation} table"), relation

    def test_text_key_is_a_fixed_size_immutable_hash_of_the_whole_value(self) -> None:
        statement = GRAPH_STATEMENTS["graph.text_key function"]
        assert "sha256" in statement
        assert "convert_to(value, 'UTF8')" in statement
        assert "IMMUTABLE" in statement
        assert "PARALLEL SAFE" in statement
        assert "RETURNS NULL ON NULL INPUT" in statement
        assert "left(" not in statement and "substr" not in statement

    def test_credit_key_is_one_hash_that_keeps_the_two_values_apart(self) -> None:
        statement = GRAPH_STATEMENTS["graph.credit_key function"]
        assert "graph.text_key(pg_catalog.length(person_name)::text || ':' || person_name || role)" in statement
        assert statement.count("text_key(") == 1
        assert "IMMUTABLE" in statement
        assert "PARALLEL SAFE" in statement
        assert "RETURNS NULL ON NULL INPUT" in statement

    def test_writers_still_supply_the_same_columns(self) -> None:
        """No key adds a column, so a loader's INSERT and its mirror need no change."""
        for relation in self.FREE_TEXT_COLUMNS:
            assert "GENERATED ALWAYS AS (graph.text_key" not in ddl_for(relation), relation


class TestTrackCredits:
    """gm-database-schema-ug3v: track-level credits and performers.

    Neither relation has a Neo4j counterpart -- `graphinator` has never
    projected a track -- so these tests check the design against its own
    stated rules (mirrors `credited_on`/`by_artist`, resolves through
    `same_as`, keys on ordinal position, unwraps the raw xmltodict shape)
    rather than against a Cypher parity claim.
    """

    def test_track_credited_on_never_stores_an_artist_id(self) -> None:
        """Resolution is `person_name` + `graph.same_as`, exactly as `credited_on`."""
        statement = ddl_for("track_credited_on")
        assert "artist_id" not in statement
        assert "person_name" in statement and "role" in statement

    def test_track_by_artist_stores_the_artist_id_directly(self) -> None:
        """The `<artists>` shape is formal and id-bearing, like release-level `by_artist`."""
        statement = ddl_for("track_by_artist")
        assert "artist_id         text NOT NULL" in statement

    def test_tracks_are_keyed_on_ordinal_not_on_the_dumps_position_string(self) -> None:
        """A heading's empty `position`, or two entries sharing one, must not collide."""
        for relation in ("track_credited_on", "track_by_artist"):
            statement = ddl_for(relation)
            assert "track_ordinal     bigint NOT NULL" in statement
            assert "sub_track_ordinal bigint NOT NULL" in statement
            key = _FREE_TEXT_KEYS[relation].key if relation in _FREE_TEXT_KEYS else statement.split("PRIMARY KEY")[1]
            assert "track_ordinal" in key and "sub_track_ordinal" in key
            assert "track_position" not in key

    def test_track_position_is_a_plain_nullable_column(self) -> None:
        """Kept for display, not filtered on and not part of the key."""
        for relation in ("track_credited_on", "track_by_artist"):
            statement = ddl_for(relation)
            assert "track_position    text," in statement
            assert "track_position    text NOT NULL" not in statement

    def test_track_credited_on_generates_its_category_the_same_way_credited_on_does(self) -> None:
        statement = ddl_for("track_credited_on")
        assert "role_category     text GENERATED ALWAYS AS (graph.credit_role_category(role)) STORED" in statement
        assert any(
            candidate.endswith("(role_category, release_id, track_ordinal, sub_track_ordinal)")
            for candidate in index_statements_for("track_credited_on")
        )

    def test_reverse_indexes_lead_with_release_id_for_block_reads(self) -> None:
        """The pipeline walks release by release, unlike `credited_on`/`by_artist`'s own reverse."""
        assert (
            "CREATE UNIQUE INDEX IF NOT EXISTS track_credited_on_key ON graph.track_credited_on "
            "(release_id, track_ordinal, sub_track_ordinal, graph.credit_key(person_name, role))"
        ) in index_statements_for("track_credited_on")
        # `track_by_artist_reverse` (artist_id first) is retired: nothing walks the relation from the artist.
        assert not any("track_by_artist_reverse" in candidate and "CREATE" in candidate for candidate in index_statements_for("track_by_artist"))

    def test_track_sources_read_both_the_track_and_its_sub_tracks(self) -> None:
        """Each relation unions its track-level rows with its sub-track-level rows."""
        for relation in ("track_credited_on", "track_by_artist"):
            statement = statement_for(relation)
            assert "'tracklist'" in statement
            assert "'sub_tracks'" in statement
            assert "UNION ALL" in statement

    def test_track_sources_unwrap_the_raw_xmltodict_shape(self) -> None:
        """`tracklist` is never normalized, so a plain array guard would see nothing."""
        for relation in ("track_credited_on", "track_by_artist"):
            statement = statement_for(relation)
            assert "jsonb_typeof" in statement
            assert "jsonb_build_array" in statement
            assert "WITH ORDINALITY" in statement

    def test_same_as_is_extended_with_track_level_ids_not_replaced(self) -> None:
        """One key, `(person_name, artist_id)`: a track-level id converges on the same row.

        The top-level combination of the release-level and track-level sources is a
        `UNION` (deduplicating), while the track source's own internal combination of
        a track's row with its sub-tracks' rows is legitimately `UNION ALL` -- the two
        nesting depths are independent ordinal spaces, so nothing to deduplicate there.
        """
        statement = statement_for("same_as")
        assert "'extraartists'" in statement
        assert "'tracklist'" in statement
        assert "\nUNION\n" in statement


class TestJsonbGuards:
    """An unnest of an unchecked document never raises on a malformed record."""

    def test_every_unnest_is_guarded_by_a_type_check(self) -> None:
        """Either a CASE wraps the argument, or the subquery's own WHERE gates it."""
        for name, statement in _GRAPH_STATEMENTS:
            for match in re.finditer(r"jsonb_array_elements(?:_text)?\(", statement):
                head, tail = statement[: match.start()], statement[match.end() :]
                wrapped_in_case = tail.startswith("CASE WHEN jsonb_typeof(")
                gated_by_where = head.endswith("ARRAY(SELECT ") and ") WHERE jsonb_typeof(" in tail.split("\n", 1)[0]
                assert wrapped_in_case or gated_by_where, f"{name} unnests without a guard: {tail[:60]}"

    def test_array_projections_guard_inside_the_subquery(self) -> None:
        for view in ("release", "master", "mb_release"):
            statement = statement_for(view)
            assert "WHERE jsonb_typeof(" in statement


class TestMusicBrainzEdgeViews:
    """The polymorphic relationship table is split into typed, resolvable edges."""

    def test_one_view_exists_per_ordered_endpoint_pair(self) -> None:
        for source, target in MUSICBRAINZ_PAIRS:
            assert f"graph.mb_rel_{source}_{target} view" in GRAPH_STATEMENTS

    def test_each_view_filters_on_its_own_pair(self) -> None:
        spellings = {"artist": "artist", "label": "label", "release": "release", "release_group": "release-group"}
        for source, target in MUSICBRAINZ_PAIRS:
            statement = statement_for(f"mb_rel_{source}_{target}")
            assert f"relationship.source_entity_type = '{spellings[source]}'" in statement
            assert f"relationship.target_entity_type = '{spellings[target]}'" in statement

    def test_each_view_inner_joins_both_endpoint_tables(self) -> None:
        tables = {
            "artist": "musicbrainz.artists",
            "label": "musicbrainz.labels",
            "release": "musicbrainz.releases",
            "release_group": "musicbrainz.release_groups",
        }
        for source, target in MUSICBRAINZ_PAIRS:
            statement = statement_for(f"mb_rel_{source}_{target}")
            assert f"JOIN {tables[source]} AS source_entity ON source_entity.mbid = relationship.source_mbid" in statement
            assert f"JOIN {tables[target]} AS target_entity ON target_entity.mbid = relationship.target_mbid" in statement

    def test_each_view_exposes_the_relationship_properties(self) -> None:
        for source, target in MUSICBRAINZ_PAIRS:
            statement = statement_for(f"mb_rel_{source}_{target}")
            for column in ("relationship_id", "source_mbid", "target_mbid", "relationship_type", "begin_date", "end_date", "ended", "attributes"):
                assert f"AS {column}" in statement


# Copied from musicbrainz-graph-enricher's brainzgraphinator/_projections.py.
# Pinned entry by entry rather than compared against an import, because the
# enricher is a separate service this package does not depend on: a silent
# divergence has to fail here rather than be invisible until a ported query
# returns nothing.
ENRICHER_MAP = {
    "member of band": "MEMBER_OF",
    "collaboration": "COLLABORATED_WITH",
    "teacher": "TAUGHT",
    "tribute": "TRIBUTE_TO",
    "founder": "FOUNDED",
    "supporting musician": "SUPPORTED",
    "subgroup": "SUBGROUP_OF",
    "artist rename": "RENAMED_TO",
}


class TestMusicBrainzRelationshipMap:
    """The two stores disagree on the relationship vocabulary; the map closes it."""

    def test_the_map_is_the_enrichers_map_entry_for_entry(self) -> None:
        assert MUSICBRAINZ_RELATIONSHIP_TYPES == ENRICHER_MAP
        assert len(MUSICBRAINZ_RELATIONSHIP_TYPES) == 8

    def test_every_entry_is_rendered_into_the_function(self) -> None:
        statement = statement_for_function("mb_relationship_type")
        for raw, mapped in ENRICHER_MAP.items():
            assert f"WHEN '{raw}' THEN '{mapped}'" in statement, raw

    def test_the_rendered_case_has_no_fallback(self) -> None:
        """The enricher writes no edge for an unmapped string, so the answer is NULL."""
        statement = statement_for_function("mb_relationship_type")
        assert "ELSE" not in statement
        assert statement.count("WHEN ") == len(ENRICHER_MAP)

    def test_the_function_is_immutable_and_strict(self) -> None:
        statement = statement_for_function("mb_relationship_type")
        assert "IMMUTABLE" in statement
        assert "RETURNS NULL ON NULL INPUT" in statement

    def test_every_pair_view_publishes_the_mapped_name_and_the_raw_string(self) -> None:
        """One shared label needs one property set across all sixteen relations."""
        for source, target in MUSICBRAINZ_PAIRS:
            statement = statement_for(f"mb_rel_{source}_{target}")
            assert "graph.mb_relationship_type(relationship.relationship_type) AS relationship_type" in statement
            assert "relationship.relationship_type AS raw_relationship_type" in statement


class TestPhase0Comparison:
    """The retained definitions are a test fixture, never a shipped relation."""

    def test_the_initializer_never_creates_a_phase_0_relation(self) -> None:
        shipped = {name for name, _statement in _schema_statements()}
        for name, _statement in phase0_comparison_statements("graph_phase0"):
            assert name not in shipped, name
        for _name, statement in _schema_statements():
            assert "graph_phase0" not in str(statement)

    def test_one_retained_definition_per_materialized_relation(self) -> None:
        retained = {
            name.removeprefix("graph_phase0.").removesuffix(" view")
            for name, _statement in phase0_comparison_statements("graph_phase0")
            if name.endswith(" view")
        }
        assert retained == MATERIALIZED - NEVER_A_VIEW

    def test_the_bootstrap_fills_every_loader_written_table(self) -> None:
        filled = {name.removeprefix("graph.").removesuffix(" bootstrap") for name, _statement in graph_bootstrap_statements("graph_phase0")}
        assert filled == MATERIALIZED

    def test_the_bootstrap_never_overwrites_a_loader_written_row(self) -> None:
        for name, statement in graph_bootstrap_statements("graph_phase0"):
            assert statement.endswith("ON CONFLICT DO NOTHING"), name
            assert statement.startswith("INSERT INTO graph."), name

    def test_the_bootstrap_does_not_write_the_generated_category(self) -> None:
        statement = dict(graph_bootstrap_statements("graph_phase0"))["graph.credited_on bootstrap"]
        assert "role_category" not in statement

    def test_the_degree_relations_sum_edge_tables_rather_than_documents(self) -> None:
        bootstrap = dict(graph_bootstrap_statements("graph_phase0"))
        for relation in ("artist_degree", "release_degree_base"):
            statement = bootstrap[f"graph.{relation} bootstrap"]
            assert "jsonb" not in statement, relation
            assert "public.releases" not in statement, relation
            assert "graph.by_artist" in statement, relation

    def test_label_stats_release_count_does_not_fan_out_over_the_correlated_joins(self) -> None:
        """A label's release_count must be over its own distinct releases.

        The artist and genre subqueries join a label's releases to their other
        edges. Every aggregate stays DISTINCT on the entity it names, so a
        release with several artists and genres is counted once. The real-engine proof is
        `test_label_stats_release_count_does_not_fan_out_over_artists_and_genres`
        in `tests/integration/test_real_schema_idempotence.py`.
        """
        statement = _COUNTER_BOOTSTRAP["label_stats"]
        assert "count(DISTINCT on_label.release_id)" in statement
        assert "count(DISTINCT by_artist.artist_id)" in statement
        assert "count(DISTINCT in_genre.genre_name)" in statement

    def test_label_stats_drives_from_every_imported_label(self) -> None:
        """A label without a release still receives graphinator's explicit zero row."""
        statement = _COUNTER_BOOTSTRAP["label_stats"]
        assert "FROM graph.label AS label" in statement
        assert "WHERE on_label.label_id = label.label_id" in statement
        assert "GROUP BY on_label.label_id" not in statement

    def test_genre_and_style_counts_use_normalized_release_cooccurrence(self) -> None:
        """Counters mirror graphinator while `part_of` keeps its stricter taxonomy meaning."""
        genre = _COUNTER_BOOTSTRAP["genre_stats"]
        style = _COUNTER_BOOTSTRAP["style_stats"]
        assert "count(DISTINCT in_style.style_name)" in genre
        assert "JOIN graph.in_style AS in_style ON in_style.release_id = in_genre.release_id" in genre
        assert "count(DISTINCT in_genre.genre_name)" in style
        assert "JOIN graph.in_genre AS in_genre ON in_genre.release_id = in_style.release_id" in style
        assert "graph.part_of" not in genre + style

    def test_first_year_accepts_any_positive_decimal_year(self) -> None:
        """Neo4j tests `r.year > 0`; importer normalization owns plausibility bounds."""
        for relation in ("genre_stats", "style_stats"):
            statement = _COUNTER_BOOTSTRAP[relation]
            assert "btrim(release.year) ~ '^[0-9]+$'" in statement
            assert "btrim(release.year)::numeric > 0" in statement
            assert "^[0-9]{4}$" not in statement


class TestBootstrapFill:
    """The one shipped thing that writes a graph row, and what keeps it honest."""

    def test_it_is_declared_as_a_reporting_function(self) -> None:
        statement = statement_for_function("bootstrap_fill")
        assert statement.startswith("CREATE OR REPLACE FUNCTION graph.bootstrap_fill()\n")
        assert "RETURNS TABLE (relation text, row_count bigint)" in statement
        assert "LANGUAGE plpgsql" in statement

    def test_it_fills_every_loader_written_table_and_nothing_else(self) -> None:
        assert truncated_relations() == MATERIALIZED

    def test_every_relation_is_emptied_before_it_is_refilled(self) -> None:
        """An upsert converges upward only; a row the documents dropped has to go."""
        statement = statement_for_function("bootstrap_fill")
        for relation in MATERIALIZED:
            truncate = statement.index(f"TRUNCATE graph.{relation};")
            insert = statement.index(f"INSERT INTO graph.{relation} (")
            assert truncate < insert, relation
        assert "ON CONFLICT" not in statement

    def test_it_reports_one_row_per_relation(self) -> None:
        statement = statement_for_function("bootstrap_fill")
        assert statement.count("RETURN NEXT;") == len(MATERIALIZED)
        assert statement.count("RAISE NOTICE") == len(MATERIALIZED)
        for relation in MATERIALIZED:
            assert f"relation := 'graph.{relation}';" in statement, relation

    def test_the_vertex_tables_are_filled_before_the_edge_tables(self) -> None:
        """`part_of` and `in_family` inner-join them, so an early edge is silently absent."""
        statement = statement_for_function("bootstrap_fill")
        last_vertex = max(statement.index(f"TRUNCATE graph.{relation};") for relation in MATERIALIZED_VERTICES)
        first_edge = min(statement.index(f"TRUNCATE graph.{relation};") for relation in MATERIALIZED_EDGES)
        assert last_vertex < first_edge

    def test_the_counters_are_filled_after_every_edge_table(self) -> None:
        """Each one sums the edge tables, so an early counter converges on zero."""
        statement = statement_for_function("bootstrap_fill")
        last_edge = max(statement.index(f"TRUNCATE graph.{relation};") for relation in MATERIALIZED_EDGES)
        first_counter = min(statement.index(f"TRUNCATE graph.{relation};") for relation in COUNTER_TABLES)
        assert last_edge < first_counter

    def test_it_never_writes_the_generated_category(self) -> None:
        """Naming a generated column in an INSERT is an error, not an overwrite."""
        statement = statement_for_function("bootstrap_fill")
        assert "INSERT INTO graph.credited_on (person_name, release_id, role)\n" in statement

    def test_every_body_is_the_retained_phase_0_definition(self) -> None:
        """The fill and the parity comparison read one text, so they cannot drift."""
        rendered = " ".join(statement_for_function("bootstrap_fill").split())
        for relation in MATERIALIZED - NEVER_A_VIEW:
            body = " ".join(statement_for(relation).split())
            body = body.removeprefix(f"CREATE OR REPLACE VIEW graph_phase0.{relation} AS ")
            assert body in rendered, relation

    def test_the_counter_bodies_read_the_edge_tables_and_no_document(self) -> None:
        statement = statement_for_function("bootstrap_fill")
        counters = " ".join(statement[min(statement.index(f"TRUNCATE graph.{relation};") for relation in COUNTER_TABLES) :].split())
        # `first_year` is the one document-backed counter: genre_stats and style_stats read each
        # release's year once, straight from public.releases. Take those two reads out, and
        # what is left must touch no document.
        for edge, column in (("in_genre", "genre_name"), ("in_style", "style_name")):
            read = " ".join(_first_year_by_tag(edge, column).split())
            assert read in counters
            counters = counters.replace(read, "")
        assert counters.count("public.releases") == 0
        assert "jsonb" not in counters
        assert "graph.by_artist" in counters


class TestMemberOfUnion:
    """The one relation derived from two provenances, and the function that rebuilds it."""

    def test_it_keys_on_the_triple_and_indexes_the_reverse(self) -> None:
        """`source` is in the key so both providers can assert the same membership."""
        statement = ddl_for("artist_member_of")
        assert "PRIMARY KEY (member_artist_id, group_artist_id, source)" in statement
        assert (
            "CREATE INDEX IF NOT EXISTS artist_member_of_reverse ON graph.artist_member_of (group_artist_id, member_artist_id)"
            in index_statements_for("artist_member_of")
        )

    def test_every_column_is_text(self) -> None:
        statement = ddl_for("artist_member_of")
        for column in ("member_artist_id", "group_artist_id", "source"):
            assert re.search(rf"^\s+{column}\s+text NOT NULL", statement, re.MULTILINE), column

    def test_the_discogs_half_is_the_member_of_relation_itself(self) -> None:
        """The relation is the provenance; filtering it here would make them disagree."""
        body = _DERIVED_EDGE_BOOTSTRAP["artist_member_of"]
        assert "FROM graph.member_of AS member_of" in body
        assert "'discogs'::text" in body

    def test_the_musicbrainz_half_crosses_key_spaces_through_the_mapped_type(self) -> None:
        """MBIDs reach a Discogs id only through `musicbrainz.artists.discogs_artist_id`."""
        body = _DERIVED_EDGE_BOOTSTRAP["artist_member_of"]
        assert "FROM graph.mb_rel_artist_artist AS relationship" in body
        assert "relationship.relationship_type = 'MEMBER_OF'" in body
        assert "JOIN graph.mb_artist AS member ON member.mbid = relationship.source_mbid" in body
        assert "JOIN graph.mb_artist AS band ON band.mbid = relationship.target_mbid" in body
        assert "member.discogs_artist_id::text" in body
        assert "band.discogs_artist_id::text" in body
        assert "member.discogs_artist_id IS NOT NULL" in body
        assert "band.discogs_artist_id IS NOT NULL" in body
        assert "'musicbrainz'::text" in body

    def test_the_musicbrainz_half_deduplicates_and_drops_a_self_membership(self) -> None:
        """Several MusicBrainz rows collapse to one Discogs pair; the key would reject the second."""
        body = _DERIVED_EDGE_BOOTSTRAP["artist_member_of"]
        musicbrainz = body[body.index("UNION ALL") :]
        assert "SELECT DISTINCT" in musicbrainz
        assert "member.discogs_artist_id <> band.discogs_artist_id" in musicbrainz

    def test_the_union_reads_the_mapped_type_rather_than_the_raw_string(self) -> None:
        """`member of band` is what the loader stores; `MEMBER_OF` is what a ported query asks for."""
        body = _DERIVED_EDGE_BOOTSTRAP["artist_member_of"]
        assert "member of band" not in body
        assert MUSICBRAINZ_RELATIONSHIP_TYPES["member of band"] == "MEMBER_OF"

    def test_the_refresh_is_declared_as_a_reporting_function(self) -> None:
        statement = statement_for_function("refresh_artist_member_of")
        assert statement.startswith("CREATE OR REPLACE FUNCTION graph.refresh_artist_member_of()\n")
        assert "RETURNS TABLE (source text, row_count bigint)" in statement
        assert "LANGUAGE plpgsql" in statement

    def test_the_refresh_empties_the_relation_before_it_refills_it(self) -> None:
        """A derivation has to converge downward too; an upsert converges upward only."""
        statement = statement_for_function("refresh_artist_member_of")
        assert statement.index("TRUNCATE graph.artist_member_of;") < statement.index("INSERT INTO graph.artist_member_of (")
        assert "ON CONFLICT" not in statement

    def test_the_refresh_reports_a_row_per_provenance_including_an_empty_one(self) -> None:
        """A missing MusicBrainz half reads as a zero rather than as a smaller relation."""
        statement = statement_for_function("refresh_artist_member_of")
        assert "(VALUES ('discogs'), ('musicbrainz')) AS provenance(name)" in statement
        assert statement.count("RETURN NEXT;") == 1
        assert statement.count("RAISE NOTICE") == 1

    def test_the_refresh_serializes_on_a_transaction_scoped_advisory_lock(self) -> None:
        """Two loaders own this refresh; the lock is taken before the TRUNCATE."""
        statement = statement_for_function("refresh_artist_member_of")
        lock = "pg_advisory_xact_lock(hashtextextended('graph.refresh_artist_member_of', 0))"
        assert statement.index(lock) < statement.index("TRUNCATE graph.artist_member_of;")

    def test_the_contract_names_both_loaders_as_refresh_owners(self) -> None:
        union = json.loads(CONTRACT.read_text())["graph_schema"]["member_of_union"]
        assert union["refresh_owners"] == ["discogs-sql-loader", "musicbrainz-sql-loader"]
        assert union["refresh_order"] == ["graph.refresh_artist_member_of", "graph.refresh_vertex_degree"]
        assert union["refresh_lock"]["kind"] == "pg_advisory_xact_lock"

    def test_the_refresh_and_the_fill_share_one_body(self) -> None:
        """Two texts could disagree about what a membership is; there is one."""
        body = " ".join(_DERIVED_EDGE_BOOTSTRAP["artist_member_of"].split())
        for function in ("refresh_artist_member_of", "bootstrap_fill"):
            assert body in " ".join(statement_for_function(function).split()), function

    def test_the_fill_builds_it_after_member_of_and_before_the_counters(self) -> None:
        """Its Discogs half reads an edge table; filled early it would union an empty relation."""
        statement = statement_for_function("bootstrap_fill")
        union = statement.index("TRUNCATE graph.artist_member_of;")
        assert statement.index("TRUNCATE graph.member_of;") < union
        assert union < min(statement.index(f"TRUNCATE graph.{relation};") for relation in COUNTER_TABLES)


class TestVertexDegree:
    """The per-vertex degree that orders frontier expansion, and its rebuild."""

    # The ten relations spike gm-database-schema-gkt.1's pathfinder traverses:
    # the eight Discogs relations `gm-database-schema-9c8.1/materialize.sql`
    # builds both directions of, plus the two artist-to-artist ones. Spelled out
    # here rather than read from `_PATH_RELATIONS`, because this list is the
    # claim the relation makes and a test that read the same tuple the code does
    # would assert nothing.
    PATH_RELATIONS: ClassVar[dict[str, tuple[str, str, str, str]]] = {
        "by_artist": ("r", "release_id", "a", "artist_id"),
        "master_by_artist": ("m", "master_id", "a", "artist_id"),
        "on_label": ("r", "release_id", "l", "label_id"),
        "in_genre": ("r", "release_id", "g", "genre_name"),
        "in_style": ("r", "release_id", "s", "style_name"),
        "master_in_genre": ("m", "master_id", "g", "genre_name"),
        "master_in_style": ("m", "master_id", "s", "style_name"),
        "derived_from": ("r", "release_id", "m", "master_id"),
        "alias_of": ("a", "alias_artist_id", "a", "artist_id"),
        "artist_member_of": ("a", "member_artist_id", "a", "group_artist_id"),
    }

    # Edge relations a path query never traverses. `_PATH_REL_TYPES` in
    # `catalog-api` names six relationship types and none of these is one of
    # them, so an endpoint of one is not a neighbour an expansion would ever
    # visit; counting it would misorder the frontier rather than describe it.
    NOT_TRAVERSED: ClassVar[tuple[str, ...]] = ("part_of", "sublabel_of", "same_as", "credited_on", "credited_to", "issued_on", "in_family")

    def test_it_keys_on_the_kind_and_key_pair(self) -> None:
        """`(kind, key)` is the pathfinder's node identity, so it is the key."""
        statement = ddl_for("vertex_degree")
        assert re.search(r'^\s+kind\s+"char" NOT NULL', statement, re.MULTILINE), statement
        assert re.search(r"^\s+key\s+text\s+NOT NULL", statement, re.MULTILINE), statement
        assert re.search(r"^\s+degree bigint NOT NULL DEFAULT 0", statement, re.MULTILINE), statement
        assert "PRIMARY KEY (kind, key)" in statement

    def test_the_kind_is_a_discriminator_rather_than_a_prefix_on_the_key(self) -> None:
        """An equality on a concatenated token cannot use the edge tables' text indexes."""
        body = _COUNTER_BOOTSTRAP["vertex_degree"]
        assert "||" not in body
        assert "concat" not in body
        for kind in _VERTEX_KINDS:
            assert f"'{kind}:'" not in body, kind
        assert "GROUP BY endpoint.kind, endpoint.key" in body

    def test_it_carries_no_secondary_index(self) -> None:
        """One bigint per vertex is the whole argument; an index would be a second copy."""
        assert index_statements_for("vertex_degree") == []

    def test_it_sums_both_directions_of_every_path_relation(self) -> None:
        """A row of an edge table contributes one to each of its two endpoints."""
        body = _COUNTER_BOOTSTRAP["vertex_degree"]
        for relation, (source_kind, source_column, target_kind, target_column) in self.PATH_RELATIONS.items():
            for kind, column in ((source_kind, source_column), (target_kind, target_column)):
                literal = f"'{kind}'"
                branch = f'{literal}::"char"'
                assert re.search(rf"{re.escape(branch)},?\s+(AS kind, )?{column}\b[^\n]*FROM graph\.{relation}$", body, re.MULTILINE), (
                    f"{relation} is missing its {kind}/{column} direction"
                )
        assert body.count("FROM graph.") == 2 * len(self.PATH_RELATIONS)

    def test_the_relation_list_is_exactly_the_traversal_surface(self) -> None:
        assert {relation for relation, _sk, _sc, _tk, _tc in _PATH_RELATIONS} == set(self.PATH_RELATIONS)

    def test_it_counts_no_relation_a_path_query_never_traverses(self) -> None:
        body = _COUNTER_BOOTSTRAP["vertex_degree"]
        for relation in self.NOT_TRAVERSED:
            assert f"graph.{relation}" not in body, relation

    def test_it_reads_the_member_of_union_rather_than_the_discogs_relation(self) -> None:
        """61.6% of that edge class is MusicBrainz provenance; the union is what is traversed."""
        body = _COUNTER_BOOTSTRAP["vertex_degree"]
        assert "graph.artist_member_of" in body
        assert "FROM graph.member_of" not in body

    def test_every_kind_it_emits_is_a_named_vertex_kind(self) -> None:
        """The single-char set is the spike's, and each character means one thing."""
        assert set(_VERTEX_KINDS) <= set(_VERTEX_KIND_NAMES)
        assert tuple(sorted(_VERTEX_KIND_NAMES)) == _VERTEX_KINDS
        assert _VERTEX_KIND_NAMES == {"a": "artist", "g": "genre", "l": "label", "m": "master", "r": "release", "s": "style"}
        for _relation, source_kind, _source_column, target_kind, _target_column in _PATH_RELATIONS:
            assert source_kind in _VERTEX_KIND_NAMES
            assert target_kind in _VERTEX_KIND_NAMES

    def test_the_refresh_is_declared_as_a_reporting_function(self) -> None:
        statement = statement_for_function("refresh_vertex_degree")
        assert statement.startswith("CREATE OR REPLACE FUNCTION graph.refresh_vertex_degree()\n")
        assert 'RETURNS TABLE (kind "char", row_count bigint)' in statement
        assert "LANGUAGE plpgsql" in statement

    def test_the_refresh_empties_the_relation_before_it_refills_it(self) -> None:
        """A vertex whose last edge went has to lose its row; an upsert converges upward only."""
        statement = statement_for_function("refresh_vertex_degree")
        assert statement.index("TRUNCATE graph.vertex_degree;") < statement.index("INSERT INTO graph.vertex_degree (")
        assert "ON CONFLICT" not in statement

    def test_the_refresh_reports_a_row_per_kind_including_an_empty_one(self) -> None:
        """A catalog with no masters reads as a zero rather than as a smaller relation."""
        statement = statement_for_function("refresh_vertex_degree")
        values = ", ".join(f"""('{kind}'::"char")""" for kind in _VERTEX_KINDS)
        assert f"FROM (VALUES {values}) AS vertex(kind)" in statement
        assert statement.count("RETURN NEXT;") == 1
        assert statement.count("RAISE NOTICE") == 1

    def test_the_refresh_serializes_on_a_transaction_scoped_advisory_lock(self) -> None:
        statement = statement_for_function("refresh_vertex_degree")
        lock = "pg_advisory_xact_lock(hashtextextended('graph.refresh_vertex_degree', 0))"
        assert statement.index(lock) < statement.index("TRUNCATE graph.vertex_degree;")

    def test_the_contract_names_both_loaders_as_refresh_owners(self) -> None:
        degree = json.loads(CONTRACT.read_text())["graph_schema"]["vertex_degree"]
        assert degree["refresh_owners"] == ["discogs-sql-loader", "musicbrainz-sql-loader"]
        assert degree["refresh_lock"]["kind"] == "pg_advisory_xact_lock"

    def test_the_refresh_and_the_fill_share_one_body(self) -> None:
        """Two texts could disagree about what a degree counts; there is one."""
        body = " ".join(_COUNTER_BOOTSTRAP["vertex_degree"].split())
        for function in ("refresh_vertex_degree", "bootstrap_fill"):
            assert body in " ".join(statement_for_function(function).split()), function

    def test_the_fill_builds_it_after_every_relation_it_sums(self) -> None:
        """Filled early it would count an edge class that was still empty."""
        statement = statement_for_function("bootstrap_fill")
        degree = statement.index("TRUNCATE graph.vertex_degree;")
        for relation in self.PATH_RELATIONS:
            assert statement.index(f"TRUNCATE graph.{relation};") < degree, relation


def executable_sql(statement: str) -> str:
    """Return one statement with its `--` commentary removed.

    Several assertions about `graph.find_shortest_path` are about what it does
    NOT do — no per-call TRUNCATE, no hstore seen set, no distance asserted from
    `df + db + 1` — and the prose that explains why it does not do them names
    every one of those things. Stripping the commentary is what keeps those
    assertions about the code rather than about the argument beside it.
    """
    return "\n".join(line for line in statement.splitlines() if not line.lstrip().startswith("--"))


class TestShortestPath:
    """The vertex-at-a-time bidirectional search, and the shape its exactness needs."""

    # The six relationship types `_PATH_REL_TYPES` names in `catalog-api`, and
    # which of the ten relations carries each. Spelled out rather than read from
    # `_PATH_RELATIONSHIP_TYPES`, because this mapping is the claim the function
    # makes about what a hop of its answer means.
    RELATIONSHIP_TYPES: ClassVar[dict[str, str]] = {
        "by_artist": "BY",
        "master_by_artist": "BY",
        "on_label": "ON",
        "in_genre": "IS",
        "in_style": "IS",
        "master_in_genre": "IS",
        "master_in_style": "IS",
        "derived_from": "DERIVED_FROM",
        "alias_of": "ALIAS_OF",
        "artist_member_of": "MEMBER_OF",
    }

    def test_the_signature_mirrors_the_cypher_it_replaces(self) -> None:
        """Two endpoints as `(kind, key)` pairs, a depth, and the four answer columns."""
        statement = statement_for_function("find_shortest_path")
        assert statement.startswith("CREATE OR REPLACE FUNCTION graph.find_shortest_path(\n")
        for argument in ('from_kind "char"', "from_key  text", 'to_kind   "char"', "to_key    text"):
            assert argument in statement, argument
        assert f"max_depth int DEFAULT {PATH_DEFAULT_DEPTH}" in statement
        assert "RETURNS TABLE (found boolean, depth int, nodes text[], rels text[])" in statement
        assert "LANGUAGE plpgsql" in statement

    def test_the_depth_bounds_are_the_ones_catalog_api_clamps_to(self) -> None:
        """The Cypher interpolates the number as a literal and clamps it; so does this."""
        assert (PATH_MIN_DEPTH, PATH_DEFAULT_DEPTH, PATH_MAX_DEPTH) == (1, 6, 10)
        statement = statement_for_function("find_shortest_path")
        assert f"cap := greatest({PATH_MIN_DEPTH}, least(coalesce(max_depth, {PATH_DEFAULT_DEPTH}), {PATH_MAX_DEPTH}));" in statement

    def test_the_clamp_runs_before_anything_reads_the_depth(self) -> None:
        """A caller that asks for 10,000 is answered for 10, not started on 10,000."""
        statement = statement_for_function("find_shortest_path")
        body = executable_sql(statement)
        assert body.index("cap := greatest(") < body.index("WHILE forward_depth + backward_depth < cap")
        assert body.count("max_depth") == 2

    def test_the_seen_set_is_temporary_and_emptied_by_the_commit(self) -> None:
        """Per-session, so concurrent searches are independent, and no per-call TRUNCATE."""
        statement = statement_for_function("find_shortest_path")
        assert f"CREATE TEMPORARY TABLE {PATH_SEEN_RELATION} (" in statement
        assert ") ON COMMIT DELETE ROWS;" in statement
        assert "UNLOGGED" not in executable_sql(statement)
        assert "TRUNCATE" not in executable_sql(statement)

    def test_the_seen_set_is_keyed_on_the_side_and_the_vertex(self) -> None:
        """One row per (side, vertex): a dual-provenance membership is one visited vertex."""
        statement = statement_for_function("find_shortest_path")
        assert "PRIMARY KEY (side, kind, key)" in statement
        assert "ON CONFLICT (side, kind, key) DO NOTHING" in statement

    def test_the_frontier_is_derived_from_the_seen_set_rather_than_a_second_relation(self) -> None:
        """A separate queue costs a heap insert, an index insert and a nextval per vertex."""
        statement = statement_for_function("find_shortest_path")
        assert statement.count("CREATE TEMPORARY TABLE") == 1
        assert f"CREATE INDEX {PATH_SEEN_RELATION}_level ON pg_temp.{PATH_SEEN_RELATION} (side, depth, kind, key);" in statement
        assert "WHERE seen.side = this_side AND seen.depth = this_gen" in statement

    def test_the_seen_set_is_a_relation_rather_than_an_hstore_or_an_array(self) -> None:
        """A PL/pgSQL variable is re-serialised into every statement it is passed to."""
        body = executable_sql(statement_for_function("find_shortest_path"))
        for representation in ("hstore", "@>", "? ", "= ANY(", "akeys(", "exist("):
            assert representation not in body, representation
        # Membership is tested by the relation's own primary key, twice: the
        # touch probe reads it and the expansion conflicts on it.
        assert "ON CONFLICT (side, kind, key) DO NOTHING" in body
        assert "WHERE seen.side = other_side AND seen.kind = candidate.dst_kind AND seen.key = candidate.dst_key" in body

    def test_it_traverses_both_directions_of_every_path_relation_and_nothing_else(self) -> None:
        """Twenty branches over ten relations: the surface `graph.vertex_degree` counts."""
        statement = statement_for_function("find_shortest_path")
        surface = _path_neighbour_branches("frontier_kind", "frontier_key", "")
        for relation, (source_kind, source_column, target_kind, target_column) in TestVertexDegree.PATH_RELATIONS.items():
            for from_kind, from_column in ((source_kind, source_column), (target_kind, target_column)):
                branch = f"""FROM graph.{relation} AS edge\nWHERE frontier_kind = '{from_kind}'::"char" AND edge.{from_column} = frontier_key"""
                assert branch in surface, f"{relation} is missing its {from_kind}/{from_column} direction"
        assert surface.count("FROM graph.") == 2 * len(TestVertexDegree.PATH_RELATIONS)
        # Once for the touch probe and once for the expansion, and nowhere else.
        assert statement.count("FROM graph.") == 4 * len(TestVertexDegree.PATH_RELATIONS)

    def test_the_surface_is_generated_from_the_same_list_the_degree_sums(self) -> None:
        """A relation added to one and not the other would misorder the walk it walks."""
        assert set(_PATH_RELATIONSHIP_TYPES) == {relation for relation, _sk, _sc, _tk, _tc in _PATH_RELATIONS}
        assert _PATH_RELATIONSHIP_TYPES == self.RELATIONSHIP_TYPES

    def test_it_reports_the_six_neo4j_relationship_types(self) -> None:
        """`rels[]` is what `[rel IN relationships(p) | type(rel)]` returns."""
        assert set(_PATH_RELATIONSHIP_TYPES.values()) == {"BY", "ON", "IS", "ALIAS_OF", "MEMBER_OF", "DERIVED_FROM"}
        surface = _path_neighbour_branches("frontier_kind", "frontier_key", "")
        for relation, relationship in self.RELATIONSHIP_TYPES.items():
            assert surface.count(f"'{relationship}'::text AS rel\nFROM graph.{relation} AS edge") == 2, relation

    def test_it_traverses_no_relation_a_path_query_never_walks(self) -> None:
        body = executable_sql(statement_for_function("find_shortest_path"))
        for relation in TestVertexDegree.NOT_TRAVERSED:
            assert f"graph.{relation}" not in body, relation

    def test_member_of_crosses_both_provenances_without_projecting_one(self) -> None:
        """One relationship space in Neo4j, and the reverse index does not cover `source`."""
        statement = statement_for_function("find_shortest_path")
        body = executable_sql(statement)
        assert "graph.artist_member_of AS edge" in body
        assert "graph.member_of AS edge" not in body
        assert "edge.source" not in body
        assert "'discogs'" not in body
        assert "'musicbrainz'" not in body

    def test_it_expands_one_vertex_at_a_time_in_ascending_degree_order(self) -> None:
        """Expanding cheap vertices first is free insurance: no answer moves, hubs may not be expanded."""
        statement = statement_for_function("find_shortest_path")
        assert "ORDER BY coalesce(degree.degree, 0), seen.kind, seen.key" in statement
        assert "LEFT JOIN graph.vertex_degree AS degree ON degree.kind = seen.kind AND degree.key = seen.key" in statement

    def test_it_expands_the_side_whose_frontier_costs_less(self) -> None:
        """The cost of a level is the work its vertices make the expansion do, not their count."""
        statement = statement_for_function("find_shortest_path")
        assert "IF forward_cost <= backward_cost THEN" in statement
        assert "coalesce(sum(coalesce(degree.degree, 0)) FILTER (WHERE seen.side = 0 AND seen.depth = forward_depth), 0)" in statement
        # Cardinality is read beside the cost, because "exhausted" is a count.
        assert "EXIT search WHEN forward_size = 0 OR backward_size = 0;" in statement

    def test_the_touch_probe_is_a_lateral_carrying_its_own_limit(self) -> None:
        """A LATERAL with a LIMIT cannot be pulled up, so the planner cannot hash the seen set."""
        statement = statement_for_function("find_shortest_path")
        body = executable_sql(statement)
        probe = body[body.index("SELECT candidate.dst_kind") : body.index("GET DIAGNOSTICS probe_rows")]
        assert "LATERAL (" in probe
        assert probe.count("LIMIT 1") == 2
        assert "WHERE seen.side = other_side AND seen.kind = candidate.dst_kind AND seen.key = candidate.dst_key" in probe

    def test_it_returns_at_first_touch(self) -> None:
        """Every touch anywhere in a level has the same length, so there is no better one."""
        statement = statement_for_function("find_shortest_path")
        assert statement.index("IF probe_rows > 0 THEN") < statement.index("-- 2. THE EXPANSION")
        assert executable_sql(statement).count("EXIT search;") == 1

    def test_the_distance_is_derived_from_the_recorded_depths(self) -> None:
        """A mistake in the exactness argument then shows up as a disagreement, not a wrong answer."""
        statement = statement_for_function("find_shortest_path")
        assert "answer_depth := this_gen + 1 + hit.other_depth;" in statement
        assert "forward_depth + backward_depth + 1" not in executable_sql(statement)

    def test_a_completed_depth_advances_only_after_its_level_finishes(self) -> None:
        """`df` and `db` are what the invariant is stated over; advancing early would break it."""
        statement = statement_for_function("find_shortest_path")
        body = executable_sql(statement)
        assert body.count("IF this_side = 0 THEN forward_depth := next_gen; ELSE backward_depth := next_gen; END IF;") == 1
        assert body.index("END LOOP;") < body.index("IF this_side = 0 THEN forward_depth := next_gen;")

    def test_a_level_writes_only_the_side_it_expands(self) -> None:
        """The opposite seen set is frozen, so `b <= db` holds for every probe in the level."""
        statement = statement_for_function("find_shortest_path")
        body = executable_sql(statement)
        inserts = re.findall(r"INSERT INTO pg_temp\.\w+ \([^)]*\)[\s\S]*?;", body)
        # One seeds both endpoints before the search starts; the other is the
        # level's expansion, and it writes `this_side` and reads no other.
        assert len(inserts) == 2, inserts
        assert "SELECT this_side, candidate.dst_kind, candidate.dst_key, next_gen, frontier_kind, frontier_key, candidate.rel" in inserts[1]
        assert "other_side" not in inserts[1]
        # `other_side` is read by the touch probe and written by nothing.
        assert "WHERE seen.side = other_side" in body
        assert re.search(r"(INSERT|UPDATE|DELETE)[^;]*other_side", body) is None

    def test_the_answer_carries_the_kind_and_key_pair_for_every_vertex(self) -> None:
        """An Artist and a Release can hold the same numeric key; a bare id is ambiguous."""
        statement = statement_for_function("find_shortest_path")
        assert executable_sql(statement).count("step.kind::text || ':' || step.key") == 2
        assert "ARRAY[from_kind::text || ':' || from_key]" in statement

    def test_the_backward_half_is_reversed_so_the_path_reads_source_to_target(self) -> None:
        statement = statement_for_function("find_shortest_path")
        assert "ORDER BY step.depth DESC" in statement
        assert "answer_nodes := head_nodes || tail_nodes;" in statement
        assert "answer_rels  := head_rels || ARRAY[hit.rel] || tail_rels;" in statement

    def test_it_writes_no_graph_relation(self) -> None:
        """It reads the traversal surface; the only thing it writes is its own session state."""
        body = executable_sql(statement_for_function("find_shortest_path"))
        assert "INSERT INTO graph." not in body
        assert "UPDATE graph." not in body
        assert "DELETE FROM graph." not in body

    def test_it_is_declared_after_the_relations_it_reads_and_before_the_fill(self) -> None:
        """It reads the MEMBER_OF union and the degree, and the fill stays last."""
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        for earlier in ("graph.refresh_artist_member_of function", "graph.refresh_vertex_degree function"):
            assert names.index(earlier) < names.index("graph.find_shortest_path function"), earlier
        assert names.index("graph.find_shortest_path function") < names.index("graph.bootstrap_fill function")


class TestExploreTraversal:
    """The bounded breadth-first Explore query over the same traversal surface."""

    def test_the_signature_matches_catalog_api(self) -> None:
        statement = statement_for_function("explore_traversal")
        assert statement.startswith("CREATE OR REPLACE FUNCTION graph.explore_traversal(\n")
        assert f"hops      int DEFAULT {EXPLORE_DEFAULT_HOPS}" in statement
        assert f"row_limit int DEFAULT {EXPLORE_DEFAULT_ROW_LIMIT}" in statement
        assert "RETURNS TABLE (id text, name text, type text, path_names text[], rel_types text[], dist int)" in statement

    def test_hops_are_clamped_and_a_null_limit_is_rejected(self) -> None:
        statement = statement_for_function("explore_traversal")
        assert (EXPLORE_MIN_HOPS, EXPLORE_DEFAULT_HOPS, EXPLORE_MAX_HOPS) == (1, 2, 3)
        assert f"cap := greatest({EXPLORE_MIN_HOPS}, least(coalesce(hops, {EXPLORE_DEFAULT_HOPS}), {EXPLORE_MAX_HOPS}));" in statement
        assert "IF row_limit IS NULL THEN" in statement
        assert "ERRCODE = '22004'" in statement

    def test_it_stops_the_walk_when_the_limit_is_met(self) -> None:
        statement = executable_sql(statement_for_function("explore_traversal"))
        assert "qualifying := qualifying + added;" in statement
        assert "EXIT walk WHEN qualifying >= row_limit;" in statement
        assert "LIMIT row_limit" in statement

    def test_it_uses_parent_pointers_to_project_the_cypher_shape(self) -> None:
        statement = statement_for_function("explore_traversal")
        assert "WITH RECURSIVE back AS" in statement
        assert "ORDER BY back.depth" in statement
        assert "AS path_names" in statement
        assert "AS rel_types" in statement
        for kind in ("artist", "label", "genre", "style"):
            assert f"'{kind}'" in statement

    def test_it_walks_the_same_twenty_directional_branches_as_shortest_path(self) -> None:
        statement = statement_for_function("explore_traversal")
        assert statement.count("FROM graph.") == 2 * len(TestVertexDegree.PATH_RELATIONS) + 6
        for relation in _PATH_RELATIONSHIP_TYPES:
            assert statement.count(f"FROM graph.{relation} AS edge") == 2

    def test_it_is_declared_with_the_other_procedural_path_function(self) -> None:
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert names.index("graph.find_shortest_path function") < names.index("graph.explore_traversal function")
        assert names.index("graph.explore_traversal function") < names.index("graph.bootstrap_fill function")


class TestCollectionEdgeViews:
    """Personal collections join the catalog on the stringified Discogs id."""

    def test_collected_and_wants_cast_the_release_key_to_text(self) -> None:
        for view, table in (("collected", "collection"), ("wants", "wantlist")):
            statement = statement_for(view)
            assert f"JOIN public.releases AS releases ON releases.data_id = {table}.release_id::text" in statement
            assert "releases.data_id::text AS release_id" in statement

    def test_collected_exposes_the_instance_key(self) -> None:
        assert "AS instance_id" in statement_for("collected")

    def test_owns_joins_the_native_catalog_item(self) -> None:
        statement = statement_for("owns")
        assert "AS item_id" in statement
        assert "public.owned_copies" in statement


class TestSchemaQualification:
    """A view's meaning must not depend on the search_path that created it."""

    def test_every_base_relation_is_schema_qualified(self) -> None:
        for name, statement in _GRAPH_STATEMENTS:
            if not name.endswith(" view"):
                continue
            for match in re.finditer(r"\b(?:FROM|JOIN)\s+([a-z_][a-z_0-9.]*)(\()?", statement):
                if match.group(2) is not None:
                    continue  # a set-returning function, not a stored relation
                relation = match.group(1)
                assert "." in relation, f"{name} reads unqualified relation {relation}"


def truncated_relations() -> set[str]:
    """Return every relation `graph.bootstrap_fill` empties before refilling it."""
    statement = statement_for_function("bootstrap_fill")
    return set(re.findall(r"TRUNCATE graph\.([a-z_]+);", statement))


CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "persistence" / "v1" / "compatibility.json"


def statement_for_function(function: str) -> str:
    """Return the CREATE OR REPLACE FUNCTION statement for one rendered vocabulary."""
    return GRAPH_STATEMENTS[f"graph.{function} function"]


def rendered_role_branches() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return the (exact, contained) branch lists the rendered CASE actually carries."""
    statement = statement_for_function("credit_role_category")
    exact = re.findall(r"WHEN normalized_role = '(.*?)' THEN '(.*?)'", statement)
    contained = re.findall(r"WHEN strpos\(normalized_role, '(.*?)'\) > 0 THEN '(.*?)'", statement)
    return exact, contained


def resolve_like_the_rendered_case(raw_role: str) -> str:
    """Resolve a role the way the rendered CASE does, branch order included."""
    normalized = raw_role.lower().strip()
    exact, contained = rendered_role_branches()
    for fragment, category in exact:
        if normalized == fragment:
            return category
    for fragment, category in contained:
        if fragment in normalized:
            return category
    return "other"


class TestRenderedVocabularies:
    """The SQL functions are rendered from the runtime's taxonomies, not restated."""

    def test_both_functions_are_declared(self) -> None:
        assert function_names() == EXPECTED_FUNCTIONS

    def test_functions_are_immutable_and_strict(self) -> None:
        for function in VOCABULARY_FUNCTIONS:
            statement = statement_for_function(function)
            assert "IMMUTABLE" in statement
            assert "PARALLEL SAFE" in statement
            assert "RETURNS NULL ON NULL INPUT" in statement

    def test_the_role_function_is_plpgsql_with_a_pinned_search_path(self) -> None:
        """LANGUAGE sql with a FROM clause is never inlined; this runs once per credit row."""
        statement = statement_for_function("credit_role_category")
        assert "LANGUAGE plpgsql" in statement
        assert "LANGUAGE sql" not in statement
        assert "SET search_path = pg_catalog, pg_temp" in statement

    def test_every_role_fragment_is_rendered_with_its_category(self) -> None:
        expected = {role: category for category, roles in ROLE_CATEGORIES.items() for role in roles}
        exact, contained = rendered_role_branches()
        assert dict(exact) == expected
        assert dict(contained) == expected

    def test_substring_branches_are_globally_longest_first(self) -> None:
        """A generic fragment must never pre-empt a longer one from another category."""
        _exact, contained = rendered_role_branches()
        lengths = [len(fragment) for fragment, _category in contained]
        assert lengths == sorted(lengths, reverse=True)

    def test_rendered_order_matches_the_declared_scan_order(self) -> None:
        exact, contained = rendered_role_branches()
        declared = _role_category_branches()
        assert exact == declared
        assert contained == declared

    def test_the_rendered_case_agrees_with_categorize_role(self) -> None:
        """The drift guard: every fragment, plus compounds that cross categories."""
        samples = [role for _category, roles in ROLE_CATEGORIES.items() for role in roles]
        samples += [
            "Producer",
            "  RECORDED BY  ",
            "Recorded By, Mixed By",
            "Recorded By, Mastering Engineer",
            "Executive-Producer",
            "Lacquer Cut By",
            "Backing Vocals",
            "A&R",
            "Interpretive Dance",
            "",
        ]
        for sample in samples:
            assert resolve_like_the_rendered_case(sample) == categorize_role(sample), sample

    def test_every_medium_id_is_rendered_with_its_label(self) -> None:
        statement = statement_for_function("medium_label")
        rendered = dict(re.findall(r"WHEN '(.*?)' THEN '(.*?)'", statement))
        assert rendered == {medium: medium_label(medium).replace("'", "''") for medium in medium_ids()}

    def test_an_unknown_medium_falls_back_to_its_own_id(self) -> None:
        assert "ELSE medium_id" in statement_for_function("medium_label")

    def test_single_quotes_in_a_label_are_escaped(self) -> None:
        statement = statement_for_function("medium_label")
        for medium in medium_ids():
            assert f"WHEN '{medium}' THEN '{medium_label(medium).replace(chr(39), chr(39) * 2)}'" in statement


class TestCreditAndCompanyViews:
    """Person and company relations follow the projections, not a second reading."""

    def test_person_is_keyed_on_the_credit_name(self) -> None:
        statement = statement_for("person")
        assert "credit.person_name AS name" in statement
        assert "SELECT DISTINCT" in statement

    def test_a_credit_needs_both_a_name_and_a_role(self) -> None:
        for view in ("person", "credited_on", "same_as"):
            statement = statement_for(view)
            assert "credit.value ->> 'name'" in statement
            assert "credit.value ->> 'role'" in statement

    def test_credited_on_derives_its_category_from_the_rendered_taxonomy(self) -> None:
        assert "graph.credit_role_category(credit.role)" in statement_for("credited_on")

    def test_same_as_only_fires_when_the_credit_carries_an_artist_id(self) -> None:
        statement = statement_for("same_as")
        assert "NULLIF(btrim(credit.artist_id)" in statement
        assert "<> '0'" in statement

    def test_company_identity_prefers_a_positive_discogs_id(self) -> None:
        statement = statement_for("company")
        assert "'^0*[1-9][0-9]*$'" in statement
        assert "'name:' || lower(regexp_replace(" in statement

    def test_company_picks_one_representative_name_deterministically(self) -> None:
        statement = statement_for("company")
        assert "SELECT DISTINCT ON (credit.company_id)" in statement
        assert "ORDER BY credit.company_id" in statement

    def test_credited_to_keeps_the_first_entry_in_source_order(self) -> None:
        statement = statement_for("credited_to")
        assert "DISTINCT ON (credit.release_id, credit.company_id, credit.role)" in statement
        assert "credit.entry_position" in statement

    def test_credited_to_defaults_an_absent_category_rather_than_nulling_it(self) -> None:
        assert "COALESCE(NULLIF(btrim(item.value ->> 'role_category'), ''), 'other')" in statement_for("credited_to")

    def test_company_rows_need_both_an_identity_and_a_role(self) -> None:
        for view in ("company", "credited_to"):
            statement = statement_for(view)
            assert "credit.company_id IS NOT NULL" in statement
            assert "credit.role IS NOT NULL" in statement


class TestMediaViews:
    """Media relations span both providers over one shared medium vocabulary."""

    def test_media_relations_read_both_providers(self) -> None:
        for view in ("medium", "media_family", "issued_on"):
            statement = statement_for(view)
            assert "public.releases" in statement
            assert "musicbrainz.releases" in statement

    def test_in_family_projects_the_medium_table_rather_than_re_unnesting(self) -> None:
        """The media taxonomy bounds it at a few dozen rows, so Table 2 keeps it a view."""
        statement = GRAPH_STATEMENTS["graph.in_family view"]
        assert "FROM graph.medium AS medium" in statement
        assert "JOIN graph.media_family AS family" in statement
        assert "jsonb_array_elements" not in statement

    def test_the_musicbrainz_side_joins_down_to_the_discogs_release_key(self) -> None:
        assert "JOIN public.releases AS releases ON releases.data_id = mb_release.discogs_release_id::text" in statement_for("issued_on")

    def test_medium_labels_come_from_the_rendered_taxonomy(self) -> None:
        assert "graph.medium_label(media.medium_id)" in statement_for("medium")

    def test_issued_on_sums_the_quantity_per_medium_and_source(self) -> None:
        statement = statement_for("issued_on")
        assert "SUM(media.qty)::bigint AS qty" in statement
        assert "GROUP BY media.release_id, media.medium_id, media.provider" in statement

    def test_source_is_part_of_the_issued_on_key(self) -> None:
        """Each provider writes its own edge to a Medium node they share."""
        statement = statement_for("issued_on")
        assert "'discogs'::text" in statement
        assert "'musicbrainz'::text" in statement
        assert "AS source" in statement

    def test_the_issued_on_key_leads_with_both_per_release_equality_columns(self) -> None:
        """`DELETE ... WHERE release_id = $1 AND source = $2` must be one prefix search of the key.

        With `medium_id` (38 values) between them it was a 74-search skip-scan, which the planner
        then costed above the smaller `issued_on_reverse` skip-scan (gm-database-schema-ly5r).
        """
        assert "PRIMARY KEY (release_id, source, medium_id)" in ddl_for("issued_on")

    def test_the_issued_on_key_swap_is_online_guarded_and_idempotent(self) -> None:
        statement = GRAPH_STATEMENTS["graph.issued_on key-order migration"]
        # Skips a fresh table (no key found) and one already in the new order.
        assert "IF NOT FOUND OR key_columns LIKE '%(release_id, source, medium_id)' THEN" in statement
        # A failed CREATE UNIQUE INDEX CONCURRENTLY leaves an INVALID index; it is rebuilt, never swapped in.
        assert "NOT (indisvalid AND indisready)" in statement
        # One catalog-only ALTER: drop the old key and attach the pre-built index in the same lock.
        assert "DROP CONSTRAINT %I, ADD CONSTRAINT %I PRIMARY KEY USING INDEX issued_on_pkey_new" in statement
        names = [name for name, _statement in _GRAPH_STATEMENTS]
        assert names.index("graph.issued_on table") < names.index("graph.issued_on key-order migration")

    def test_an_unusable_quantity_defaults_to_one(self) -> None:
        statement = statement_for("issued_on")
        assert "jsonb_typeof(item.value -> 'qty') = 'number'" in statement
        assert "ELSE 1 END" in statement

    def test_a_media_item_needs_both_a_medium_and_a_family(self) -> None:
        """`in_family` is absent: it reads the medium table, which already applied this."""
        for view in ("medium", "issued_on"):
            statement = statement_for(view)
            assert "item.value ->> 'medium'" in statement
            assert "item.value ->> 'family'" in statement


class TestMusicBrainzVerticesPublishGmItemId:
    """Each `mb_*` vertex gains `gm_item_id` (design ADR 0012's amendment, section 3)."""

    def test_each_view_appends_its_tables_gm_item_id(self) -> None:
        for view, table in (
            ("mb_artist", "artists"),
            ("mb_label", "labels"),
            ("mb_release", "releases"),
            ("mb_release_group", "release_groups"),
        ):
            statement = statement_for(view)
            assert re.search(rf"{table}\.gm_item_id\s+AS gm_item_id\nFROM musicbrainz\.{table} AS {table}", statement), view

    def test_the_discogs_assertions_stay(self) -> None:
        for view, column in (
            ("mb_artist", "discogs_artist_id"),
            ("mb_label", "discogs_label_id"),
            ("mb_release", "discogs_release_id"),
            ("mb_release_group", "discogs_master_id"),
        ):
            assert f"AS {column}" in statement_for(view), view


class TestPersonNamePadding:
    """The SQL rule is `common.person_names.strip_person_name`, and these fail if they ever differ."""

    @staticmethod
    def _live_ranges() -> list[tuple[int, int]]:
        from common.person_names import _is_padding

        ranges: list[list[int]] = []
        for code_point in range(1, 0x110000):
            if 0xD800 <= code_point <= 0xDFFF or not _is_padding(chr(code_point)):
                continue
            if ranges and ranges[-1][1] == code_point - 1:
                ranges[-1][1] = code_point
            else:
                ranges.append([code_point, code_point])
        return [(low, high) for low, high in ranges]

    def test_the_committed_ranges_are_the_live_rules_padding(self) -> None:
        from groovemap_schema.postgres import _PERSON_NAME_PADDING

        assert list(_PERSON_NAME_PADDING) == self._live_ranges(), (
            "the Python padding rule and graph.strip_person_name disagree: regenerate _PERSON_NAME_PADDING from common.person_names"
        )

    def test_the_function_is_created_before_any_relation_that_calls_it(self) -> None:
        names = [name for name, _statement in _schema_statements()]
        function = names.index("graph.strip_person_name function")
        assert function < names.index("graph.person table"), "the vertex table is filled from views that call the function"
        assert names.index("graph.credit_key function") < function < names.index("graph.medium_label function")

    def test_every_credit_source_strips_the_name_and_filters_on_the_stripped_name(self) -> None:
        from groovemap_schema.postgres import _CREDIT_SOURCE, _TRACK_CREDIT_SOURCE

        for source in (_CREDIT_SOURCE, _TRACK_CREDIT_SOURCE):
            assert "credit.value ->> 'name'" not in source.replace("graph.strip_person_name(credit.value ->> 'name')", "")
            assert "NULLIF(graph.strip_person_name(credit.value ->> 'name'), '') IS NOT NULL" in source
