"""The PostgreSQL statements are byte-identical to the ones recorded before `postgres.py` was split.

gm-database-schema-i0y7 moved the definitions out of one 10,000-line module into
`groovemap_schema.pg`, one module per area, behind the same `groovemap_schema.postgres`. That move
must not change a byte of what the initializer sends, nor the order it sends it in. Each digest
below was recorded from the single module at the epic head the split started from (dccd593) and
covers every statement's name and text, in order. The trigger markers are pinned on their own as
well: each is a digest of its trigger's CREATE text (gm-database-schema-zhz1), so a database that
already carries one must find the same marker after the move, or a reapply would replace triggers
that did not change.

A digest here moves only when a schema change does. Such a change updates the digest it moves in
the same commit, with the reason; a pure refactor never does.
"""

from __future__ import annotations

import hashlib
import importlib
import re
from typing import TYPE_CHECKING

import pytest

from groovemap_schema import postgres


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


def _pairs_digest(statements: Iterable[tuple[str, str]]) -> str:
    """Digest of (name, sql) pairs in order, length-prefixed so no two lists can collide by joining."""
    return hashlib.sha256("".join(f"{len(name)}:{name}{len(sql)}:{sql}" for name, sql in statements).encode()).hexdigest()


def _texts_digest(texts: Iterable[str]) -> str:
    return hashlib.sha256("".join(f"{len(text)}:{text}" for text in texts).encode()).hexdigest()


# (what, how to build it, statement count, digest) as recorded from the unsplit module.
_PAIR_LISTS: list[tuple[str, Callable[[], list[tuple[str, str]]], int, str]] = [
    # 500 at the split; epic gm-database-schema-7efm adds 16: the MusicBrainz entity tables' four
    # dump_version columns (ye1n), and four mbid-keyed seen lists with their _stale and _shadow (6w1k).
    ("_schema_statements()", lambda: list(postgres._schema_statements()), 516, "aba9613e14587a05768c2df897060d04b82f248760766cfc0694f3c2dcaa015b"),
    ("_VECTOR_SCHEMA_STATEMENTS", lambda: postgres._VECTOR_SCHEMA_STATEMENTS, 3, "4b2f0f5ce62282e12ccde9a6282034ffa6c478e4373c78ebf8040fdb1978820c"),
    ("_PIPELINE_ROLE_STATEMENTS", lambda: postgres._PIPELINE_ROLE_STATEMENTS, 5, "3423e4d93dda0935085751edae5d18847a561736f0ffd9e4f7f4cec12f4e192b"),
    (
        "phase0_comparison_statements('graph')",
        lambda: postgres.phase0_comparison_statements("graph"),
        23,
        "1ed8f5cac22d27d25f9c3b3835781845e594312da586138ceb9bd0b299ed4994",
    ),
    (
        "graph_bootstrap_statements('graph')",
        lambda: postgres.graph_bootstrap_statements("graph"),
        31,
        "dc1f20a16ce07325bdb63b101e4e7e16e53ff1a05e0201b00c9b68c9977cba46",
    ),
    (
        "the statements applied outside the ordered list",
        lambda: [
            postgres._PG_STAT_STATEMENTS_STATEMENT,
            postgres._CREATE_EMBEDDING_PIPELINE_ROLE_STATEMENT,
            postgres._ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT,
            postgres._ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT,
        ],
        4,
        "c5ec43d070e7f7704acc6ae2f49624f249edbca85693e16afe903ae28e002a4c",
    ),
]

_TEXT_LISTS: list[tuple[str, int, str]] = [
    ("IDENTITY_LEDGER_ROLLBACK_STATEMENTS", 38, "0ce5dc94709cc6a3966ffef41c8fd1ad972246c64d717af9a020e64fd1e7fad1"),
    ("RELEASE_SEARCH_ROLLBACK_STATEMENTS", 17, "9d8b22c37f4483e968ee440b659d10ce77eb89d7c53151edc82b5aa33a04da3c"),
    ("MASTER_SEARCH_ROLLBACK_STATEMENTS", 15, "578f38f4015cb08e783c15cfa01f368b2cfd544cf610cf23c4ecd98fca69b97a"),
    ("SEEN_LIST_ROLLBACK_STATEMENTS", 2, "2cb1f835ea863de9f3bc71ad2ce4701cc3353c1e753b624158b038970970c012"),
]


@pytest.mark.parametrize(("what", "build", "count", "digest"), _PAIR_LISTS, ids=[entry[0] for entry in _PAIR_LISTS])
def test_statement_lists_are_byte_identical(what: str, build: Callable[[], list[tuple[str, str]]], count: int, digest: str) -> None:
    statements = build()
    assert len(statements) == count, what
    assert all(isinstance(sql, str) for _name, sql in statements), what
    assert _pairs_digest(statements) == digest, f"{what} changed: a refactor must not change a statement or its order"


@pytest.mark.parametrize(("name", "count", "digest"), _TEXT_LISTS, ids=[entry[0] for entry in _TEXT_LISTS])
def test_rollback_statements_are_byte_identical(name: str, count: int, digest: str) -> None:
    statements = getattr(postgres, name)
    assert len(statements) == count
    assert _texts_digest(statements) == digest, f"{name} changed"


def test_trigger_markers_are_unchanged() -> None:
    """Every `gm-trigger:` marker the schema stamps, so a reapply finds the comments it left.

    34 since gm-database-schema-j748: the claim-idempotency trigger's block now stamps one too.
    The statement list's digest moved with that block, and again (gm-database-schema-m7u9) when its early return began to require an enabled trigger; the markers did not move.
    """
    markers = sorted(set(re.findall(r"gm-trigger:[0-9a-f]{16}", "".join(sql for _name, sql in postgres._schema_statements()))))
    assert len(markers) == 34
    assert _texts_digest(markers) == "b9a521b34517914abd773b29935908e104f1976bddbcf77acf865ff8f71bf93c"


# Every name another GrooveMap repository imports from `groovemap_schema.postgres` (analytics-engine,
# catalog-api, discogs-sql-loader), found with `rg` across them on 2026-12-24. This repository's own
# tests and scripts import many more, and fail on their own if one goes missing.
_CONSUMER_NAMES = (
    "EMBEDDING_PIPELINE_ROLE",
    "_ARTIST_EMBEDDING_RELEASES_LOCK_SQL",
    "_BOOTSTRAP_FILL_ORDER",
    "_COUNTER_BOOTSTRAP",
    "_COUNTER_COLUMNS",
    "_bootstrap_fill_source",
    "create_artist_embedding_release",
    "create_postgres_schema",
    "publish_artist_embedding_release",
    "retire_artist_similar_artists_version",
)


@pytest.mark.parametrize("name", _CONSUMER_NAMES)
def test_consumer_import_paths_still_resolve(name: str) -> None:
    module = importlib.import_module("groovemap_schema.postgres")
    assert hasattr(module, name), f"groovemap_schema.postgres.{name} is imported by another repository"
