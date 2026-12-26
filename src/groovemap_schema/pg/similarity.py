"""Precomputed similar-artist lists and the embedding-release pointer (ADR 0013)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from groovemap_schema.pg.embedding_indexes import _valid_model_version


if TYPE_CHECKING:
    from datetime import date


# The logger keeps the name the single module had, so log records and their filters do not move.
logger = logging.getLogger("groovemap_schema.postgres")


# ── Precomputed similar-artist lists and the embedding-release pointer (ADR 0013, D serving mode) ──
# gm-analytics-engine-8ts measured serving similar artists straight off the live HNSW index
# against the maintainer's three thresholds and it failed all three: ANN churn 0.7243 (needs
# >= 0.85), a 0.23 gap to exact churn (needs <= 0.05), and strict recall@10 0.8335 at
# ef_search=1000 -- pgvector's own maximum. Exact top-K lists, by contrast, are stable month to
# month (0.9519). The maintainer's 2026-09-29 decision ("D") is therefore to serve precomputed
# monthly exact top-K lists instead of live ANN search; these two tables are that storage.
#
# Both tables are declared here, in the unconditional schema, rather than beside
# `artist_embeddings` in `_VECTOR_SCHEMA_STATEMENTS` (`vector_schema`): the batch job that fills them runs
# exact nearest-neighbor search once a month over `artist_embeddings` and writes the result, but
# neither table's own shape touches `vector`/`halfvec` at all, so neither one may require the
# extension -- a server without pgvector still gets a fully working similar-artists feature, it
# just never gets fresh rows without the extension the batch job itself needs to compute them.
#
# A surrogate release id avoids repeating the long model-version label in every artist row.
# These replace the unreleased rank-row contract; existing scratch databases must reset the
# two tables explicitly (see docs/architecture/similar-artists.md), never silently from the initializer.
_ARTIST_EMBEDDING_RELEASES_STATEMENT = (
    "public.artist_embedding_releases table",
    """
    CREATE TABLE IF NOT EXISTS public.artist_embedding_releases (
        release_id       INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        model_version    TEXT UNIQUE NOT NULL,
        source_dump_id   TEXT NOT NULL,
        source_dump_date DATE NOT NULL,
        k                SMALLINT NOT NULL CHECK (k >= 1),
        artists          BIGINT NOT NULL DEFAULT 0 CHECK (artists >= 0),
        published_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        is_current       BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
)

_ARTIST_SIMILAR_ARTISTS_STATEMENT = (
    "public.artist_similar_artists table",
    """
    CREATE TABLE IF NOT EXISTS public.artist_similar_artists (
        release_id         INTEGER NOT NULL REFERENCES public.artist_embedding_releases(release_id) ON DELETE CASCADE,
        artist_id          TEXT NOT NULL,
        similar_artist_ids TEXT[] NOT NULL,
        scores             REAL[] NOT NULL,
        PRIMARY KEY (release_id, artist_id),
        CHECK (cardinality(similar_artist_ids) = cardinality(scores))
    )
    """,
)

_ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX = (
    "idx_artist_embedding_releases_is_current",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_artist_embedding_releases_is_current ON public.artist_embedding_releases (is_current) WHERE is_current",
)

# CHECK cannot reference another table. Guard K with triggers, including a release's K update.
# FOR SHARE also serializes a concurrent K change with an artist write.
_ARTIST_SIMILARITY_LIMIT_FUNCTION = (
    "artist similarity K guard function",
    """
    CREATE OR REPLACE FUNCTION public.check_artist_similarity_k() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE release_k INTEGER;
    BEGIN
        IF TG_TABLE_NAME = 'artist_similar_artists' THEN
            SELECT k INTO release_k FROM public.artist_embedding_releases
                WHERE release_id = NEW.release_id FOR SHARE;
            IF cardinality(NEW.similar_artist_ids) > release_k THEN
                RAISE EXCEPTION 'similar artist list exceeds release k' USING ERRCODE = '23514';
            END IF;
        ELSIF NEW.k < OLD.k AND EXISTS (
            SELECT 1 FROM public.artist_similar_artists WHERE release_id = NEW.release_id
                AND cardinality(similar_artist_ids) > NEW.k
        ) THEN
            RAISE EXCEPTION 'release k is smaller than existing lists' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END
    $$
    """,
)

_ARTIST_SIMILARITY_STATEMENTS: list[tuple[str, str]] = [
    _ARTIST_EMBEDDING_RELEASES_STATEMENT,
    _ARTIST_SIMILAR_ARTISTS_STATEMENT,
    _ARTIST_EMBEDDING_RELEASES_CURRENT_INDEX,
    _ARTIST_SIMILARITY_LIMIT_FUNCTION,
    (
        "artist similarity K guard trigger",
        "CREATE OR REPLACE TRIGGER artist_similarity_k BEFORE INSERT OR UPDATE ON public.artist_similar_artists "
        "FOR EACH ROW EXECUTE FUNCTION public.check_artist_similarity_k()",
    ),
    (
        "artist release K guard trigger",
        "CREATE OR REPLACE TRIGGER artist_release_k BEFORE UPDATE OF k ON public.artist_embedding_releases "
        "FOR EACH ROW EXECUTE FUNCTION public.check_artist_similarity_k()",
    ),
]


# ── Publishing and retiring a similar-artists release (ADR 0013, D serving mode) ──
# The monthly batch job (the exact-search follow-on to `analytics-engine`'s FastRP pipeline)
# calls these two functions to hand a completed `model_version` of `artist_similar_artists`
# over to -- and later off of -- `catalog-api`. Neither runs from `create_postgres_schema`,
# which only ever declares the two tables' shape; see the module comment above
# `_ARTIST_SIMILARITY_STATEMENTS`.

