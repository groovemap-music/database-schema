"""pgvector, the artist embeddings table, the embedding pipeline role, and how they are applied."""

from __future__ import annotations

import logging
from typing import Any

from groovemap_schema.pg.execute import SchemaRunCounts, _execute_schema_statements
from groovemap_schema.pg.graph_views import _PG_TRGM_STATEMENT


# The logger keeps the name the single module had, so log records and their filters do not move.
logger = logging.getLogger("groovemap_schema.postgres")


# ── pgvector, artist embeddings, and the embedding pipeline role (ADR 0013) ──
# ADR 0013 adopts pgvector for catalog embeddings, starting with artists only;
# labels and masters are in scope but not created until a use arrives. Its
# 2026-09-24 amendment adds the embedding pipeline's own least-privilege role,
# because the pipeline reads the whole catalog graph and writes embeddings
# directly rather than through `catalog-api`.
#
# Both halves are guarded, on two independent conditions, so a server missing
# either one still gets a working schema:
#
# - `pg_trgm` ships in every official PostgreSQL image and its `.control` file
#   carries `trusted = true`, so its `CREATE EXTENSION` statement
#   (`_PG_TRGM_STATEMENT`) never actually fails there, and only the trigram
#   indexes built on it check `pg_extension` first. `vector`'s `.control` file
#   carries no such line, so installing it (unlike using it once installed)
#   needs a superuser connection regardless of ordinary schema privileges —
#   and a server on the bare official image does not even have it available.
#   Attempting `CREATE EXTENSION`
#   unconditionally and letting either case fail would count as a failed
#   schema statement and fail the whole initializer (see `_schema_succeeded`
#   in `initializer.py`), so this gate has three states rather than two:
#   already installed (every downstream statement runs regardless of
#   privilege, the same as any other `IF NOT EXISTS` object in the schema);
#   installable but not yet installed, which additionally needs the
#   connecting role to be a superuser; or unavailable outright.
# - The pipeline role and its grants need `CREATEROLE`, exactly as the
#   extension needs superuser; a connecting role without it is a supported,
#   working deployment, not a failure.
#
# The two conditions compose for the one grant that needs both: the role's
# access to `artist_embeddings` needs the role to exist and the table it
# grants access to.

VECTOR_EXTENSION = "vector"
EMBEDDING_PIPELINE_ROLE = "embedding_pipeline"

_VECTOR_EXTENSION_STATEMENT = ("vector extension", f"CREATE EXTENSION IF NOT EXISTS {VECTOR_EXTENSION}")

# `artist_id` matches `graph.artist.artist_id`: the Discogs `data_id`, read as
# text everywhere the graph schema keys on it. `model_version` names the
# method, its parameters, and its projection seed rule (ADR 0013), so the same
# artist can carry one embedding per method without either overwriting the
# other; it is part of the key rather than a plain column for the same reason.
# `source_dump_id` and `source_dump_date` are the lineage ADR 0013's data-rights
# section requires: embeddings computed from a Discogs or MusicBrainz dump are
# provider-derived data under the same quarantine as the dump itself, and these
# columns are what let a purge of that dump take its embeddings with it. Only
# `artists` is adopted today; `labels` and `masters` get their own tables of
# the same shape when a use for them arrives, per ADR 0013.
_ARTIST_EMBEDDINGS_STATEMENT = (
    "public.artist_embeddings table",
    """
    CREATE TABLE IF NOT EXISTS public.artist_embeddings (
        artist_id        TEXT NOT NULL,
        model_version    TEXT NOT NULL,
        embedding        halfvec(128) NOT NULL,
        source_dump_id   TEXT NOT NULL,
        source_dump_date DATE NOT NULL,
        computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (artist_id, model_version)
    )
    """,
)

# A recompute deletes every row of the model_version it is replacing before
# writing the new one, and the churn measurement ADR 0013 requires compares
# two model_versions at a time — both scan by `model_version` rather than by
# the primary key's leading `artist_id`.
_ARTIST_EMBEDDINGS_MODEL_VERSION_INDEX = (
    "idx_artist_embeddings_model_version",
    "CREATE INDEX IF NOT EXISTS idx_artist_embeddings_model_version ON public.artist_embeddings (model_version)",
)

# The HNSW index over `embedding` is the next bead (ADR 0013 follow-up); this
# bead's table is exact-search only, which is what `_vector_schema_skip_reasons`
# and its tests describe as "guarded on the extension being present".
_VECTOR_SCHEMA_STATEMENTS: list[tuple[str, str]] = [
    _VECTOR_EXTENSION_STATEMENT,
    _ARTIST_EMBEDDINGS_STATEMENT,
    _ARTIST_EMBEDDINGS_MODEL_VERSION_INDEX,
]