# Serialize publish and retire on the same lock, including when there is no current row yet.
# Lock order is always table, then release row; caller transaction/savepoint owns both.
_ARTIST_EMBEDDING_RELEASES_LOCK_SQL = "LOCK TABLE public.artist_embedding_releases IN SHARE ROW EXCLUSIVE MODE"
_ARTIST_EMBEDDING_RELEASES_CLEAR_CURRENT_SQL = "UPDATE public.artist_embedding_releases SET is_current = FALSE WHERE is_current"
_ARTIST_EMBEDDING_RELEASES_CREATE_SQL = """
    INSERT INTO public.artist_embedding_releases (model_version, source_dump_id, source_dump_date, k)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (model_version) DO UPDATE SET model_version = EXCLUDED.model_version
    RETURNING release_id, source_dump_id, source_dump_date, k
"""


async def create_artist_embedding_release(cursor: Any, model_version: str, *, source_dump_id: str, source_dump_date: date, k: int) -> int | None:
    """Create a non-current batch target, returning its generated id (None on failure).

    Retries return the original id only when lineage and K match. They never alter a live
    release or reuse the same model_version for a different batch definition. Publish and
    retire retain the failure-count convention; creation returns an id, not a failure count.
    """
    if not _valid_model_version(model_version):
        logger.error("❌ Refusing to create an artist embedding release: invalid model_version %r", model_version)
        return None
    try:
        async with cursor.connection.transaction():
            await cursor.execute(_ARTIST_EMBEDDING_RELEASES_CREATE_SQL, (model_version, source_dump_id, source_dump_date, k))
            row = await cursor.fetchone()
            if row is None or tuple(row[1:]) != (source_dump_id, source_dump_date, k):
                raise ValueError("existing model_version has different lineage or k")
            release_id = int(row[0])
    except Exception as error:
        logger.error("❌ Failed to create artist embedding release %r: %s", model_version, error)
        return None
    return release_id


def _valid_artist_release_reference(reference: str | int) -> bool:
    return _valid_model_version(reference) if isinstance(reference, str) else type(reference) is int and reference > 0


async def publish_artist_embedding_release(cursor: Any, model_version: str | int, *, artists: int) -> int:
    """Atomically publish a previously created release by model_version or release_id.

    Returns a failure count. A missing target or failed update rolls the entire flip back.
    Re-publishing preserves published_at. The batch must finish writing before calling this.
    """
    if not _valid_artist_release_reference(model_version):
        logger.error("❌ Refusing to publish an artist embedding release: invalid reference %r", model_version)
        return 1
    lookup_sql = (
        "SELECT release_id, is_current FROM public.artist_embedding_releases WHERE model_version = %s FOR UPDATE"
        if isinstance(model_version, str)
        else "SELECT release_id, is_current FROM public.artist_embedding_releases WHERE release_id = %s FOR UPDATE"
    )
    try:
        async with cursor.connection.transaction():
            await cursor.execute(_ARTIST_EMBEDDING_RELEASES_LOCK_SQL)
            await cursor.execute(
                lookup_sql,
                (model_version,),
            )
            row = await cursor.fetchone()
            if row is None:
                raise ValueError("release must be created before publication")
            release_id, was_current = row
            await cursor.execute(_ARTIST_EMBEDDING_RELEASES_CLEAR_CURRENT_SQL)
            await cursor.execute(
                "UPDATE public.artist_embedding_releases SET artists = %s, is_current = TRUE, "
                "published_at = CASE WHEN %s THEN published_at ELSE NOW() END WHERE release_id = %s",
                (artists, was_current, release_id),
            )
    except Exception as error:
        logger.error("❌ Failed to publish artist embedding release %r: %s", model_version, error)
        return 1
    return 0


_ARTIST_EMBEDDING_RELEASES_IS_CURRENT_QUERY = "SELECT is_current FROM public.artist_embedding_releases WHERE model_version = %s FOR UPDATE"
_ARTIST_SIMILAR_ARTISTS_VERSION_DELETE_SQL = (
    "DELETE FROM public.artist_similar_artists WHERE release_id = (SELECT release_id FROM public.artist_embedding_releases WHERE model_version = %s)"
)
_ARTIST_EMBEDDING_RELEASES_VERSION_DELETE_SQL = "DELETE FROM public.artist_embedding_releases WHERE model_version = %s"


async def retire_artist_similar_artists_version(cursor: Any, model_version: str, *, delete_release: bool = False) -> int:
    """Delete a superseded release's lists, optionally cascading through its release row.

    Returns a failure count; refuses the current release. Check and deletion share the same
    transaction and lock as publish so a concurrent publish cannot invalidate the guard.
    Missing releases are successful no-ops. Retained release rows preserve lineage.
    """
    if not _valid_model_version(model_version):
        logger.error("❌ Refusing to retire an artist_similar_artists version: invalid model_version %r", model_version)
        return 1
    try:
        async with cursor.connection.transaction():
            await cursor.execute(_ARTIST_EMBEDDING_RELEASES_LOCK_SQL)
            await cursor.execute(_ARTIST_EMBEDDING_RELEASES_IS_CURRENT_QUERY, (model_version,))
            row = await cursor.fetchone()
            if row is not None and row[0]:
                logger.error("❌ Refusing to retire %r: it is the current artist embedding release", model_version)
                return 1
            delete_sql = _ARTIST_EMBEDDING_RELEASES_VERSION_DELETE_SQL if delete_release else _ARTIST_SIMILAR_ARTISTS_VERSION_DELETE_SQL
            await cursor.execute(delete_sql, (model_version,))
    except Exception as error:
        logger.error("❌ Failed to retire artist_similar_artists version %r: %s", model_version, error)
        return 1
    return 0