# `CREATE ROLE` has no `IF NOT EXISTS` spelling, unlike every other statement
# in the schema, so idempotence is a manual existence check inside a DO block
# rather than the usual clause.
_CREATE_EMBEDDING_PIPELINE_ROLE_STATEMENT = (
    f"{EMBEDDING_PIPELINE_ROLE} role",
    f"""
    DO $create_embedding_pipeline_role$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{EMBEDDING_PIPELINE_ROLE}') THEN
            CREATE ROLE {EMBEDDING_PIPELINE_ROLE} NOLOGIN;
        END IF;
    END
    $create_embedding_pipeline_role$
    """,  # noqa: S608 -- EMBEDDING_PIPELINE_ROLE is a module-level constant, not caller input
)

# The graph schema is the pipeline's whole read surface: every vertex and edge
# relation the FastRP pipeline walks is a view or table in `graph`, and
# `ALL TABLES IN SCHEMA` reaches both kinds (PostgreSQL's shorthand covers
# views and foreign tables, not only base tables). Granting the schema rather
# than an enumerated relation list also means a graph relation added later is
# covered the next time the initializer runs, without this list changing.
# `public` needs USAGE too: every table grant below names `public.*`, and
# without USAGE on the schema the role gets "permission denied for schema
# public" even with the table privilege. A stock database grants USAGE on
# `public` to PUBLIC, so this only matters where that default was revoked
# (production's shared server). USAGE is a schema-level gate, not a privilege on any
# relation, so it grants the role no object access by itself. The role gets
# nothing on `insights`, `musicbrainz`, or any other schema. Outside the
# pipeline's own tables (the embedding and similarity tables, granted separately
# below), `loader_extraction_latch` is the one read-only grant on `public`:
# analytics-engine's nightly similar-artists job reads it to skip while a
# Discogs or MusicBrainz load runs, and it fails outright without that read.
# docs/architecture/vectors.md records it as that exception to ADR 0013's "It holds no
# other privilege."
_PIPELINE_ROLE_STATEMENTS: list[tuple[str, str]] = [
    _CREATE_EMBEDDING_PIPELINE_ROLE_STATEMENT,
    (
        f"{EMBEDDING_PIPELINE_ROLE} public schema usage grant",
        f"GRANT USAGE ON SCHEMA public TO {EMBEDDING_PIPELINE_ROLE}",
    ),
    (
        f"{EMBEDDING_PIPELINE_ROLE} graph schema usage grant",
        f"GRANT USAGE ON SCHEMA graph TO {EMBEDDING_PIPELINE_ROLE}",
    ),
    (
        f"{EMBEDDING_PIPELINE_ROLE} graph tables select grant",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA graph TO {EMBEDDING_PIPELINE_ROLE}",
    ),
    # The loader extraction latch, read-only. analytics-engine's similar-artists job
    # (insights/similar_artists_job.py, `_LATCH_SQL`) reads it before each run and skips
    # while a Discogs or MusicBrainz load holds it. Single relation, SELECT only: the
    # role cannot write the latch, and the latch's columns (loader, version, signals,
    # timestamps) hold no catalog data. Declared here, not in `_EMBEDDINGS_TABLE_GRANT`,
    # because the latch table is created unconditionally, so this grant needs only the role.
    (
        f"{EMBEDDING_PIPELINE_ROLE} loader extraction latch select grant",
        f"GRANT SELECT ON public.loader_extraction_latch TO {EMBEDDING_PIPELINE_ROLE}",
    ),
]

# The one relation the pipeline writes. Read, write, and nothing else: no
# TRUNCATE, no DDL, no ownership.
_EMBEDDINGS_TABLE_GRANT = (
    f"{EMBEDDING_PIPELINE_ROLE} artist_embeddings grant",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.artist_embeddings TO {EMBEDDING_PIPELINE_ROLE}",
)

# The monthly batch job that fills `artist_similar_artists` and `artist_embedding_releases`
# (see `groovemap_schema.pg.similarity`) is the same pipeline this role
# already exists for, so it gets the same read/write grant on these two tables that it holds on
# `artist_embeddings`. Unlike `_EMBEDDINGS_TABLE_GRANT`, this grant is gated on the role alone
# (`reasons["role"]` in `_apply_vector_schema`, not `reasons["embedding_grant"]`): both tables
# are created unconditionally by `_schema_statements()`, never behind the `vector` extension
# guard, so granting on them never needs that guard either.
#
# `catalog-api` needs no equivalent grant here: it reads these tables, like every other
# `public` table, as the same login that owns them -- see the `resolve_catalog_item` comment
# above ("no grant is declared") for the same reasoning applied to `activity`.
_ARTIST_SIMILARITY_TABLES_GRANT = (
    f"{EMBEDDING_PIPELINE_ROLE} artist similarity tables grant",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.artist_similar_artists, public.artist_embedding_releases TO {EMBEDDING_PIPELINE_ROLE}",
)

_ARTIST_SIMILARITY_SEQUENCE_GRANT = (
    f"{EMBEDDING_PIPELINE_ROLE} artist release sequence grant",
    f"GRANT USAGE ON SEQUENCE public.artist_embedding_releases_release_id_seq TO {EMBEDDING_PIPELINE_ROLE}",
)


_VECTOR_EXTENSION_INSTALLED_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = %s)"


async def _vector_extension_installed(cursor: Any) -> bool:
    """Return whether `vector` is already installed on this database.

    Checked first, and separately from availability: once installed, every
    downstream statement runs regardless of the connecting role's privilege,
    the same as any other `IF NOT EXISTS` object in the schema.
    """
    try:
        await cursor.execute(_VECTOR_EXTENSION_INSTALLED_QUERY, (VECTOR_EXTENSION,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_extension: %s", error)
        return False
    return bool(row is not None and row[0])


_VECTOR_EXTENSION_AVAILABLE_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = %s)"


async def _vector_extension_available(cursor: Any) -> bool:
    """Return whether `vector` can be installed on this server (not whether it is).

    `pg_available_extensions` lists what the server's control files offer,
    which answers the question without ever attempting — and possibly
    failing — the `CREATE EXTENSION` itself.
    """
    try:
        await cursor.execute(_VECTOR_EXTENSION_AVAILABLE_QUERY, (VECTOR_EXTENSION,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_available_extensions: %s", error)
        return False
    return bool(row is not None and row[0])


_IS_SUPERUSER_QUERY = "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"


async def _is_superuser(cursor: Any) -> bool:
    """Return whether the connecting role is a superuser.

    `vector`'s `.control` file carries no `trusted = true` line, unlike
    `pg_trgm`'s, so installing it — not merely using it once installed — needs
    a superuser connection no matter what schema privileges the role holds.
    """
    try:
        await cursor.execute(_IS_SUPERUSER_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_roles: %s", error)
        return False
    return bool(row is not None and row[0])


_CAN_CREATE_ROLE_QUERY = "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"


async def _can_create_role(cursor: Any) -> bool:
    """Return whether the connected role can create the pipeline role.

    A superuser bypasses the `CREATEROLE` check entirely, so `rolcreaterole`
    alone would under-report the common case of a superuser test or
    development credential whose row does not carry the flag explicitly.
    """
    try:
        await cursor.execute(_CAN_CREATE_ROLE_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_roles: %s", error)
        return False
    return bool(row is not None and row[0])


def _vector_schema_skip_reasons(
    *, vector_installed: bool, vector_available: bool, is_superuser: bool, can_create_role: bool
) -> dict[str, str | None]:
    """Return why each guarded vector object is skipped, or None to create it.

    The extension gate has three states, evaluated in cost order: already
    installed (nothing else about it matters — every downstream statement
    runs), not installed but installable by a superuser connection (`vector`
    is not a trusted extension, unlike `pg_trgm`, so a role with only CREATE
    on the target schema cannot install it even though it can use it once
    installed), or unavailable outright. `CREATEROLE` is a second, independent
    gate for the pipeline role and its graph-schema grant. The role's grant on
    `artist_embeddings` needs both — the role to hold it and the table it
    names — so it carries whichever reason applies.
    """
    if vector_installed:
        extension_reason = None
    elif not vector_available:
        extension_reason = f"{VECTOR_EXTENSION} extension is not available on this server"
    elif not is_superuser:
        extension_reason = (
            f"{VECTOR_EXTENSION} extension is not installed and the connecting role is not a superuser "
            f"({VECTOR_EXTENSION} is not a trusted extension)"
        )
    else:
        extension_reason = None
    role_reason = None if can_create_role else "connecting role lacks CREATEROLE"
    return {
        "extension": extension_reason,
        "role": role_reason,
        "embedding_grant": extension_reason or role_reason,
    }


async def _apply_vector_schema(cursor: Any, counts: SchemaRunCounts | None = None) -> int:
    """Create the vector extension, the artist embedding table, and the
    embedding pipeline role, skipping each with a logged reason when its
    guard is closed.

    Returns the number of failed statements, on the same footing as every
    other schema statement `create_postgres_schema` runs.
    """
    vector_installed = await _vector_extension_installed(cursor)
    vector_available = True if vector_installed else await _vector_extension_available(cursor)
    is_superuser = True if vector_installed else (await _is_superuser(cursor) if vector_available else False)
    reasons = _vector_schema_skip_reasons(
        vector_installed=vector_installed,
        vector_available=vector_available,
        is_superuser=is_superuser,
        can_create_role=await _can_create_role(cursor),
    )
    failures = 0

    if reasons["extension"] is None:
        _success, extension_failures = await _execute_schema_statements(cursor, _VECTOR_SCHEMA_STATEMENTS, counts)
        failures += extension_failures
    else:
        logger.info("⏭️  Skipped %s and public.artist_embeddings: %s", VECTOR_EXTENSION, reasons["extension"])

    if reasons["role"] is None:
        _success, role_failures = await _execute_schema_statements(cursor, _PIPELINE_ROLE_STATEMENTS, counts)
        failures += role_failures
    else:
        logger.info("⏭️  Skipped %s role: %s", EMBEDDING_PIPELINE_ROLE, reasons["role"])

    if reasons["embedding_grant"] is None:
        _success, grant_failures = await _execute_schema_statements(cursor, [_EMBEDDINGS_TABLE_GRANT], counts)
        failures += grant_failures
    else:
        logger.info(
            "⏭️  Skipped %s grant on public.artist_embeddings: %s",
            EMBEDDING_PIPELINE_ROLE,
            reasons["embedding_grant"],
        )

    # `artist_similar_artists` and `artist_embedding_releases` are created unconditionally
    # (see `_ARTIST_SIMILARITY_STATEMENTS`), so this grant needs only the role to exist --
    # `reasons["role"]`, not the combined `reasons["embedding_grant"]` the vector-gated table
    # above needs.
    if reasons["role"] is None:
        _success, similarity_grant_failures = await _execute_schema_statements(
            cursor, [_ARTIST_SIMILARITY_TABLES_GRANT, _ARTIST_SIMILARITY_SEQUENCE_GRANT], counts
        )
        failures += similarity_grant_failures
    else:
        logger.info(
            "⏭️  Skipped %s grant on public.artist_similar_artists and public.artist_embedding_releases: %s",
            EMBEDDING_PIPELINE_ROLE,
            reasons["role"],
        )

    return failures


_ROLE_EXISTS_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)"

_PREPROVISIONED_EXTENSION_STATEMENT_NAMES = frozenset({_PG_TRGM_STATEMENT[0], _VECTOR_EXTENSION_STATEMENT[0]})


async def _apply_preprovisioned_vector_schema(cursor: Any, counts: SchemaRunCounts | None = None) -> int:
    """Apply the vector-gated objects and pipeline grants without creating any cluster object.

    Pre-provisioned mode never issues `CREATE EXTENSION` or `CREATE ROLE`: the operator owns
    both. `vector` is therefore either already installed (its table and index are created, its
    extension statement is not) or absent (skipped, exactly as an unavailable extension is in
    the dedicated mode). The pipeline role's grants run only when the operator created the role;
    a missing role degrades the embedding feature and never fails the schema.
    """
    failures = 0
    if await _vector_extension_installed(cursor):
        statements = [item for item in _VECTOR_SCHEMA_STATEMENTS if item[0] not in _PREPROVISIONED_EXTENSION_STATEMENT_NAMES]
        _success, extension_failures = await _execute_schema_statements(cursor, statements, counts)
        failures += extension_failures
        vector_present = True
    else:
        logger.info("⏭️  Skipped %s and public.artist_embeddings: pre-provisioned database has no %s extension", VECTOR_EXTENSION, VECTOR_EXTENSION)
        vector_present = False

    try:
        await cursor.execute(_ROLE_EXISTS_QUERY, (EMBEDDING_PIPELINE_ROLE,))
        row = await cursor.fetchone()
        role_present = bool(row is not None and row[0])
    except Exception as error:
        logger.error("❌ Could not read pg_roles: %s", error)
        role_present = False

    if not role_present:
        logger.info("⏭️  Skipped %s role and grants: the role was not pre-provisioned", EMBEDDING_PIPELINE_ROLE)
        return failures

    grants = [item for item in _PIPELINE_ROLE_STATEMENTS if item is not _CREATE_EMBEDDING_PIPELINE_ROLE_STATEMENT]
    if vector_present:
        grants.append(_EMBEDDINGS_TABLE_GRANT)
    grants.extend([_ARTIST_SIMILARITY_TABLES_GRANT, _ARTIST_SIMILARITY_SEQUENCE_GRANT])
    _success, grant_failures = await _execute_schema_statements(cursor, grants, counts)
    return failures + grant_failures
