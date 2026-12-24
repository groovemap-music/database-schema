"""PostgreSQL schema definitions for GrooveMap.

Single source of truth for all PostgreSQL tables and indexes.
All statements use IF NOT EXISTS — safe to run on every startup; subsequent
runs are no-ops for already-created schema objects. Schema is only dropped for
an object a decision has retired, always with DROP ... IF EXISTS.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from common.credit_roles import ROLE_CATEGORIES
from common.media import medium_ids, medium_label

from groovemap_schema.declared_columns import is_newer, verify_declared_columns


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from datetime import date


logger = logging.getLogger(__name__)


# ── Unread indexes retired (gm-database-schema-zd7u) ─────────────────────────
# Each index below had zero scans on lux and no reader in any consumer repository, and
# `docs/audits/2026-11-14-unread-index-drops.md` holds the evidence and the indexes that stayed.
# A retired index keeps its statement name and position in the schema, because
# `tests/test_identity_schema.py` pins the legacy names as expand-only; only the SQL changes, from
# `CREATE INDEX IF NOT EXISTS` to the drop below. A fresh database never builds one, a database that
# has one loses it on its next schema-init, and a rerun is a no-op that takes no lock (`DROP INDEX
# IF EXISTS` on a missing index only raises a notice). It is not `CONCURRENTLY`: that cannot run in
# a transaction block, and a plain drop only unlinks files, so its table lock lasts milliseconds and
# is bounded by the schema-init `lock_timeout` like every other statement. Rollback is the
# index's original `CREATE INDEX`, kept in the audit, then a rebuild.
_UNREAD_INDEX_DROPS: tuple[str, ...] = (
    "public.idx_artists_hash",
    "public.idx_labels_hash",
    "public.idx_masters_hash",
    "public.idx_releases_hash",
    "public.idx_artists_name",
    "public.idx_labels_name",
    "public.idx_masters_title",
    "public.idx_releases_title",
    "public.idx_releases_labels",
    "public.idx_releases_identifiers",
    "public.idx_releases_companies",
    "insights.idx_release_rarity_gem",
    "musicbrainz.idx_mb_artists_name",
    "musicbrainz.idx_mb_labels_name",
    "musicbrainz.idx_mb_links_mbid",
    "graph.track_by_artist_reverse",
    # gm-database-schema-ntr5: the free-text key lookups, built for a PostgreSQL read of person and
    # company that went away when catalog-api removed its PostgreSQL graph backend (October 2026).
    # `graph.same_as_person_name_hash` stays: the embedding pipeline joins `same_as` on it.
    "graph.credited_to_company_id_hash",
    "graph.person_name_trgm",
    "graph.person_name_hash",
    "graph.company_company_id_hash",
    # gm-database-schema-ntr5 (from gm-catalog-api-q6fy): the search filters read
    # `public.release_search` and `public.master_search` after the title match, and cast the year
    # to `int`, so no query reaches these four.
    "public.idx_releases_year",
    "public.idx_masters_year",
    "public.idx_releases_genres",
    "public.idx_releases_media_families",
)


def _drop_unread_index(qualified_name: str) -> str:
    """Return the idempotent drop for one retired index, refusing a name not on the list."""
    if qualified_name not in _UNREAD_INDEX_DROPS:
        raise ValueError(f"{qualified_name} is not a retired index")
    return f"DROP INDEX IF EXISTS {qualified_name}"


# The four Discogs entity tables.  Each has the same base structure:
#   data_id VARCHAR PRIMARY KEY  — Discogs numeric ID as a string
#   hash    VARCHAR NOT NULL     — SHA-256 of the record, used for change detection
#   data    JSONB   NOT NULL     — full Discogs record document
_ENTITY_TABLES = ["artists", "labels", "masters", "releases"]

# Table-specific JSONB field indexes, as (name, sql_string) pairs.
# Plain string literals are safe here because all table/column names are
# hardcoded constants, not user-supplied values.
_SPECIFIC_INDEXES: list[tuple[str, str]] = [
    # Artists
    (
        "idx_artists_name",
        _drop_unread_index("public.idx_artists_name"),
    ),
    # Labels
    (
        "idx_labels_name",
        _drop_unread_index("public.idx_labels_name"),
    ),
    # Masters
    (
        "idx_masters_title",
        _drop_unread_index("public.idx_masters_title"),
    ),
    (
        "idx_masters_year",
        _drop_unread_index("public.idx_masters_year"),
    ),
    # Releases
    (
        "idx_releases_title",
        _drop_unread_index("public.idx_releases_title"),
    ),
    (
        "idx_releases_year",
        _drop_unread_index("public.idx_releases_year"),
    ),
    (
        "idx_releases_country",
        "CREATE INDEX IF NOT EXISTS idx_releases_country ON releases ((data->>'country'))",
    ),
    (
        "idx_releases_genres",
        _drop_unread_index("public.idx_releases_genres"),
    ),
    (
        "idx_releases_labels",
        _drop_unread_index("public.idx_releases_labels"),
    ),
    # Catalog identifiers and manufacturing credits (ADR 0011) — GIN indexes on
    # the additive identifiers/companies blocks for containment queries. Exact
    # lookup (barcode, catalogue number) resolves through provider_aliases
    # instead; these serve analytical containment queries.
    (
        "idx_releases_identifiers",
        _drop_unread_index("public.idx_releases_identifiers"),
    ),
    (
        "idx_releases_companies",
        _drop_unread_index("public.idx_releases_companies"),
    ),
    # Canonical media block (ADR 0007) — additive column. Its GIN index on the family-id list
    # is retired: the media filter reads `release_search.media_families` instead.
    (
        "releases add media column",
        "ALTER TABLE releases ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    (
        "idx_releases_media_families",
        _drop_unread_index("public.idx_releases_media_families"),
    ),
    # Full-text search GIN indexes — used by /api/search
    (
        "idx_artists_fts",
        "CREATE INDEX IF NOT EXISTS idx_artists_fts ON artists USING GIN (to_tsvector('english', COALESCE(data->>'name', '')))",
    ),
    (
        "idx_labels_fts",
        "CREATE INDEX IF NOT EXISTS idx_labels_fts ON labels USING GIN (to_tsvector('english', COALESCE(data->>'name', '')))",
    ),
    (
        "idx_masters_fts",
        "CREATE INDEX IF NOT EXISTS idx_masters_fts ON masters USING GIN (to_tsvector('english', COALESCE(data->>'title', '')))",
    ),
    (
        "idx_releases_fts",
        "CREATE INDEX IF NOT EXISTS idx_releases_fts ON releases USING GIN (to_tsvector('english', COALESCE(data->>'title', '')))",
    ),
]


# User-facing tables for auth and personal data
_USER_TABLES: list[tuple[str, str]] = [
    (
        "users table",
        """
        CREATE TABLE IF NOT EXISTS users (
            id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            email                VARCHAR(255) UNIQUE NOT NULL,
            hashed_password      VARCHAR(255) NOT NULL,
            is_active            BOOLEAN NOT NULL DEFAULT TRUE,
            is_admin             BOOLEAN NOT NULL DEFAULT FALSE,
            password_changed_at  TIMESTAMP WITH TIME ZONE,
            totp_secret          VARCHAR,
            totp_enabled         BOOLEAN NOT NULL DEFAULT FALSE,
            totp_recovery_codes  JSONB,
            totp_failed_attempts INTEGER NOT NULL DEFAULT 0,
            totp_locked_until    TIMESTAMP WITH TIME ZONE,
            created_at           TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at           TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "users.password_changed_at column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_changed_at TIMESTAMP WITH TIME ZONE",
    ),
    (
        "users.totp_secret column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret VARCHAR",
    ),
    (
        "users.totp_enabled column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN NOT NULL DEFAULT FALSE",
    ),
    (
        "users.totp_recovery_codes column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_recovery_codes JSONB",
    ),
    (
        "users.totp_failed_attempts column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_failed_attempts INTEGER NOT NULL DEFAULT 0",
    ),
    (
        "users.totp_locked_until column",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_locked_until TIMESTAMP WITH TIME ZONE",
    ),
    (
        "oauth_tokens table",
        """
        CREATE TABLE IF NOT EXISTS oauth_tokens (
            id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id           UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            provider          VARCHAR(50) NOT NULL,
            access_token      TEXT NOT NULL,
            access_secret     TEXT NOT NULL,
            provider_username VARCHAR(255),
            provider_user_id  VARCHAR(255),
            created_at        TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, provider)
        )
        """,
    ),
    # app_tokens: revocable Bearer tokens for third-party app authorization
    # (e.g. GRUVAX kiosk). Plaintext shown ONCE at mint time; only the SHA-256
    # hex hash is persisted. Revoked rows are tombstones — never deleted, so
    # the audit trail is preserved. See docs/specs/v2-gruvax-integration.md.
    (
        "app_tokens table",
        """
        CREATE TABLE IF NOT EXISTS app_tokens (
            id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name         VARCHAR(255) NOT NULL,
            scope        TEXT[] NOT NULL,
            token_hash   VARCHAR(64) NOT NULL,
            created_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMP WITH TIME ZONE,
            revoked_at   TIMESTAMP WITH TIME ZONE
        )
        """,
    ),
    (
        "idx_app_tokens_user_active",
        "CREATE INDEX IF NOT EXISTS idx_app_tokens_user_active ON app_tokens (user_id) WHERE revoked_at IS NULL",
    ),
    (
        "idx_app_tokens_token_lookup",
        "CREATE INDEX IF NOT EXISTS idx_app_tokens_token_lookup ON app_tokens (token_hash) WHERE revoked_at IS NULL",
    ),
    (
        "app_config table",
        """
        CREATE TABLE IF NOT EXISTS app_config (
            key        VARCHAR(255) PRIMARY KEY,
            value      TEXT NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "user_collections table",
        """
        CREATE TABLE IF NOT EXISTS user_collections (
            id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            release_id   BIGINT NOT NULL,
            instance_id  BIGINT,
            folder_id    INTEGER,
            title        VARCHAR(500),
            artist       VARCHAR(500),
            year         INTEGER,
            formats      JSONB,
            media        JSONB,
            label        VARCHAR(255),
            condition    VARCHAR(100),
            rating       SMALLINT,
            notes        TEXT,
            date_added   TIMESTAMP WITH TIME ZONE,
            metadata     JSONB,
            created_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE NULLS NOT DISTINCT(user_id, release_id, instance_id)
        )
        """,
    ),
    # Canonical media block (ADR 0007): user_collections converges on the same
    # `media` column shape as the release tables and user_wantlists.
    (
        "user_collections.media column",
        "ALTER TABLE user_collections ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    # Native identity (ADR 0009): the provider-keyed collection row gains the
    # native catalog item it resolves to and the native owned copy that replaces
    # the Discogs `instance_id` as the identity of the physical copy. Both are
    # nullable and additive; `release_id` and `instance_id` stay authoritative
    # until a future contraction decision retires them.
    (
        "user_collections.gm_item_id column",
        "ALTER TABLE user_collections ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "user_collections.owned_copy_id column",
        "ALTER TABLE user_collections ADD COLUMN IF NOT EXISTS owned_copy_id UUID",
    ),
    (
        "idx_user_collections_user_id",
        "CREATE INDEX IF NOT EXISTS idx_user_collections_user_id ON user_collections (user_id)",
    ),
    (
        "idx_user_collections_release_id",
        "CREATE INDEX IF NOT EXISTS idx_user_collections_release_id ON user_collections (release_id)",
    ),
    (
        "idx_user_collections_media_families",
        "CREATE INDEX IF NOT EXISTS idx_user_collections_media_families ON user_collections USING GIN ((media->'families'))",
    ),
    (
        "idx_user_collections_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_user_collections_gm_item_id ON user_collections (gm_item_id)",
    ),
    (
        "idx_user_collections_owned_copy_id",
        "CREATE INDEX IF NOT EXISTS idx_user_collections_owned_copy_id ON user_collections (owned_copy_id)",
    ),
    (
        "user_wantlists table",
        """
        CREATE TABLE IF NOT EXISTS user_wantlists (
            id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            release_id BIGINT NOT NULL,
            title      VARCHAR(500),
            artist     VARCHAR(500),
            year       INTEGER,
            format     VARCHAR(255),
            media      JSONB,
            rating     SMALLINT,
            notes      TEXT,
            date_added TIMESTAMP WITH TIME ZONE,
            metadata   JSONB,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, release_id)
        )
        """,
    ),
    # Canonical media block (ADR 0007): user_wantlists converges on the same
    # `media` column shape as the release tables and user_collections. The
    # scalar `format` column is retained as legacy provenance.
    (
        "user_wantlists.media column",
        "ALTER TABLE user_wantlists ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    # Native identity (ADR 0009): additive, nullable native catalog item.
    (
        "user_wantlists.gm_item_id column",
        "ALTER TABLE user_wantlists ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "idx_user_wantlists_user_id",
        "CREATE INDEX IF NOT EXISTS idx_user_wantlists_user_id ON user_wantlists (user_id)",
    ),
    (
        "idx_user_wantlists_release_id",
        "CREATE INDEX IF NOT EXISTS idx_user_wantlists_release_id ON user_wantlists (release_id)",
    ),
    (
        "idx_user_wantlists_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_user_wantlists_gm_item_id ON user_wantlists (gm_item_id)",
    ),
    # ------------------------------------------------------------------
    # Native identity (ADR 0009)
    #
    # GrooveMap mints its own UUID version 7 identifiers for five entities and
    # demotes every provider identifier to evidence in `provider_aliases`.
    # PostgreSQL 18 or newer is required, so `uuidv7()` is a standard facility and no
    # application-side identifier library is introduced.  These tables are
    # declared after `users`, `user_collections`, and `user_wantlists` because
    # they reference them.
    # ------------------------------------------------------------------
    (
        "catalog_items table",
        """
        CREATE TABLE IF NOT EXISTS catalog_items (
            id         UUID PRIMARY KEY DEFAULT uuidv7(),
            kind       TEXT NOT NULL CHECK (kind IN ('release', 'master', 'artist', 'label')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "artifacts table",
        """
        CREATE TABLE IF NOT EXISTS artifacts (
            id         UUID PRIMARY KEY DEFAULT uuidv7(),
            item_id    UUID NOT NULL REFERENCES catalog_items(id),
            created_by UUID REFERENCES users(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    # Every artifact on one catalog item.  The native-id merge (ADR 0009's
    # 2026-09-25 amendment) re-points an artifact on a superseded item to its
    # survivor, and catalog-api's dependents guard probes for one first, so the
    # reverse walk from an item must not be a sequential scan.
    (
        "idx_artifacts_item_id",
        "CREATE INDEX IF NOT EXISTS idx_artifacts_item_id ON artifacts (item_id)",
    ),
    # owned_copies makes the physical copy first class: it exists because a user
    # says it does, not because a provider listed it.  `collection_row_id` is the
    # optional back-link to the provider-keyed collection row, set to NULL rather
    # than cascading so the copy survives a collection resync.
    (
        "owned_copies table",
        """
        CREATE TABLE IF NOT EXISTS owned_copies (
            id                UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id           UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            artifact_id       UUID REFERENCES artifacts(id),
            item_id           UUID NOT NULL REFERENCES catalog_items(id),
            collection_row_id UUID REFERENCES user_collections(id) ON DELETE SET NULL,
            acquired_at       TIMESTAMPTZ,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_owned_copies_user_id",
        "CREATE INDEX IF NOT EXISTS idx_owned_copies_user_id ON owned_copies (user_id)",
    ),
    # At most one owned copy per collection row.  `collection_row_id` is nullable
    # and NULLs must stay distinct, so the uniqueness is a partial index rather
    # than a table constraint.
    (
        "idx_owned_copies_collection_row_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_owned_copies_collection_row_id ON owned_copies (collection_row_id) WHERE collection_row_id IS NOT NULL",
    ),
    # The same reverse walk as idx_artifacts_item_id, for the same guard and the
    # same merge re-point.
    (
        "idx_owned_copies_item_id",
        "CREATE INDEX IF NOT EXISTS idx_owned_copies_item_id ON owned_copies (item_id)",
    ),
    (
        "collection_snapshots table",
        """
        CREATE TABLE IF NOT EXISTS collection_snapshots (
            id           UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            taken_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            content_hash BYTEA NOT NULL,
            item_count   INTEGER NOT NULL,
            copy_ids     UUID[] NOT NULL
        )
        """,
    ),
    (
        "idx_collection_snapshots_user_taken_at",
        "CREATE INDEX IF NOT EXISTS idx_collection_snapshots_user_taken_at ON collection_snapshots (user_id, taken_at DESC)",
    ),
    # observations are user-captured evidence about a copy or an edition — a
    # matrix inscription, a grading, a purchase price — so at least one of the
    # two subjects must be present for the row to mean anything.
    (
        "observations table",
        """
        CREATE TABLE IF NOT EXISTS observations (
            id            UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            owned_copy_id UUID REFERENCES owned_copies(id) ON DELETE CASCADE,
            artifact_id   UUID REFERENCES artifacts(id),
            kind          TEXT NOT NULL,
            value         TEXT NOT NULL,
            source        TEXT NOT NULL,
            confidence    REAL,
            observed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT observations_subject_present CHECK (owned_copy_id IS NOT NULL OR artifact_id IS NOT NULL)
        )
        """,
    ),
    (
        "idx_observations_user_id",
        "CREATE INDEX IF NOT EXISTS idx_observations_user_id ON observations (user_id)",
    ),
    (
        "idx_observations_artifact_kind",
        "CREATE INDEX IF NOT EXISTS idx_observations_artifact_kind ON observations (artifact_id, kind)",
    ),
    # observations.owned_copy_id is a cascading foreign key: without an index a
    # delete of an owned copy scans every observation, and a copy's own
    # observations have no lookup path.
    (
        "idx_observations_owned_copy_id",
        "CREATE INDEX IF NOT EXISTS idx_observations_owned_copy_id ON observations (owned_copy_id)",
    ),
    # provider_aliases maps every external namespace — Discogs, MusicBrainz,
    # Wikidata, barcodes, catalogue numbers, ISRCs, matrix inscriptions — onto a
    # native id, with a validity interval so a provider merge or split is a new
    # row rather than an in-place rewrite.
    (
        "provider_aliases table",
        """
        CREATE TABLE IF NOT EXISTS provider_aliases (
            id          UUID PRIMARY KEY DEFAULT uuidv7(),
            provider    TEXT NOT NULL,
            entity_kind TEXT NOT NULL,
            external_id TEXT NOT NULL,
            native_id   UUID NOT NULL,
            valid_from  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            valid_to    TIMESTAMPTZ,
            confidence  REAL NOT NULL DEFAULT 1.0,
            source      TEXT NOT NULL DEFAULT 'catalog',
            asserted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    # The lookup-or-create key.  Uniqueness holds only over the currently valid
    # row, which is what makes a concurrent SELECT / INSERT ... ON CONFLICT DO
    # NOTHING / re-SELECT converge on one native id under any number of writers.
    (
        "idx_provider_aliases_provider_entity_kind_external_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_provider_aliases_provider_entity_kind_external_id "
        "ON provider_aliases (provider, entity_kind, external_id) WHERE valid_to IS NULL",
    ),
    (
        "idx_provider_aliases_native_id",
        "CREATE INDEX IF NOT EXISTS idx_provider_aliases_native_id ON provider_aliases (native_id)",
    ),
    # ------------------------------------------------------------------
    # Superseded catalog items (ADR 0009, 2026-09-25 amendment)
    #
    # When two native catalog items turn out to be one — an edition promotion
    # or a catalog re-attachment under ADR 0014 — the superseded item keeps its
    # `catalog_items` row, kind, and id, and a supersession row records that it
    # now resolves to the survivor.  This repository declares the shape only:
    # catalog-api writes every row, inside the ADR 0014 transaction that moves
    # the aliases, and enforces there that both items share a kind.  Declared
    # after `provider_aliases` because every object here references
    # `catalog_items` or `users`.
    # ------------------------------------------------------------------
    #
    # `cause` is closed at the two ADR 0014 causes; another joins only by
    # amendment.  `decision_ref` names what authorized the row — the `matching`
    # decision row for a promotion, the `admin_audit_log` entry for a
    # re-attachment run — so it is a bare UUID read against `cause`, not a
    # foreign key: it points at one of two tables, and `matching` is not built.
    #
    # Resolution is always one hop.  When B, which survives A, is superseded
    # into C, the writer closes A → B and opens A → C with `via_id` naming the
    # B → C row, so a revert of B → C can find and re-open exactly the rows it
    # compressed.  The writer also refuses a row whose two ids are equal; the
    # CHECK below makes that refusal the database's as well, since it needs no
    # other row to decide.
    (
        "catalog_item_supersessions table",
        """
        CREATE TABLE IF NOT EXISTS catalog_item_supersessions (
            id            UUID PRIMARY KEY DEFAULT uuidv7(),
            superseded_id UUID NOT NULL REFERENCES catalog_items(id),
            survivor_id   UUID NOT NULL REFERENCES catalog_items(id),
            cause         TEXT NOT NULL CHECK (cause IN ('edition_promotion', 'catalog_reattachment')),
            decision_ref  UUID NOT NULL,
            valid_from    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            valid_to      TIMESTAMPTZ,
            via_id        UUID REFERENCES catalog_item_supersessions(id),
            CONSTRAINT catalog_item_supersessions_distinct_items CHECK (superseded_id <> survivor_id)
        )
        """,
    ),
    # At most one current survivor per item, exactly as provider_aliases admits
    # at most one current native id per external id: history is kept by closing
    # rows, never by rewriting them.  It is also the one index probe resolution
    # costs.
    (
        "idx_catalog_item_supersessions_superseded_id",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_catalog_item_supersessions_superseded_id "
        "ON catalog_item_supersessions (superseded_id) WHERE valid_to IS NULL",
    ),
    # Chain compression finds every open row whose survivor is the item now
    # being superseded, and history reads walk the same column backwards.
    (
        "idx_catalog_item_supersessions_survivor_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_survivor_id ON catalog_item_supersessions (survivor_id)",
    ),
    # A revert closes every open row whose `via_id` is the reverted row.  Most
    # rows carry no `via_id`, so the index skips them.
    (
        "idx_catalog_item_supersessions_via_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_via_id ON catalog_item_supersessions (via_id) WHERE via_id IS NOT NULL",
    ),
    # The move ledger: one row per asserted reference a merge re-pointed, so a
    # revert moves back exactly the rows the merge moved and never a row created
    # against the survivor afterwards.  `from_item_id` and `to_item_id` record
    # what the row pointed at before and after; a revert moves a row back only
    # while it still points at `to_item_id`.  The alias-table caches are not
    # ledgered, because the alias table can always reproduce them.
    #
    # `user_id` is the owning user (an owned copy's `user_id`, an artifact's
    # `created_by`), so the ledger is personal data: the erasure procedure
    # deletes a user's rows by it and export includes them.  It is NULL only for
    # an artifact no user created, and deleting the user cascades here as it
    # does for every other user-owned table.  `row_id` names a row in one of two
    # tables, so it carries no foreign key; the owned copy or artifact itself is
    # never deleted by a merge.  The unique key admits a row once per merge, and
    # its leading column is what a revert's lookup by supersession probes.
    (
        "catalog_item_moves table",
        """
        CREATE TABLE IF NOT EXISTS catalog_item_moves (
            id              UUID PRIMARY KEY DEFAULT uuidv7(),
            supersession_id UUID NOT NULL REFERENCES catalog_item_supersessions(id),
            table_name      TEXT NOT NULL CHECK (table_name IN ('artifacts', 'owned_copies')),
            row_id          UUID NOT NULL,
            from_item_id    UUID NOT NULL REFERENCES catalog_items(id),
            to_item_id      UUID NOT NULL REFERENCES catalog_items(id),
            user_id         UUID REFERENCES users(id) ON DELETE CASCADE,
            moved_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT catalog_item_moves_supersession_row_key UNIQUE (supersession_id, table_name, row_id)
        )
        """,
    ),
    # common.identity deletes orphaned catalog_items, and each delete checks both
    # item columns here for a ledger row that still names the item; without an
    # index that check scans the whole ledger once per deleted item.
    (
        "idx_catalog_item_moves_from_item_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_from_item_id ON catalog_item_moves (from_item_id)",
    ),
    (
        "idx_catalog_item_moves_to_item_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_to_item_id ON catalog_item_moves (to_item_id)",
    ),
    (
        "idx_catalog_item_moves_user_id",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_moves_user_id ON catalog_item_moves (user_id)",
    ),
    # The published one-hop resolution: the current survivor of NATIVE_ID, or
    # NATIVE_ID itself when it is not currently superseded.  A function rather
    # than a view because resolution is defined for any native id, not only for
    # ids with a `catalog_items` row: `activity.impressions.item_id` and the
    # outcome endpoint record ids verbatim, and a view keyed on `catalog_items`
    # would drop an id it does not know or push the COALESCE back into every
    # reader, which is the rewrite publishing it once exists to prevent.  It is
    # one probe of the partial unique index above per call, point-wise for an
    # endpoint and per row in an analytics join over impressions.  EXECUTE is
    # granted to PUBLIC by default, and analytics-engine reads `activity` as the
    # same login that owns these tables, so no grant is declared.
    (
        "resolve_catalog_item function",
        """
        CREATE OR REPLACE FUNCTION public.resolve_catalog_item(native_id UUID)
        RETURNS UUID
        LANGUAGE sql
        STABLE
        STRICT
        PARALLEL SAFE
        AS $resolve_catalog_item$
            SELECT COALESCE(
                (
                    SELECT supersession.survivor_id
                    FROM public.catalog_item_supersessions AS supersession
                    WHERE supersession.superseded_id = native_id
                      AND supersession.valid_to IS NULL
                ),
                native_id
            )
        $resolve_catalog_item$
        """,
    ),
    # The Identity Ledger's dated link history: one row per change of a
    # MusicBrainz row's Discogs link.  `provider_aliases` and
    # `catalog_item_supersessions` stamp NOW() at write time, so neither can say
    # when a link changed.  Two writers fill this table and `dated_from` keeps
    # them apart: the one-time backfill from the MusicBrainz full export dates an
    # event by the row-id creation bound, which belongs to an older, since
    # replaced link for about 9% of rows, so it reads "dated from the
    # MusicBrainz full export"; the live load dates an event by its own
    # transaction.  `entity_kind` takes the values `provider_aliases` uses for
    # MusicBrainz rows (`artist`, `label`, `master`, `release`) and
    # `external_id` is the MBID as text, as it is there.  The Discogs ids are
    # BIGINT, the type of the `musicbrainz.*.discogs_*_id` columns.
    # `decision_ref` names the backfill run's `admin_audit_log` entry, so it is a
    # bare UUID and NULL for a load row.  No user data is stored.
    #
    # The CHECKs are closed at the one provider, the three events and the two
    # provenances; another joins only by amendment.  The before and after ids
    # must match the event: a link added has nothing before it, a link removed
    # nothing after it, and a link changed has both and they differ.  The unique
    # key is the idempotence key: a rerun of the same backfill or load inserts
    # the same rows, and `ON CONFLICT DO NOTHING` makes the rerun a no-op.
    (
        "identity_link_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_link_events (
            id                UUID PRIMARY KEY DEFAULT uuidv7(),
            provider          TEXT NOT NULL CHECK (provider = 'musicbrainz'),
            entity_kind       TEXT NOT NULL,
            external_id       TEXT NOT NULL,
            event             TEXT NOT NULL CHECK (event IN ('link_added', 'link_changed', 'link_removed')),
            discogs_id_before BIGINT,
            discogs_id_after  BIGINT,
            event_at          TIMESTAMPTZ NOT NULL,
            dated_from        TEXT NOT NULL CHECK (dated_from IN ('musicbrainz_fullexport', 'groovemap_load')),
            source_ref        TEXT NOT NULL,
            decision_ref      UUID,
            recorded_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT identity_link_events_link_matches_event CHECK (
                (event = 'link_added' AND discogs_id_before IS NULL AND discogs_id_after IS NOT NULL)
                OR (event = 'link_removed' AND discogs_id_before IS NOT NULL AND discogs_id_after IS NULL)
                OR (event = 'link_changed' AND discogs_id_before IS NOT NULL AND discogs_id_after IS NOT NULL
                    AND discogs_id_before <> discogs_id_after)
            ),
            CONSTRAINT identity_link_events_idempotence_key
                UNIQUE (dated_from, source_ref, provider, entity_kind, external_id, event, event_at)
        )
        """,
    ),
    # One row's history in order, and the ledger's per-month reads by date.
    (
        "idx_identity_link_events_entity_event_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_link_events_entity_event_at ON identity_link_events (provider, entity_kind, external_id, event_at)",
    ),
    (
        "idx_identity_link_events_event_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_link_events_event_at ON identity_link_events (event_at)",
    ),
    (
        "sync_history table",
        """
        CREATE TABLE IF NOT EXISTS sync_history (
            id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id       UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            sync_type     VARCHAR(50) NOT NULL,
            status        VARCHAR(50) NOT NULL DEFAULT 'pending',
            items_synced  INTEGER,
            pages_fetched INTEGER,
            error_message TEXT,
            started_at    TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            completed_at  TIMESTAMP WITH TIME ZONE
        )
        """,
    ),
    (
        "idx_sync_history_user_started",
        "CREATE INDEX IF NOT EXISTS idx_sync_history_user_started ON sync_history (user_id, started_at DESC)",
    ),
    (
        "idx_sync_history_running",
        "CREATE INDEX IF NOT EXISTS idx_sync_history_running ON sync_history (user_id) WHERE status = 'running'",
    ),
    (
        "extraction_history",
        """
        CREATE TABLE IF NOT EXISTS extraction_history (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            triggered_by UUID NOT NULL REFERENCES users(id),
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            started_at TIMESTAMP WITH TIME ZONE,
            completed_at TIMESTAMP WITH TIME ZONE,
            record_counts JSONB,
            error_message TEXT,
            extractor_version VARCHAR(50),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_extraction_history_status",
        "CREATE INDEX IF NOT EXISTS idx_extraction_history_status ON extraction_history(status)",
    ),
    (
        "idx_extraction_history_created_at",
        "CREATE INDEX IF NOT EXISTS idx_extraction_history_created_at ON extraction_history(created_at DESC)",
    ),
    # Which extractor a run went to. Nullable with no default and no backfill:
    # rows written before the column existed keep NULL, meaning "not recorded".
    (
        "extraction_history.source column",
        "ALTER TABLE extraction_history ADD COLUMN IF NOT EXISTS source VARCHAR(20)",
    ),
    (
        "extraction_history.source check",
        """DO $eh_source$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint c
                JOIN pg_class t ON t.oid = c.conrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = 'public'
                  AND t.relname = 'extraction_history'
                  AND c.conname = 'extraction_history_source_check'
            ) THEN
                ALTER TABLE extraction_history
                    ADD CONSTRAINT extraction_history_source_check
                    CHECK (source IN ('discogs', 'musicbrainz'));
            END IF;
        END
        $eh_source$""",
    ),
    (
        "idx_extraction_history_source_created_at",
        "CREATE INDEX IF NOT EXISTS idx_extraction_history_source_created_at ON extraction_history (source, created_at DESC)",
    ),
    # Retired (ADR 0018): the operations console reads queue and service-health
    # history from VictoriaMetrics, so the collector that wrote these two tables
    # is gone. Dropping the table takes its index with it. Historical rows are
    # not migrated; VictoriaMetrics already holds the same series.
    (
        "queue_metrics table retired",
        "DROP TABLE IF EXISTS queue_metrics",
    ),
    (
        "service_health_metrics table retired",
        "DROP TABLE IF EXISTS service_health_metrics",
    ),
    (
        "admin_audit_log table",
        """
        CREATE TABLE IF NOT EXISTS admin_audit_log (
            id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            admin_id   UUID NOT NULL REFERENCES users(id),
            action     VARCHAR(100) NOT NULL,
            target     VARCHAR(255),
            details    JSONB,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_admin_audit_log_created_at",
        "CREATE INDEX IF NOT EXISTS idx_admin_audit_log_created_at ON admin_audit_log (created_at DESC)",
    ),
    (
        "idx_admin_audit_log_admin_id",
        "CREATE INDEX IF NOT EXISTS idx_admin_audit_log_admin_id ON admin_audit_log (admin_id)",
    ),
    # The loader family's durable, version-keyed extraction latch (bead
    # gm-discogs-sql-loader-2eg.3): one row per (loader, extraction), recording
    # which of a loader's entity types have signalled `extraction_complete` and
    # whether that loader's derived-relation refresh pass has completed for it.
    # Written before the delivery is acked so a restart resumes collection
    # instead of losing already-collected signals.
    #
    # Declared here rather than by a runtime CREATE TABLE in a loader because
    # this repository is the sole DDL issuer (see docs/architecture.md and
    # contracts/persistence/v1/compatibility.json). discogs-sql-loader probes
    # `information_schema` at startup for `public.loader_extraction_latch` in
    # its `tableinator/extraction_latch.py`, requires the `loader` column
    # (its `REQUIRED_COLUMNS`) and the other columns below at their exact
    # `information_schema` types, and scopes every statement to
    # `loader = 'discogs'` — which is why the column is declared here rather
    # than omitted. It also verifies via `pg_constraint` that a PRIMARY KEY
    # or UNIQUE constraint spans exactly (loader, version); a bare unique
    # index is declined by design.
    # The relation is named for the loader family, not for one loader, so
    # musicbrainz-sql-loader can write `loader = 'musicbrainz'` rows into the
    # same relation when it adopts the pattern; see docs/architecture.md.
    (
        "loader_extraction_latch table",
        """
        CREATE TABLE IF NOT EXISTS loader_extraction_latch (
            loader       TEXT NOT NULL,
            version      TEXT NOT NULL,
            signals      TEXT[] NOT NULL DEFAULT '{}',
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            refreshed_at TIMESTAMPTZ,
            CONSTRAINT loader_extraction_latch_pkey PRIMARY KEY (loader, version)
        )
        """,
    ),
    # Existing latch rows predate the durable scheduler and have no generation.
    # The later loader cutover must reconcile them before it acknowledges a
    # terminal signal; making this nullable preserves the existing writer and
    # its startup probe during the additive schema rollout.
    (
        "loader_extraction_latch generation column",
        "ALTER TABLE loader_extraction_latch ADD COLUMN IF NOT EXISTS generation BIGINT",
    ),
    # The entity types whose stale-row purge this extraction vetoed. A loader's own
    # memory cannot hold this: dumps are a month apart, so a count of consecutive
    # vetoes has to outlive every restart between them. A constant default adds the
    # column without a table rewrite, and existing rows read as no veto recorded.
    (
        "loader_extraction_latch purge_vetoed column",
        "ALTER TABLE loader_extraction_latch ADD COLUMN IF NOT EXISTS purge_vetoed TEXT[] NOT NULL DEFAULT '{}'",
    ),
    (
        "idx_loader_extraction_latch_generation",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_loader_extraction_latch_generation ON loader_extraction_latch (loader, generation) WHERE generation IS NOT NULL",
    ),
    (
        "idx_loader_extraction_latch_job_generation",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_loader_extraction_latch_job_generation ON loader_extraction_latch (loader, version, generation)",
    ),
    # Lock one row per loader before advancing its generation at the FIRST
    # accepted signal of a new extraction. The refresh worker locks this same
    # row immediately before commit and compares its generation with the job's.
    # A later extraction can therefore fence an older in-flight pass.
    (
        "loader_derived_refresh_cursor table",
        """
        CREATE TABLE IF NOT EXISTS loader_derived_refresh_cursor (
            loader             TEXT PRIMARY KEY,
            generation         BIGINT NOT NULL DEFAULT 0 CHECK (generation >= 0),
            version            TEXT,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT loader_derived_refresh_cursor_version_check
                CHECK ((generation = 0 AND version IS NULL) OR (generation > 0 AND version IS NOT NULL))
        )
        """,
    ),
    # This is storage, not a queue trigger. The future loader creates a pending
    # row in the same transaction as the fourth signal, then a scanner claims
    # due rows with FOR UPDATE SKIP LOCKED. The lease epoch/token and cursor
    # generation must both match before the refresh+stamp+completion commit.
    (
        "loader_derived_refresh_job table",
        """
        CREATE TABLE IF NOT EXISTS loader_derived_refresh_job (
            loader           TEXT NOT NULL,
            version          TEXT NOT NULL,
            generation       BIGINT NOT NULL CHECK (generation > 0),
            state            TEXT NOT NULL DEFAULT 'pending'
                             CHECK (state IN ('pending', 'leased', 'retry', 'completed', 'superseded')),
            attempt_count    INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            next_attempt_at  TIMESTAMPTZ DEFAULT NOW(),
            lease_owner      TEXT,
            lease_token      UUID,
            lease_epoch      BIGINT NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
            lease_expires_at TIMESTAMPTZ,
            last_error       TEXT CHECK (last_error IS NULL OR char_length(last_error) <= 1024),
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at       TIMESTAMPTZ,
            completed_at     TIMESTAMPTZ,
            superseded_at    TIMESTAMPTZ,
            CONSTRAINT loader_derived_refresh_job_pkey PRIMARY KEY (loader, version),
            CONSTRAINT loader_derived_refresh_job_generation_key UNIQUE (loader, generation),
            CONSTRAINT loader_derived_refresh_job_latch_fkey
                FOREIGN KEY (loader, version, generation) REFERENCES loader_extraction_latch (loader, version, generation),
            CONSTRAINT loader_derived_refresh_job_lease_check CHECK (
                (state = 'leased' AND lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL
                 AND next_attempt_at IS NULL)
                OR (state <> 'leased' AND lease_owner IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL)
            ),
            CONSTRAINT loader_derived_refresh_job_due_check CHECK (
                (state IN ('pending', 'retry') AND next_attempt_at IS NOT NULL)
                OR (state IN ('leased', 'completed', 'superseded') AND next_attempt_at IS NULL)
            )
        )
        """,
    ),
    (
        "idx_loader_derived_refresh_job_due",
        "CREATE INDEX IF NOT EXISTS idx_loader_derived_refresh_job_due ON loader_derived_refresh_job (next_attempt_at, loader, generation) WHERE state IN ('pending', 'retry')",
    ),
    (
        "idx_loader_derived_refresh_job_lease_expiry",
        "CREATE INDEX IF NOT EXISTS idx_loader_derived_refresh_job_lease_expiry ON loader_derived_refresh_job (lease_expires_at, loader, generation) WHERE state = 'leased'",
    ),
]


# Insights tables — precomputed analytics stored in a dedicated schema.
# All tables include computed_at for cache freshness checks.
_INSIGHTS_TABLES: list[tuple[str, str]] = [
    (
        "insights schema",
        "CREATE SCHEMA IF NOT EXISTS insights",
    ),
    (
        "insights.artist_centrality table",
        """
        CREATE TABLE IF NOT EXISTS insights.artist_centrality (
            rank            INT NOT NULL,
            artist_id       TEXT NOT NULL,
            artist_name     TEXT NOT NULL,
            edge_count      BIGINT NOT NULL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (rank)
        )
        """,
    ),
    (
        "insights.genre_trends table",
        """
        CREATE TABLE IF NOT EXISTS insights.genre_trends (
            genre           TEXT NOT NULL,
            decade          INT NOT NULL,
            release_count   BIGINT NOT NULL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (genre, decade)
        )
        """,
    ),
    (
        "insights.label_longevity table",
        """
        CREATE TABLE IF NOT EXISTS insights.label_longevity (
            rank            INT NOT NULL,
            label_id        TEXT NOT NULL,
            label_name      TEXT NOT NULL,
            first_year      INT NOT NULL,
            last_year       INT,
            years_active    INT NOT NULL,
            total_releases  BIGINT NOT NULL,
            peak_decade     INT,
            still_active    BOOLEAN NOT NULL DEFAULT FALSE,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (rank)
        )
        """,
    ),
    # Placeholder labels (such as Not On Label) are stored after the real labels, which keep ranks 1..N;
    # a constant default makes this a catalog-only change on a populated table, and old writers keep FALSE.
    (
        "insights.label_longevity is_placeholder column",
        "ALTER TABLE insights.label_longevity ADD COLUMN IF NOT EXISTS is_placeholder BOOLEAN NOT NULL DEFAULT FALSE",
    ),
    (
        "insights.monthly_anniversaries table",
        """
        CREATE TABLE IF NOT EXISTS insights.monthly_anniversaries (
            master_id       TEXT NOT NULL,
            title           TEXT NOT NULL,
            artist_name     TEXT,
            release_year    INT NOT NULL,
            anniversary     INT NOT NULL,
            computed_month  INT NOT NULL,
            computed_year   INT NOT NULL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (master_id, computed_year, computed_month)
        )
        """,
    ),
    (
        "insights.data_completeness table",
        """
        CREATE TABLE IF NOT EXISTS insights.data_completeness (
            entity_type     TEXT NOT NULL,
            total_count     BIGINT NOT NULL,
            with_image      BIGINT NOT NULL DEFAULT 0,
            with_year       BIGINT NOT NULL DEFAULT 0,
            with_country    BIGINT NOT NULL DEFAULT 0,
            with_genre      BIGINT NOT NULL DEFAULT 0,
            completeness_pct NUMERIC(5,2) DEFAULT 0,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (entity_type)
        )
        """,
    ),
    (
        "insights.release_rarity table",
        """
        CREATE TABLE IF NOT EXISTS insights.release_rarity (
            release_id      BIGINT PRIMARY KEY,
            title           TEXT,
            artist_name     TEXT,
            year            INTEGER,
            rarity_score    REAL NOT NULL,
            tier            TEXT NOT NULL,
            hidden_gem_score REAL,
            pressing_scarcity REAL,
            label_catalog   REAL,
            format_rarity   REAL,
            temporal_scarcity REAL,
            graph_isolation REAL,
            collection_prevalence REAL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_release_rarity_score",
        "CREATE INDEX IF NOT EXISTS idx_release_rarity_score ON insights.release_rarity (rarity_score DESC)",
    ),
    (
        "idx_release_rarity_tier",
        "CREATE INDEX IF NOT EXISTS idx_release_rarity_tier ON insights.release_rarity (tier)",
    ),
    (
        "idx_release_rarity_gem",
        _drop_unread_index("insights.idx_release_rarity_gem"),
    ),
    # The tier browse catalog-api serves is WHERE tier = $1 ORDER BY rarity_score DESC,
    # release_id (release_id ascending, as the route writes it). The index matches that
    # order exactly: with release_id descending, a page inside a tie group has to sort
    # the whole group, and the writer rounds scores to 0.1, so a tie group can hold tens
    # of thousands of rows (about 12 ms against 0.7 ms for a 20-row read).
    #
    # The keyset page is not a row-wise `<`, which cannot express a descending score
    # with an ascending id; it is
    #   tier = $1 AND rarity_score <= $2::real AND (rarity_score < $2::real OR release_id > $3)
    # where the first score term is the seek into the index and the second the exact
    # boundary. The cursor score must be cast to real: rarity_score is REAL, and a
    # float8 cursor does not equal the stored value it came from, so the page boundary
    # would repeat rows. idx_release_rarity_tier (tier) is now a prefix of this index. It is
    # left in place: no bead has measured it as unused, and retiring it needs that evidence.
    (
        "idx_release_rarity_tier_score",
        "CREATE INDEX IF NOT EXISTS idx_release_rarity_tier_score ON insights.release_rarity (tier, rarity_score DESC, release_id)",
    ),
    (
        "insights.community_counts table",
        """
        CREATE TABLE IF NOT EXISTS insights.community_counts (
            release_id      BIGINT PRIMARY KEY,
            have_count      INTEGER NOT NULL DEFAULT 0,
            want_count      INTEGER NOT NULL DEFAULT 0,
            fetched_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    (
        "idx_community_counts_fetched",
        "CREATE INDEX IF NOT EXISTS idx_community_counts_fetched ON insights.community_counts (fetched_at)",
    ),
    (
        "insights.computation_log table",
        """
        CREATE TABLE IF NOT EXISTS insights.computation_log (
            id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            insight_type    TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'running',
            started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at    TIMESTAMPTZ,
            rows_affected   BIGINT,
            error_message   TEXT,
            duration_ms     BIGINT
        )
        """,
    ),
    (
        "idx_computation_log_type_started",
        "CREATE INDEX IF NOT EXISTS idx_computation_log_type_started ON insights.computation_log (insight_type, started_at DESC)",
    ),
    (
        "insights.activity_summary table",
        """
        CREATE TABLE IF NOT EXISTS insights.activity_summary (
            summary_date        DATE NOT NULL,
            dimension           TEXT NOT NULL CHECK (dimension IN ('event_type', 'policy_id')),
            dimension_key       TEXT NOT NULL,
            record_count        BIGINT NOT NULL,
            subject_count       BIGINT NOT NULL,
            candidate_set_count BIGINT,
            computed_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (summary_date, dimension, dimension_key)
        )
        """,
    ),
    (
        "idx_activity_summary_date",
        "CREATE INDEX IF NOT EXISTS idx_activity_summary_date ON insights.activity_summary (summary_date DESC)",
    ),
    # Genre Atlas (gm-design-4804): analytics-engine precomputes the style
    # lifecycle and the monthly atlas layout, like genre_trends. The layout tables keep
    # prior months so the next run can pin its ring order and sector frames to the
    # previous frame.
    (
        "insights.style_year_counts table",
        """
        CREATE TABLE IF NOT EXISTS insights.style_year_counts (
            style           TEXT NOT NULL,
            year            INT NOT NULL,
            release_count   BIGINT NOT NULL CHECK (release_count >= 0),
            master_count    BIGINT NOT NULL CHECK (master_count >= 0),
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (style, year)
        )
        """,
    ),
    (
        "insights.genre_year_counts table",
        """
        CREATE TABLE IF NOT EXISTS insights.genre_year_counts (
            genre           TEXT NOT NULL,
            year            INT NOT NULL,
            release_count   BIGINT NOT NULL CHECK (release_count >= 0),
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (genre, year)
        )
        """,
    ),
    (
        "insights.style_parents table",
        """
        CREATE TABLE IF NOT EXISTS insights.style_parents (
            style           TEXT NOT NULL,
            genre           TEXT NOT NULL,
            share           DOUBLE PRECISION NOT NULL CHECK (share > 0 AND share <= 1),
            is_dominant     BOOLEAN NOT NULL DEFAULT FALSE,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (style, genre)
        )
        """,
    ),
    (
        "idx_style_parents_one_dominant",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_style_parents_one_dominant ON insights.style_parents (style) WHERE is_dominant",
    ),
    # The genre ring: one row per genre per month, carrying the frame the next
    # monthly run pins to. Angles are radians and a sector may wrap past 2*pi, so
    # sector_end is not constrained against sector_start. x and y are in the
    # layout's unit plane.
    (
        "insights.genre_atlas_sectors table",
        """
        CREATE TABLE IF NOT EXISTS insights.genre_atlas_sectors (
            month           DATE NOT NULL CHECK (EXTRACT(DAY FROM month) = 1),
            genre           TEXT NOT NULL,
            ring_order      INT NOT NULL,
            sector_start    DOUBLE PRECISION NOT NULL,
            sector_end      DOUBLE PRECISION NOT NULL,
            x               DOUBLE PRECISION NOT NULL,
            y               DOUBLE PRECISION NOT NULL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (month, genre)
        )
        """,
    ),
    # Style placements inside their host sector. `genre` is the dominant parent
    # for a style row and the secondary parent for a ghost copy.
    (
        "insights.style_atlas_layout table",
        """
        CREATE TABLE IF NOT EXISTS insights.style_atlas_layout (
            month           DATE NOT NULL CHECK (EXTRACT(DAY FROM month) = 1),
            node_kind       TEXT NOT NULL CHECK (node_kind IN ('style', 'ghost')),
            style           TEXT NOT NULL,
            genre           TEXT NOT NULL,
            x               DOUBLE PRECISION NOT NULL,
            y               DOUBLE PRECISION NOT NULL,
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (month, node_kind, style, genre)
        )
        """,
    ),
    # The master plane's landmark masters: up to 25 per style, ranked 1 to 25. The
    # (style, rank) key keeps a style's ranks distinct.
    (
        "insights.style_landmark_masters table",
        """
        CREATE TABLE IF NOT EXISTS insights.style_landmark_masters (
            style           TEXT NOT NULL,
            master_id       TEXT NOT NULL,
            title           TEXT NOT NULL,
            year            INT,
            release_count   BIGINT NOT NULL CHECK (release_count >= 0),
            rank            INT NOT NULL CHECK (rank BETWEEN 1 AND 25),
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (style, master_id),
            UNIQUE (style, rank)
        )
        """,
    ),
    # Lateral co-tag edges for the Genre Atlas: the top 25 other styles that share
    # releases with a style, ranked 1 to 25. A style is never its own co-tag.
    (
        "insights.style_cotags table",
        """
        CREATE TABLE IF NOT EXISTS insights.style_cotags (
            style           TEXT NOT NULL,
            other           TEXT NOT NULL,
            release_count   BIGINT NOT NULL CHECK (release_count >= 0),
            rank            INT NOT NULL CHECK (rank BETWEEN 1 AND 25),
            computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (style, other),
            UNIQUE (style, rank),
            CHECK (style <> other)
        )
        """,
    ),
    (
        "idx_anniversaries_month_year",
        "CREATE INDEX IF NOT EXISTS idx_anniversaries_month_year ON insights.monthly_anniversaries (computed_year, computed_month)",
    ),
    (
        "idx_genre_trends_genre",
        "CREATE INDEX IF NOT EXISTS idx_genre_trends_genre ON insights.genre_trends (genre)",
    ),
    (
        "insights.release_rarity add collection_prevalence",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS collection_prevalence REAL",
    ),
    # Media-neutral rarity (ADR 0007): the descriptor-keyed format_rarity signal
    # is retained, and rarity gains a medium-keyed signal plus the per-family
    # breakdown so a filtered or family-scoped score can be reconstructed.
    (
        "insights.release_rarity add media_families",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS media_families JSONB",
    ),
    (
        "insights.release_rarity add family_signals",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS family_signals JSONB",
    ),
    (
        "insights.release_rarity add medium_rarity",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS medium_rarity REAL",
    ),
    # The label and artist a release belongs to, so a label's or artist's rarity page and its exact total
    # come from one statement over this table, instead of shipping every release id from Neo4j to
    # Postgres. Nullable with no default, so adding them rewrites nothing; the rarity writer fills them.
    # A GIN index answers `label_ids @> ARRAY[$1]::bigint[]`.
    (
        "insights.release_rarity add label_ids",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS label_ids BIGINT[]",
    ),
    (
        "insights.release_rarity add artist_ids",
        "ALTER TABLE insights.release_rarity ADD COLUMN IF NOT EXISTS artist_ids BIGINT[]",
    ),
    (
        "idx_release_rarity_label_ids",
        "CREATE INDEX IF NOT EXISTS idx_release_rarity_label_ids ON insights.release_rarity USING gin (label_ids)",
    ),
    (
        "idx_release_rarity_artist_ids",
        "CREATE INDEX IF NOT EXISTS idx_release_rarity_artist_ids ON insights.release_rarity USING gin (artist_ids)",
    ),
    # NULL means the entity has no scorable field (artists and labels once images left the score,
    # because Discogs dumps carry none), which a stored 0 would misreport as a score. Existing
    # databases converge here; the guard makes it a no-op, and lock-free, once the column is nullable.
    # Expand phase: every row already written stays valid, and a writer that still supplies a
    # number is unaffected. See contracts/README.md for the order consumers move in.
    (
        "insights.data_completeness completeness_pct nullable",
        """DO $data_completeness_nullable$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'insights' AND table_name = 'data_completeness'
                  AND column_name = 'completeness_pct' AND is_nullable = 'NO'
            ) THEN
                ALTER TABLE insights.data_completeness ALTER COLUMN completeness_pct DROP NOT NULL;
            END IF;
        END
        $data_completeness_nullable$
        """,
    ),
]


# First-party activity (ADR 0010) — the append-only behavioural record.
#
# Both behavioural tables are range-partitioned by month on `occurred_at`, so
# retention and archival act on whole partitions rather than on row deletes, and
# both are immutable by construction: a BEFORE UPDATE OR DELETE trigger raises
# unless the session-local `groovemap.erasure` setting is on, which only the
# erasure procedure sets.  Events and impressions reference the pseudonymous
# `subject_id` and never the user id, so the behavioural tables can be read and
# joined without carrying account identity, and the link is one row to remove.
#
# Declared after the user-owned tables because `activity.user_subjects` and
# `activity.consent_grants` reference `users(id)`.
_ACTIVITY_STATEMENTS: list[tuple[str, str]] = [
    (
        "activity schema",
        "CREATE SCHEMA IF NOT EXISTS activity",
    ),
    # The pseudonym link.  Removing this single row is what makes an erased
    # subject unre-associable with the account it belonged to.
    (
        "activity.user_subjects table",
        """
        CREATE TABLE IF NOT EXISTS activity.user_subjects (
            user_id    UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            subject_id UUID NOT NULL UNIQUE DEFAULT uuidv7(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
    ),
    # Per-purpose consent, drawn from exactly the two purposes published in
    # taxonomy/events/v1.  A revocation sets `revoked_at` rather than deleting
    # the grant, so the history stays reconstructible.
    (
        "activity.consent_grants table",
        """
        CREATE TABLE IF NOT EXISTS activity.consent_grants (
            id         UUID PRIMARY KEY DEFAULT uuidv7(),
            user_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            purpose    TEXT NOT NULL CHECK (purpose IN ('product_analytics', 'model_training')),
            granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            revoked_at TIMESTAMPTZ
        )
        """,
    ),
    (
        "idx_activity_consent_grants_user_purpose",
        "CREATE INDEX IF NOT EXISTS idx_activity_consent_grants_user_purpose ON activity.consent_grants (user_id, purpose)",
    ),
    # The typed event envelope.  `occurred_at` and `recorded_at` are split so a
    # late or replayed write stays honest.  The unique key here is scoped to the
    # occurrence time because the uniqueness of a partitioned table must include
    # its partition key, so on its own it cannot see a retry stamped a moment
    # later; activity.event_idempotency below is what dedupes across occurrence
    # times and partitions.  This key stays because writers name it in
    # `ON CONFLICT (occurred_at, idempotency_key)`.  `consent_purposes` is
    # snapshotted at write, so an old row stays interpretable without
    # reconstructing the grant history.
    (
        "activity.events table",
        """
        CREATE TABLE IF NOT EXISTS activity.events (
            event_id         UUID NOT NULL DEFAULT uuidv7(),
            event_type       TEXT NOT NULL,
            schema_version   SMALLINT NOT NULL,
            subject_id       UUID NOT NULL,
            session_id       UUID,
            occurred_at      TIMESTAMPTZ NOT NULL,
            recorded_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            producer         TEXT NOT NULL,
            consent_purposes TEXT[] NOT NULL,
            model_version    TEXT,
            feature_version  TEXT,
            idempotency_key  TEXT NOT NULL,
            payload          JSONB NOT NULL DEFAULT '{}',
            PRIMARY KEY (occurred_at, event_id),
            UNIQUE (occurred_at, idempotency_key)
        ) PARTITION BY RANGE (occurred_at)
        """,
    ),
    # A DEFAULT partition means an insert never fails for a missing month; the
    # writer calls ensure_month_partition() below to land the row in its own.
    (
        "activity.events_default partition",
        "CREATE TABLE IF NOT EXISTS activity.events_default PARTITION OF activity.events DEFAULT",
    ),
    (
        "idx_activity_events_subject_occurred_at",
        "CREATE INDEX IF NOT EXISTS idx_activity_events_subject_occurred_at ON activity.events (subject_id, occurred_at DESC)",
    ),
    (
        "idx_activity_events_type_occurred_at",
        "CREATE INDEX IF NOT EXISTS idx_activity_events_type_occurred_at ON activity.events (event_type, occurred_at DESC)",
    ),
    # What a shown recommendation needs for later offline evaluation.
    # `policy_id`, `candidate_set_id`, `position`, and `propensity` describe the
    # decision as it was made and cannot be recovered afterwards from the
    # catalog or from the outcome; everything else about an impression can.
    # Outcomes are events carrying the impression id, never columns here, which
    # is what keeps the row immutable while one impression accrues several.
    (
        "activity.impressions table",
        """
        CREATE TABLE IF NOT EXISTS activity.impressions (
            impression_id    UUID NOT NULL DEFAULT uuidv7(),
            subject_id       UUID NOT NULL,
            surface          TEXT NOT NULL,
            policy_id        TEXT NOT NULL,
            candidate_set_id UUID NOT NULL,
            position         INTEGER NOT NULL,
            item_id          UUID NOT NULL,
            score            REAL,
            propensity       REAL,
            request_id       UUID,
            occurred_at      TIMESTAMPTZ NOT NULL,
            recorded_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            consent_purposes TEXT[] NOT NULL,
            PRIMARY KEY (occurred_at, impression_id)
        ) PARTITION BY RANGE (occurred_at)
        """,
    ),
    (
        "activity.impressions_default partition",
        "CREATE TABLE IF NOT EXISTS activity.impressions_default PARTITION OF activity.impressions DEFAULT",
    ),
    (
        "idx_activity_impressions_subject_occurred_at",
        "CREATE INDEX IF NOT EXISTS idx_activity_impressions_subject_occurred_at ON activity.impressions (subject_id, occurred_at DESC)",
    ),
    (
        "idx_activity_impressions_candidate_set_id",
        "CREATE INDEX IF NOT EXISTS idx_activity_impressions_candidate_set_id ON activity.impressions (candidate_set_id)",
    ),
    # Partition creation is owned here and invoked by the writer before insert,
    # so a write into a month that has no partition creates it rather than
    # failing.  The partition name is built with format()'s %I so the identifier
    # is quoted rather than interpolated, and the bounds with %L.
    (
        "activity.ensure_month_partition function",
        """
        CREATE OR REPLACE FUNCTION activity.ensure_month_partition(table_name TEXT, month DATE)
        RETURNS TEXT
        LANGUAGE plpgsql
        AS $ensure_month_partition$
        DECLARE
            month_start    DATE := date_trunc('month', month)::DATE;
            month_end      DATE := (date_trunc('month', month) + INTERVAL '1 month')::DATE;
            partition_name TEXT := format('%s_y%sm%s', table_name, to_char(month_start, 'YYYY'), to_char(month_start, 'MM'));
        BEGIN
            EXECUTE format(
                'CREATE TABLE IF NOT EXISTS activity.%I PARTITION OF activity.%I FOR VALUES FROM (%L) TO (%L)',
                partition_name,
                table_name,
                month_start,
                month_end
            );
            RETURN partition_name;
        END
        $ensure_month_partition$
        """,
    ),
    # Immutability is a property of the database, not a convention the
    # application is trusted to keep: a mistaken migration or an ad hoc session
    # cannot quietly rewrite history.  Only the erasure procedure sets
    # `groovemap.erasure`, and it is session-local, so the bypass never leaks
    # past the transaction that opened it.
    (
        "activity.reject_mutation function",
        """
        CREATE OR REPLACE FUNCTION activity.reject_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $reject_mutation$
        BEGIN
            IF current_setting('groovemap.erasure', true) = 'on' THEN
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;
                END IF;
                RETURN NEW;
            END IF;
            RAISE EXCEPTION
                '%.% is append-only: % is rejected unless groovemap.erasure is on',
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'restrict_violation';
        END
        $reject_mutation$
        """,
    ),
    # Row-level triggers declared on a partitioned table apply to every existing
    # partition and are cloned onto partitions created later, so
    # ensure_month_partition() cannot mint an unprotected month.
    (
        "activity.events reject_mutation trigger",
        """
        CREATE OR REPLACE TRIGGER activity_events_reject_mutation
            BEFORE UPDATE OR DELETE ON activity.events
            FOR EACH ROW EXECUTE FUNCTION activity.reject_mutation()
        """,
    ),
    (
        "activity.impressions reject_mutation trigger",
        """
        CREATE OR REPLACE TRIGGER activity_impressions_reject_mutation
            BEFORE UPDATE OR DELETE ON activity.impressions
            FOR EACH ROW EXECUTE FUNCTION activity.reject_mutation()
        """,
    ),
    # Event idempotency across partitions.  The events table's own unique key
    # has to include the partition key, so it can only see a retry that carries
    # the original's exact `occurred_at`; a retry stamped a second, a minute, or
    # a month later is a different key, and in a different partition.  This
    # table is not partitioned, so its primary key spans every month: one row
    # per (subject, idempotency key), naming the event that holds it.  The
    # primary key leads with `subject_id`, so a subject's keys are one index
    # range, and the `occurred_at` index serves the retention purge below.
    # TRUNCATE fires no row trigger, here as on activity.events.
    (
        "activity.event_idempotency table",
        """
        CREATE TABLE IF NOT EXISTS activity.event_idempotency (
            subject_id      UUID NOT NULL,
            idempotency_key TEXT NOT NULL,
            event_id        UUID NOT NULL,
            occurred_at     TIMESTAMPTZ NOT NULL,
            recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (subject_id, idempotency_key)
        )
        """,
    ),
    (
        "idx_activity_event_idempotency_occurred_at",
        "CREATE INDEX IF NOT EXISTS idx_activity_event_idempotency_occurred_at ON activity.event_idempotency (occurred_at)",
    ),
    # A key is as immutable as the event it names: while that event is stored,
    # UPDATE and DELETE are rejected unless `groovemap.erasure` is on, exactly as
    # on activity.events.  A key whose event is not stored (its partition was
    # dropped, or a racing insert under another subject's occurrence key never
    # stored it) rewrites no history, so it may be moved onto a new event by the
    # claim or removed by the purge and the subject release below.
    (
        "activity.reject_key_mutation function",
        """
        CREATE OR REPLACE FUNCTION activity.reject_key_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $reject_key_mutation$
        BEGIN
            IF current_setting('groovemap.erasure', true) = 'on' OR NOT EXISTS (
                SELECT 1
                FROM activity.events AS stored
                WHERE stored.occurred_at = OLD.occurred_at
                  AND stored.event_id = OLD.event_id
            ) THEN
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;
                END IF;
                RETURN NEW;
            END IF;
            RAISE EXCEPTION
                '%.% is append-only while the event a key names is stored: % is rejected unless groovemap.erasure is on',
                TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP
                USING ERRCODE = 'restrict_violation';
        END
        $reject_key_mutation$
        """,
    ),
    (
        "activity.event_idempotency reject_mutation trigger",
        """
        CREATE OR REPLACE TRIGGER activity_event_idempotency_reject_mutation
            BEFORE UPDATE OR DELETE ON activity.event_idempotency
            FOR EACH ROW EXECUTE FUNCTION activity.reject_key_mutation()
        """,
    ),
    # The claim, run by a BEFORE INSERT row trigger on activity.events.  A key
    # is held only by an event that is stored, and a held key skips the row:
    # the trigger returns NULL, so the retry gets no row, no RETURNING and no
    # error, exactly like an INSERT ... ON CONFLICT DO NOTHING that hit its
    # conflict.
    #
    # 1. A row missing a key column passes through, so activity.events' own NOT
    #    NULL constraint reports it rather than this table's.
    # 2. A stored row already holding this (occurred_at, idempotency_key) means
    #    the occurrence key will refuse this one.  For the same subject it is
    #    this very event, so the row is skipped; for another subject the row is
    #    handed to the occurrence key unclaimed (ON CONFLICT skips it, a plain
    #    INSERT raises, as before), so no key is claimed for a row never stored.
    # 3. Otherwise the key is claimed with ON CONFLICT DO NOTHING, which makes
    #    concurrent retries safe: the second waits on the first's uncommitted
    #    key, then skips if it committed or claims the key if it rolled back.
    # 4. A key already held is honoured only while the event it names is
    #    stored.  One whose event is not (a concurrent insert under another
    #    subject's occurrence key, which step 2 cannot see uncommitted, or a
    #    dropped partition) is moved onto this event instead; the UPDATE's
    #    `event_id` match means two racing movers cannot both win.  The loop
    #    only repeats when a concurrent claim, move or release changed the key
    #    between two statements, and reads it again.
    (
        "activity.claim_idempotency_key function",
        """
        CREATE OR REPLACE FUNCTION activity.claim_idempotency_key()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $claim_idempotency_key$
        DECLARE
            occupant         UUID;
            held_event_id    UUID;
            held_occurred_at TIMESTAMPTZ;
        BEGIN
            IF NEW.subject_id IS NULL OR NEW.idempotency_key IS NULL OR NEW.event_id IS NULL
               OR NEW.occurred_at IS NULL OR NEW.recorded_at IS NULL THEN
                RETURN NEW;
            END IF;
            SELECT stored.subject_id INTO occupant
            FROM activity.events AS stored
            WHERE stored.occurred_at = NEW.occurred_at
              AND stored.idempotency_key = NEW.idempotency_key;
            IF FOUND THEN
                IF occupant = NEW.subject_id THEN
                    RETURN NULL;
                END IF;
                RETURN NEW;
            END IF;
            LOOP
                INSERT INTO activity.event_idempotency (subject_id, idempotency_key, event_id, occurred_at, recorded_at)
                VALUES (NEW.subject_id, NEW.idempotency_key, NEW.event_id, NEW.occurred_at, NEW.recorded_at)
                ON CONFLICT (subject_id, idempotency_key) DO NOTHING;
                IF FOUND THEN
                    RETURN NEW;
                END IF;
                SELECT held.event_id, held.occurred_at INTO held_event_id, held_occurred_at
                FROM activity.event_idempotency AS held
                WHERE held.subject_id = NEW.subject_id
                  AND held.idempotency_key = NEW.idempotency_key;
                IF FOUND THEN
                    IF EXISTS (
                        SELECT 1
                        FROM activity.events AS stored
                        WHERE stored.occurred_at = held_occurred_at
                          AND stored.event_id = held_event_id
                    ) THEN
                        RETURN NULL;
                    END IF;
                    UPDATE activity.event_idempotency AS held
                    SET event_id = NEW.event_id, occurred_at = NEW.occurred_at, recorded_at = NEW.recorded_at
                    WHERE held.subject_id = NEW.subject_id
                      AND held.idempotency_key = NEW.idempotency_key
                      AND held.event_id = held_event_id;
                    IF FOUND THEN
                        RETURN NEW;
                    END IF;
                END IF;
            END LOOP;
        END
        $claim_idempotency_key$
        """,
    ),
    # Erasure closes at the schema level, without a caller listing this table.
    # Deleting an event (only possible under the erasure bypass) releases the
    # key it holds, so deleting a subject's events removes their keys.
    (
        "activity.release_idempotency_key function",
        """
        CREATE OR REPLACE FUNCTION activity.release_idempotency_key()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $release_idempotency_key$
        BEGIN
            DELETE FROM activity.event_idempotency AS held
            WHERE held.subject_id = OLD.subject_id
              AND held.idempotency_key = OLD.idempotency_key
              AND held.event_id = OLD.event_id;
            RETURN NULL;
        END
        $release_idempotency_key$
        """,
    ),
    (
        "activity.events release_idempotency_key trigger",
        """
        CREATE OR REPLACE TRIGGER activity_events_release_idempotency_key
            AFTER DELETE ON activity.events
            FOR EACH ROW EXECUTE FUNCTION activity.release_idempotency_key()
        """,
    ),
    # Removing the pseudonym link is the last step of an erasure, and no writer
    # can reach the subject again once it is gone, so it also removes every key
    # of the subject that names no stored event: a key no event deletion can
    # release.  A key whose event is still stored stays with that event.
    (
        "activity.release_subject_idempotency_keys function",
        """
        CREATE OR REPLACE FUNCTION activity.release_subject_idempotency_keys()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $release_subject_idempotency_keys$
        BEGIN
            DELETE FROM activity.event_idempotency AS held
            WHERE held.subject_id = OLD.subject_id
              AND NOT EXISTS (
                  SELECT 1
                  FROM activity.events AS stored
                  WHERE stored.occurred_at = held.occurred_at
                    AND stored.event_id = held.event_id
              );
            RETURN NULL;
        END
        $release_subject_idempotency_keys$
        """,
    ),
    (
        "activity.user_subjects release_idempotency_keys trigger",
        """
        CREATE OR REPLACE TRIGGER activity_user_subjects_release_idempotency_keys
            AFTER DELETE ON activity.user_subjects
            FOR EACH ROW EXECUTE FUNCTION activity.release_subject_idempotency_keys()
        """,
    ),
    # Retention drops whole events partitions, which fires no row trigger, so the
    # keys of a dropped month would otherwise stay forever.  The operator runs
    # this right after a partition drop, with the dropped partition's upper
    # bound; it removes only keys whose event is no longer stored, so it can
    # never release a key that still dedupes, and returns how many it removed.
    # Until a key is purged, a retry under it is stored afresh: a dropped
    # month's events are gone, so the dedup window is the retention window.
    (
        "activity.purge_idempotency_keys function",
        """
        CREATE OR REPLACE FUNCTION activity.purge_idempotency_keys(older_than TIMESTAMPTZ)
        RETURNS BIGINT
        LANGUAGE plpgsql
        AS $purge_idempotency_keys$
        DECLARE
            purged BIGINT;
        BEGIN
            DELETE FROM activity.event_idempotency AS held
            WHERE held.occurred_at < older_than
              AND NOT EXISTS (
                  SELECT 1
                  FROM activity.events AS stored
                  WHERE stored.occurred_at = held.occurred_at
                    AND stored.event_id = held.event_id
              );
            GET DIAGNOSTICS purged = ROW_COUNT;
            RETURN purged;
        END
        $purge_idempotency_keys$
        """,
    ),
    # The trigger, and the one-time backfill that lets an existing database
    # converge on it.  Both run in one statement under a lock that holds off
    # every insert into activity.events (and, recursively, its partitions), so
    # no row can land between the backfill and the trigger without a key.  The
    # trigger's presence is the guard: it is only ever created together with
    # the backfill, so once it exists every event has its key, and later runs
    # skip the scan and only re-assert the trigger, which takes the same lock
    # CREATE OR REPLACE TRIGGER always takes.  The backfill keeps every existing
    # row, duplicates included (removing them is a separate data decision), and
    # gives each key to its earliest occurrence, the one a retry repeats.
    (
        "activity.events claim_idempotency_key trigger",
        """
        DO $claim_idempotency_key_trigger$
        BEGIN
            LOCK TABLE activity.events IN SHARE ROW EXCLUSIVE MODE;
            IF NOT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_trigger
                WHERE tgrelid = 'activity.events'::regclass
                  AND tgname = 'activity_events_claim_idempotency_key'
            ) THEN
                INSERT INTO activity.event_idempotency (subject_id, idempotency_key, event_id, occurred_at, recorded_at)
                SELECT DISTINCT ON (subject_id, idempotency_key)
                       subject_id, idempotency_key, event_id, occurred_at, recorded_at
                FROM activity.events
                ORDER BY subject_id, idempotency_key, occurred_at, recorded_at, event_id
                ON CONFLICT (subject_id, idempotency_key) DO NOTHING;
            END IF;
            CREATE OR REPLACE TRIGGER activity_events_claim_idempotency_key
                BEFORE INSERT ON activity.events
                FOR EACH ROW EXECUTE FUNCTION activity.claim_idempotency_key();
        END
        $claim_idempotency_key_trigger$
        """,
    ),
    # The erasure record.  `model_versions_before` names the model versions that
    # had already been trained when the erasure ran: deleting rows does not
    # retrain a model, and naming the affected versions is what makes the
    # residual question answerable rather than invisible.
    (
        "activity.erasures table",
        """
        CREATE TABLE IF NOT EXISTS activity.erasures (
            id                    UUID PRIMARY KEY DEFAULT uuidv7(),
            subject_id            UUID NOT NULL,
            requested_at          TIMESTAMPTZ NOT NULL,
            completed_at          TIMESTAMPTZ,
            events_deleted        BIGINT,
            impressions_deleted   BIGINT,
            model_versions_before TEXT[],
            notes                 JSONB,
            idempotency_keys_deleted BIGINT
        )
        """,
    ),
    # The keys the erasure removed, beside the events and impressions it
    # deleted.  The triggers above delete them, so the erasure procedure counts
    # a subject's keys before it deletes the events.  NULL on a row written
    # before the column existed, or by a writer that does not record it.
    (
        "activity.erasures add idempotency_keys_deleted",
        "ALTER TABLE activity.erasures ADD COLUMN IF NOT EXISTS idempotency_keys_deleted BIGINT",
    ),
    (
        "idx_activity_erasures_subject_id",
        "CREATE INDEX IF NOT EXISTS idx_activity_erasures_subject_id ON activity.erasures (subject_id)",
    ),
]


# MusicBrainz tables — external music metadata and relationships
# Stores artist, label, and release data from MusicBrainz with cross-references to Discogs IDs.
def _widen_to_bigint(table: str, column: str) -> str:
    """Return a re-runnable widening of one MusicBrainz provider-id column.

    A bare `ALTER COLUMN ... TYPE BIGINT` is only idempotent while nothing
    depends on the column: PostgreSQL refuses to retype a column a view reads,
    even when the requested type is the one it already has. The `graph` schema
    exposes exactly these columns as the bridge between the MusicBrainz and
    Discogs halves of the property graph, so the rewrite is gated twice — on
    the column still being narrow, and on no view depending on it.

    The second gate is not theoretical. `_execute_schema_statements` logs a
    failing statement and continues, so an install whose column was still
    `integer` when a single earlier run failed transiently goes on to create
    the graph views in that same run. From then on the column is narrow *and*
    depended upon, and an unguarded ALTER raises `cannot alter type of a column
    used by a view or rule` on every subsequent startup — a permanent, noisy
    failure this path can never clear. Reaching that state is a migration
    problem, not a startup problem: retyping a column under a view needs a
    coordinated DROP ... CASCADE under the persistence contract's
    expand/migrate/contract rule. So the statement says so once, as a NOTICE,
    and succeeds.
    """
    qualified = f"musicbrainz.{table}"
    return f"""
        DO $widen$
        DECLARE
            current_type    text;
            dependent_views text;
        BEGIN
            SELECT data_type INTO current_type
            FROM information_schema.columns
            WHERE table_schema = 'musicbrainz'
              AND table_name = '{table}'
              AND column_name = '{column}';

            -- Absent (a fresh install has not created the table yet) or already
            -- wide: nothing to do, and nothing to say about it.
            IF current_type IS NULL OR current_type = 'bigint' THEN
                RETURN;
            END IF;

            -- A view reads the column through a rewrite rule, so pg_depend
            -- records the dependency from the rule to this exact attribute.
            SELECT string_agg(view_name, ', ' ORDER BY view_name)
            INTO dependent_views
            FROM (
                SELECT DISTINCT
                    dependent.relnamespace::regnamespace::text || '.' || dependent.relname AS view_name
                FROM pg_depend AS dependency
                JOIN pg_rewrite AS rule ON rule.oid = dependency.objid
                JOIN pg_class AS dependent ON dependent.oid = rule.ev_class
                WHERE dependency.classid = 'pg_rewrite'::regclass
                  AND dependency.refclassid = 'pg_class'::regclass
                  AND dependency.refobjid = '{qualified}'::regclass
                  AND dependency.refobjsubid = (
                      SELECT attribute.attnum
                      FROM pg_attribute AS attribute
                      WHERE attribute.attrelid = '{qualified}'::regclass
                        AND attribute.attname = '{column}'
                  )
                  AND dependent.relkind IN ('v', 'm')
                  AND dependent.oid <> '{qualified}'::regclass
            ) AS dependents;

            IF dependent_views IS NOT NULL THEN
                RAISE NOTICE
                    'skipping widen of {qualified}.{column}: still %, and % reads it. '
                    'Retyping a column a view depends on needs a coordinated '
                    'migration that recreates the dependent views, not a startup ALTER.',
                    current_type, dependent_views;
                RETURN;
            END IF;

            ALTER TABLE {qualified} ALTER COLUMN {column} TYPE BIGINT;
        END
        $widen$
        """  # noqa: S608 — `table` and `column` are module constants, never input


def _relationship_key_function() -> str:
    """Return the IMMUTABLE function keying one MusicBrainz relationship on a single hash."""
    parts = [
        "source_mbid::text", "target_mbid::text", "source_entity_type", "target_entity_type",
        "relationship_type", "begin_date", "end_date", "attributes::text",
    ]  # fmt: skip
    prefixed = " ||\n            ".join(f"COALESCE(pg_catalog.length({part})::text || ':' || {part}, '-')" for part in parts)
    return f"""
        CREATE OR REPLACE FUNCTION musicbrainz.relationship_key(
            source_mbid uuid, target_mbid uuid, source_entity_type text, target_entity_type text,
            relationship_type text, begin_date text, end_date text, attributes jsonb)
        RETURNS bytea
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $relationship_key$
        SELECT pg_catalog.sha256(pg_catalog.convert_to(
            {prefixed}, 'UTF8'))
        $relationship_key$
        """


_MUSICBRAINZ_TABLES: list[tuple[str, str]] = [
    (
        "musicbrainz schema",
        "CREATE SCHEMA IF NOT EXISTS musicbrainz",
    ),
    (
        "musicbrainz.artists table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.artists (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            sort_name TEXT,
            type TEXT,
            gender TEXT,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            area TEXT,
            begin_area TEXT,
            end_area TEXT,
            disambiguation TEXT,
            discogs_artist_id BIGINT,
            aliases JSONB,
            tags JSONB,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.labels table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.labels (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            type TEXT,
            label_code INTEGER,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            area TEXT,
            disambiguation TEXT,
            discogs_label_id BIGINT,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.releases table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.releases (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            barcode TEXT,
            status TEXT,
            release_group_mbid UUID,
            discogs_release_id BIGINT,
            data JSONB,
            media JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    # Canonical media block (ADR 0007), additive for existing installs.
    (
        "musicbrainz.releases.media column",
        "ALTER TABLE musicbrainz.releases ADD COLUMN IF NOT EXISTS media JSONB",
    ),
    (
        "musicbrainz.release_groups table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.release_groups (
            mbid UUID PRIMARY KEY,
            name TEXT NOT NULL,
            type TEXT,
            secondary_types JSONB,
            first_release_date TEXT,
            disambiguation TEXT,
            discogs_master_id BIGINT,
            data JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    (
        "musicbrainz.relationships table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.relationships (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            source_mbid UUID NOT NULL,
            target_mbid UUID NOT NULL,
            source_entity_type TEXT NOT NULL,
            target_entity_type TEXT NOT NULL,
            relationship_type TEXT NOT NULL,
            begin_date TEXT,
            end_date TEXT,
            ended BOOLEAN DEFAULT FALSE,
            attributes JSONB,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )""",
    ),
    # The legacy five-column key (source_mbid, target_mbid, source_entity_type, target_entity_type,
    # relationship_type) let two genuinely distinct MusicBrainz relationship instances that only differ by
    # date range (a re-joined band membership) or attributes (a multi-instrument performer credit) collapse
    # into one row: the second INSERT's ON CONFLICT DO UPDATE silently overwrote the first. The eight-column
    # key replaced it, and `musicbrainz.relationships_key` below now carries that rule. CREATE TABLE IF NOT
    # EXISTS won't alter a pre-existing table, so a database that still has the five-column constraint
    # loses it here. Its name is autogenerated by Postgres, so it is located by its column set. This
    # statement never adds `relationships_natural_key` back: that constraint is retired (see
    # "musicbrainz.relationships_natural_key retire" below), and re-adding it on every start would undo
    # the retirement.
    (
        "musicbrainz.relationships retire the five-column natural key",
        """DO $mb_rel_key$
        DECLARE
            old_name TEXT;
        BEGIN
            SELECT c.conname INTO old_name
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname = 'musicbrainz'
              AND t.relname = 'relationships'
              AND c.contype = 'u'
              AND c.conname <> 'relationships_natural_key'
              AND c.conkey = ARRAY(
                  SELECT a.attnum
                  FROM pg_attribute a
                  WHERE a.attrelid = t.oid
                    AND a.attname IN (
                        'source_mbid', 'target_mbid', 'source_entity_type',
                        'target_entity_type', 'relationship_type'
                    )
                  ORDER BY a.attnum
              );

            IF old_name IS NOT NULL THEN
                EXECUTE format('ALTER TABLE musicbrainz.relationships DROP CONSTRAINT IF EXISTS %I', old_name);
            END IF;
        END
        $mb_rel_key$""",
    ),
    # The one key on a MusicBrainz relationship: a SHA-256 over the eight values the retired
    # `relationships_natural_key` constraint covered, in a unique index (32 bytes of key per row against a
    # constraint that carried a jsonb column). `musicbrainz-sql-loader` v0.6.0 names it as its conflict
    # target: `ON CONFLICT (musicbrainz.relationship_key(<eight columns>))`. The function is a call the
    # planner does not inline: its body uses `convert_to`, which is STABLE, so the call is kept as written
    # in the index and an `ON CONFLICT` target is matched to the index by repeating the expression exactly,
    # argument order included. Every field is length-prefixed and a missing one is a distinct marker, so
    # `('ab', 'c')` and `('a', 'bc')` are two keys, and a NULL date is neither an empty string nor another
    # value (two NULL dates are the same key, the old `NULLS NOT DISTINCT` rule). `attributes` is hashed as
    # jsonb text, which is canonical for key order; a number keeps its written scale, so `1` and `1.0` are
    # two keys where jsonb equality calls them one. With the constraint retired, that pair is two rows.
    (
        "musicbrainz.relationship_key function",
        _relationship_key_function(),
    ),
    (
        "musicbrainz.relationships_key index",
        """CREATE UNIQUE INDEX IF NOT EXISTS relationships_key ON musicbrainz.relationships (
            musicbrainz.relationship_key(
                source_mbid, target_mbid, source_entity_type, target_entity_type,
                relationship_type, begin_date, end_date, attributes
            )
        )""",
    ),
    # Breaking step of the hash-key change: retire the eight-column constraint. After this an
    # `ON CONFLICT (source_mbid, target_mbid, ..., attributes)` target finds no constraint and fails with
    # "there is no unique or exclusion constraint matching the ON CONFLICT specification", so it runs only
    # once `musicbrainz-sql-loader` v0.6.0 or later (the hash conflict target) is the writer, and before
    # MusicBrainz is enabled (the contract's `musicbrainz_relationship_key.retirement` names the order).
    # It is guarded: the constraint is dropped only when `relationships_key` exists, is unique and is valid,
    # so a failed or still-running `CREATE UNIQUE INDEX CONCURRENTLY` never leaves the table with no key.
    # Dropping a constraint takes a short ACCESS EXCLUSIVE lock whatever the row count; it is a catalog
    # change and a file removal, not a scan. Applying twice changes nothing.
    (
        "musicbrainz.relationships_natural_key retire",
        """DO $retire_mb_rel_natural_key$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'musicbrainz.relationships'::regclass
                  AND conname = 'relationships_natural_key'
            ) THEN
                RETURN;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM pg_index
                WHERE indexrelid = to_regclass('musicbrainz.relationships_key')
                  AND indrelid = 'musicbrainz.relationships'::regclass
                  AND indisunique AND indisvalid AND indisready
            ) THEN
                RAISE NOTICE
                    'keeping relationships_natural_key: relationships_key is missing or not valid, '
                    'so the table would be left with no key';
                RETURN;
            END IF;

            ALTER TABLE musicbrainz.relationships DROP CONSTRAINT IF EXISTS relationships_natural_key;
        END
        $retire_mb_rel_natural_key$""",
    ),
    (
        "musicbrainz.external_links table",
        """CREATE TABLE IF NOT EXISTS musicbrainz.external_links (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            mbid UUID NOT NULL,
            entity_type TEXT NOT NULL,
            service_name TEXT NOT NULL,
            url TEXT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            UNIQUE (mbid, entity_type, service_name, url)
        )""",
    ),
    # `musicbrainz-sql-loader` delete-reconciliation key: unlike every other
    # MusicBrainz entity table, `relationships` and `external_links` were
    # declared with `created_at` only, so the loader had no column to detect a
    # row a re-extraction no longer produces. DDL ownership is this repository
    # alone, so the column is declared here rather than carried as a startup
    # ALTER in the loader. The loader refreshes `updated_at` on every upsert and
    # reconciles by deleting rows where `updated_at < run start`, the same
    # `purge_stale_rows` shape `discogs-sql-loader` already runs against the
    # Discogs entity tables' own `updated_at` (see `_entity_schema_statements`).
    # CREATE TABLE IF NOT EXISTS above is a no-op against an existing table, so
    # the column is added explicitly and idempotently.
    (
        "musicbrainz.relationships.updated_at column",
        "ALTER TABLE musicbrainz.relationships ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ),
    (
        "musicbrainz.external_links.updated_at column",
        "ALTER TABLE musicbrainz.external_links ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    ),
    # Widen Discogs cross-reference IDs from INTEGER (int4, max 2,147,483,647)
    # to BIGINT. Discogs IDs are emitted as i64 by the extractor and release IDs
    # now exceed 2.1B, causing "integer out of range" on INSERT. CREATE TABLE
    # IF NOT EXISTS above won't alter pre-existing tables, so widen explicitly.
    # ALTER COLUMN ... TYPE BIGINT is a no-op when the column is already BIGINT.
    # Native identity (ADR 0009): additive, nullable native catalog item on each
    # MusicBrainz entity table, so a second catalog becomes more aliases rather
    # than a parallel schema joined by convention at read time.
    (
        "musicbrainz.artists.gm_item_id column",
        "ALTER TABLE musicbrainz.artists ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.labels.gm_item_id column",
        "ALTER TABLE musicbrainz.labels ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.releases.gm_item_id column",
        "ALTER TABLE musicbrainz.releases ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.release_groups.gm_item_id column",
        "ALTER TABLE musicbrainz.release_groups ADD COLUMN IF NOT EXISTS gm_item_id UUID",
    ),
    (
        "musicbrainz.artists.discogs_artist_id widen to BIGINT",
        _widen_to_bigint("artists", "discogs_artist_id"),
    ),
    (
        "musicbrainz.labels.discogs_label_id widen to BIGINT",
        _widen_to_bigint("labels", "discogs_label_id"),
    ),
    (
        "musicbrainz.releases.discogs_release_id widen to BIGINT",
        _widen_to_bigint("releases", "discogs_release_id"),
    ),
    (
        "musicbrainz.release_groups.discogs_master_id widen to BIGINT",
        _widen_to_bigint("release_groups", "discogs_master_id"),
    ),
]


# MusicBrainz indexes — optimized queries for cross-database lookups
_MUSICBRAINZ_INDEXES: list[tuple[str, str]] = [
    (
        "idx_mb_artists_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_artists_discogs_id ON musicbrainz.artists (discogs_artist_id) WHERE discogs_artist_id IS NOT NULL",
    ),
    (
        "idx_mb_labels_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_labels_discogs_id ON musicbrainz.labels (discogs_label_id) WHERE discogs_label_id IS NOT NULL",
    ),
    (
        "idx_mb_releases_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_discogs_id ON musicbrainz.releases (discogs_release_id) WHERE discogs_release_id IS NOT NULL",
    ),
    (
        "idx_mb_releases_media_families",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_media_families ON musicbrainz.releases USING GIN ((media->'families'))",
    ),
    (
        "idx_mb_release_groups_discogs_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_release_groups_discogs_id ON musicbrainz.release_groups (discogs_master_id) WHERE discogs_master_id IS NOT NULL",
    ),
    (
        "idx_mb_artists_name",
        _drop_unread_index("musicbrainz.idx_mb_artists_name"),
    ),
    (
        "idx_mb_labels_name",
        _drop_unread_index("musicbrainz.idx_mb_labels_name"),
    ),
    (
        "idx_mb_rels_target",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_target ON musicbrainz.relationships (target_mbid)",
    ),
    (
        "idx_mb_rels_type",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_type ON musicbrainz.relationships (relationship_type)",
    ),
    # The sixteen `graph.mb_rel_<source>_<target>` views each filter on their own
    # ordered endpoint-type pair and inner-join both endpoint tables, and until
    # now nothing indexed that filter. The natural key leads with the source
    # identifier, so it is a uniqueness constraint rather than a useful access
    # path for the pair. Both directions are indexed because a relationship is
    # reached from its target as often as from its source.
    (
        "idx_mb_rels_endpoint_source",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_endpoint_source ON musicbrainz.relationships (source_entity_type, target_entity_type, source_mbid)",
    ),
    (
        "idx_mb_rels_endpoint_target",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_endpoint_target ON musicbrainz.relationships (source_entity_type, target_entity_type, target_mbid)",
    ),
    (
        "idx_mb_links_mbid",
        _drop_unread_index("musicbrainz.idx_mb_links_mbid"),
    ),
    (
        "idx_mb_links_service",
        "CREATE INDEX IF NOT EXISTS idx_mb_links_service ON musicbrainz.external_links (service_name)",
    ),
    # `musicbrainz-sql-loader`'s delete-reconciliation scan filters on
    # `updated_at < run start`, the same access path `idx_<table>_updated_at`
    # already serves for the Discogs entity tables in `_entity_schema_statements`.
    (
        "idx_mb_rels_updated_at",
        "CREATE INDEX IF NOT EXISTS idx_mb_rels_updated_at ON musicbrainz.relationships (updated_at)",
    ),
    (
        "idx_mb_links_updated_at",
        "CREATE INDEX IF NOT EXISTS idx_mb_links_updated_at ON musicbrainz.external_links (updated_at)",
    ),
    # MusicBrainz-only releases attach to a Discogs master mostly through the
    # release group's native-id alias (spike gm-design-1h2l, section 2), so the
    # strata read joins `releases` to `release_groups` on this column. Without the
    # index that join scans the table.
    (
        "idx_mb_releases_release_group_mbid",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_release_group_mbid ON musicbrainz.releases (release_group_mbid)",
    ),
    (
        "idx_mb_artists_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_artists_gm_item_id ON musicbrainz.artists (gm_item_id)",
    ),
    (
        "idx_mb_labels_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_labels_gm_item_id ON musicbrainz.labels (gm_item_id)",
    ),
    (
        "idx_mb_releases_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_releases_gm_item_id ON musicbrainz.releases (gm_item_id)",
    ),
    (
        "idx_mb_release_groups_gm_item_id",
        "CREATE INDEX IF NOT EXISTS idx_mb_release_groups_gm_item_id ON musicbrainz.release_groups (gm_item_id)",
    ),
]


# ── Graph schema (vertex and edge views) ──────────────────────────────────────
# The `graph` schema re-presents the catalog tables as the vertex and edge
# relations that mirror the graph the Neo4j enrichers already build, without
# copying a byte: every object here is a view over a table defined above.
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
# docs/architecture.md, plus the source and target key columns that join to the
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


def _sql_literal(value: str) -> str:
    """Return VALUE as a single-quoted SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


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


# ── Loader-written graph relations (spike gm-database-schema-9c8.1 / 9c8.2) ───
# The relations below are TABLES, not views, and this repository does not write
# a single row into any of them. `discogs-sql-loader` owns every one except the
# `medium`, `media_family`, and `issued_on` rows carrying `source =
# 'musicbrainz'`, which `musicbrainz-sql-loader` upserts alongside them. The
# initializer's whole job here is to declare the shape and the indexes and then
# get out of the way; an empty table on a fresh database is the expected state
# until a loader runs.
#
# Why tables at all, when the phase 0 views already produced the same rows:
# spike gm-database-schema-9c8.1 measured the views and found every hot edge
# re-unnesting a JSONB document per query, unable to carry an index, and unable
# to be entered from the target end at all. Its recommendation is these tables
# with both directions indexed. Spike gm-database-schema-9c8.2 Table 2 and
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
# The extension is created above, but a deployment whose role cannot create one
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
# `graph.credited_on.release_id` it reads that sample as few releases: on lux
# (2026-11-07, 71.8M rows) it stored 1.93M distinct values where `count(DISTINCT)`
# finds 10.43M (9.71M under the four kept categories). Credits cluster on a release
# (about 6.9 rows each), so most sampled releases show up once and the estimator
# cannot see the many it missed. The planner then sized the `SELECT DISTINCT
# release_id` the analytics embedding pipeline runs (`_CREDITED_RELEASE_IDS_SQL`)
# at 1.93M groups, 5x short, and its HashAggregate spilled 1.04 GB to temp in 29.7 s.
# A negative `n_distinct` is a fraction of the row count, so the declaration holds as
# the table grows; 0.145 is lux's measured 10.43M / 71.81M. It is a catalog-only
# change that the next `ANALYZE` applies: no table rewrite, only a SHARE UPDATE
# EXCLUSIVE lock, and a no-op when repeated.
#
# `graph.track_credited_on.release_id` clusters the same way, harder: lux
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


# ── Keys over free text ──────────────────────────────────────────────────────
# Six relations are keyed on text nothing bounds: the credit name and role, and the
# `name:` company identity. Their natural keys are unchanged and every writer still
# inserts the same columns under a target-less `ON CONFLICT DO NOTHING`, which fires on
# any unique index. What moves is how the key is enforced, so that a value of any
# length can be stored whole:
#
# - Uniqueness is a UNIQUE index whose free-text members are `graph.text_key(column)`, or
#   one `graph.credit_key(person_name, role)` for the two credit relations, which pay for
#   that key on every one of 147M rows. A primary key cannot hold an expression, so these
#   six have none. A stored generated
#   column would have kept one, at the price of a full rewrite of 147M credit rows to
#   migrate and 33 bytes of heap per key column for ever, to hold a value nothing reads;
#   docs/architecture.md, "Keys over free text", has the measurement.
# - That index leads with the relation's fixed-size column, so it is also the walk from
#   that end, and each relation's `<relation>_reverse` index retires into it.
# - The walk from the free-text end, where a consumer takes it, is a hash index on the
#   column itself, because `ON same_as.person_name = ...` names the column. A btree over
#   the hash could only serve a query rewritten to hash its own parameter. Only `same_as`
#   has one, because the embedding pipeline joins the credits to it by name. The two credit
#   relations never had one: no consumer reads them by person, and a hash insert walks the
#   bucket's overflow chain, so one repeated name costs 906 us an insert at a million rows
#   against a btree's 6.7. docs/audits/2026-11-04-index-view-function-audit.md has the
#   measurement. `person`, `company` and `credited_to` had one each for a PostgreSQL read
#   of person and company that went away with catalog-api's PostgreSQL graph backend;
#   they are retired (`_UNREAD_INDEX_DROPS`, gm-database-schema-ntr5).
# - A free-text column that was NOT NULL only because the primary key covered it loses the
#   constraint with the key, so the migration restores it. That is separate from the
#   lookup index: `person.name`, `company.company_id` and `credited_to.company_id` get
#   their NOT NULL back and no index.
class _FreeTextKey(NamedTuple):
    """One relation keyed over free text."""

    key: str
    """The members of the unique `<relation>_key` index."""
    lookup: str | None
    """The column a hash index answers `=` on, or None for no lookup index."""
    not_null: str | None
    """The column whose NOT NULL the migration restores after the primary key goes, if any."""
    stale: tuple[str, ...]
    """The indexes of the old shape that named the column and so go with the primary key."""


_FREE_TEXT_KEYS: dict[str, _FreeTextKey] = {
    "person": _FreeTextKey("graph.text_key(name)", None, "name", ()),
    "company": _FreeTextKey("graph.text_key(company_id)", None, "company_id", ()),
    # Both free-text columns are declared NOT NULL by the table itself and kept it.
    "credited_on": _FreeTextKey(
        "release_id, graph.credit_key(person_name, role)",
        None,
        None,
        ("credited_on_reverse", "credited_on_role_category"),
    ),
    "same_as": _FreeTextKey("artist_id, graph.text_key(person_name)", "person_name", "person_name", ("same_as_reverse",)),
    "track_credited_on": _FreeTextKey(
        "release_id, track_ordinal, sub_track_ordinal, graph.credit_key(person_name, role)",
        None,
        None,
        ("track_credited_on_reverse",),
    ),
    # `role` stays a plain member: it is Discogs' `entity_type_name`, a closed list.
    "credited_to": _FreeTextKey("release_id, graph.text_key(company_id), role, source", None, "company_id", ("credited_to_reverse",)),
}

# Moves one relation off its btree primary key. Everything it does is one transaction,
# so an interrupted run leaves the old key whole, and the guard is the primary key
# itself, so a converged database, a fresh one, and a relation that is not a table yet
# all skip it. The new indexes are built before the old key goes: the relation is
# never without a uniqueness rule, and `CREATE INDEX` here takes the lock that stops a
# concurrent loader, which is why the upgrade is run with the loaders stopped
# (docs/architecture.md, "Keys over free text").
_FREE_TEXT_KEY_MIGRATION = """
DO $rekey_{relation}$
DECLARE
    primary_key name;
BEGIN
    SELECT constraint_row.conname INTO primary_key
    FROM pg_constraint AS constraint_row
    WHERE constraint_row.conrelid = to_regclass('graph.{relation}')
      AND constraint_row.contype = 'p';
    IF FOUND THEN
        {key_statement};{lookup_statements}{not_null_statement}
        EXECUTE format('ALTER TABLE graph.{relation} DROP CONSTRAINT IF EXISTS %I', primary_key);{stale_drops}
    END IF;
END
$rekey_{relation}$
"""

# Moves a credit relation already keyed on two hashes, which is what v0.6.1 and v0.6.2 built,
# onto the one. `CREATE UNIQUE INDEX IF NOT EXISTS` above keeps an index of the same name
# whatever it holds, so the old key has to be replaced by name. The guard reads the key
# itself, so a fresh database, one the primary-key migration just moved, and a converged one
# all skip it. One transaction, new index before the old one goes, so an interrupted run
# leaves the old key whole; every pair unique under two hashes is unique under one. The hash
# index is dropped outside the guard, because nothing else ever will.
_TWO_HASH_KEY_MIGRATION = """
DO $combine_{relation}$
BEGIN
    IF pg_get_indexdef(to_regclass('graph.{relation}_key')) LIKE '%text_key(role)%' THEN
        CREATE UNIQUE INDEX {relation}_key_combined ON graph.{relation} ({key});
        DROP INDEX graph.{relation}_key;
        ALTER INDEX graph.{relation}_key_combined RENAME TO {relation}_key;
    END IF;
    DROP INDEX IF EXISTS graph.{relation}_person_name_hash;
END
$combine_{relation}$
"""

# The relations keyed through `graph.credit_key`.
_COMBINED_KEY_RELATIONS: tuple[str, ...] = tuple(relation for relation, entry in _FREE_TEXT_KEYS.items() if "graph.credit_key(" in entry.key)


def _free_text_key_index(relation: str) -> str:
    """Return the UNIQUE index enforcing one relation's natural key over its hash."""
    return f"CREATE UNIQUE INDEX IF NOT EXISTS {relation}_key ON graph.{relation} ({_FREE_TEXT_KEYS[relation].key})"


def _free_text_lookup_index(relation: str) -> str:
    """Return the hash index answering `=` on one relation's free-text column."""
    column = _FREE_TEXT_KEYS[relation].lookup
    if column is None:
        raise ValueError(f"graph.{relation} has no lookup index")
    return f"CREATE INDEX IF NOT EXISTS {relation}_{column}_hash ON graph.{relation} USING hash ({column})"


def _retired_lookup_index(relation: str) -> str | None:
    """Return the qualified name of one relation's retired lookup index, if it had one."""
    entry = _FREE_TEXT_KEYS[relation]
    if entry.lookup is not None or entry.not_null is None:
        return None
    retired = f"graph.{relation}_{entry.not_null}_hash"
    return retired if retired in _UNREAD_INDEX_DROPS else None


def _free_text_key_statements(relation: str) -> list[tuple[str, str]]:
    """Return the named indexes replacing one relation's primary key, if it has them.

    A retired lookup keeps the place its index statement had, as the guarded drop.
    """
    if relation not in _FREE_TEXT_KEYS:
        return []
    column = _FREE_TEXT_KEYS[relation].lookup
    statements = [(f"graph.{relation}_key index", _free_text_key_index(relation))]
    if column is not None:
        statements.append((f"graph.{relation}_{column}_hash index", _free_text_lookup_index(relation)))
    retired = _retired_lookup_index(relation)
    if retired is not None:
        statements.append((f"{retired} retirement", _drop_unread_index(retired)))
    return statements


def _free_text_key_migration(relation: str) -> tuple[str, str]:
    """Return the guarded statement moving one existing relation off its primary key."""
    entry = _FREE_TEXT_KEYS[relation]
    stale_drops = "".join(f"\n        DROP INDEX IF EXISTS graph.{index};" for index in entry.stale)
    lookup_statements = "" if entry.lookup is None else f"\n        {_free_text_lookup_index(relation)};"
    # A column that gave up its only NOT NULL with the primary key gets it back here, whether
    # or not it has a lookup index. The credit relations declare both free-text columns NOT
    # NULL themselves.
    not_null_statement = "" if entry.not_null is None else f"\n        ALTER TABLE graph.{relation} ALTER COLUMN {entry.not_null} SET NOT NULL;"
    statement = _FREE_TEXT_KEY_MIGRATION.format(
        relation=relation,
        key_statement=_free_text_key_index(relation),
        lookup_statements=lookup_statements,
        not_null_statement=not_null_statement,
        stale_drops=stale_drops,
    )
    return (f"graph.{relation} free-text key migration", statement.strip())


def _two_hash_key_migration(relation: str) -> tuple[str, str]:
    """Return the guarded statement moving one credit relation off its two-hash key."""
    statement = _TWO_HASH_KEY_MIGRATION.format(relation=relation, key=_FREE_TEXT_KEYS[relation].key)
    return (f"graph.{relation} two-hash key migration", statement.strip())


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
    # Follow-up from gm-analytics-engine-ieu (maintainer decision 2026-09-25).
    # `graphinator` has never projected a track into Neo4j — `credited_on` and
    # `by_artist` above are release-level only — but the FastRP embedding
    # pipeline needs the credit and performer edges Discogs states per track and
    # sub-track, sized on the 2026-08 dump at ~96.5M credit edges against 51.0M
    # release-level and 24,370,971 track performer edges naming 1,271,244
    # artists beyond the release's own credit. Companion bead
    # gm-discogs-sql-loader-b2a writes the rows; this schema only declares the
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
# searches and 333 buffers, 13.9 ms cold on lux 2026-11-09). PostgreSQL 18 costs that skip-scan on the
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
# `musicbrainz.artists.discogs_artist_id`. Spike gm-database-schema-gkt.1
# measured the split at 22,577 Discogs rows against 36,189 MusicBrainz ones, so
# **61.6% of that edge class is MusicBrainz provenance**: a traversal reading
# `graph.member_of` alone does not return the paths the Cypher it replaces
# returns. Both spikes say the same thing — gm-database-schema-9c8.3's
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


# ── The traversal surface's per-vertex degree ────────────────────────────────
# `graph.vertex_degree` is one `bigint` per vertex of the path traversal
# surface, and it exists to decide EXPANSION ORDER — which side of a
# bidirectional search to expand next, and which vertex of that side's frontier
# to expand first. It is not an access path and it changes no answer.
#
# Spike gm-database-schema-gkt.1 measured it. Expanding the smaller-degree
# frontier first removed the distance-5 variance outright, 1,774 ms to 334 ms,
# while returning the same paths; it does not help distance 6 and made it
# slightly worse, so this is a variance reducer and must not be sold as a fix.
# What makes it worth building anyway is the price: one bigint per vertex is
# 97 MB at catalog scale, against the 1,649 MB the earlier spike
# gm-database-schema-9c8.3 priced for a dense adjacency copy that bought 1.3x.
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


# ── Phase 0 definitions, retained for the table-versus-view comparison ───────
# Everything below builds the view bodies the twenty materialized relations had
# before they became tables. NOTHING HERE IS SHIPPED AS A RELATION: none of it
# is reachable from `_schema_statements()`, the initializer never creates it,
# and `graph` never holds one of these views again after the migration above
# retires it. `tests/test_graph_schema.py` pins that.
#
# It is kept, rather than copied into the test tree, because two things read it
# and neither is worth having if the two sides can drift. The parity harness
# creates these definitions in a throwaway schema and compares them with the
# table-backed projections. And `graph.bootstrap_fill()` below — the one
# shipped thing in this module that writes a graph row — inlines the same bodies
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
    `graph` schema never holds one of these views once the migration above has
    run. SCHEMA is a caller-chosen identifier, not input from a row or a request.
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
# Everything above this line is a definition. `graph.bootstrap_fill()` is one of
# the three things in this module that write a graph row — the others are
# `graph.refresh_artist_member_of()` and `graph.refresh_vertex_degree()` below
# it — and all three are deliberately functions nobody calls rather than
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


# ── The shortest path across the traversal surface ───────────────────────────
# `graph.find_shortest_path` is the relational answer to the one Cypher call
# this schema cannot express as a view:
#
#     shortestPath((a)-[:BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM*..d]-(b))
#
# It is the vertex-at-a-time bidirectional search spike
# gm-database-schema-gkt.1 prototyped in
# `docs/spikes/gm-database-schema-gkt.1/sql/pathfinder.sql.in`, ported here with
# its exactness argument intact. Everything below that reads like prose is that
# argument; a Verdict rested on the search being RIGHT rather than merely fast,
# and the argument is the only thing that makes first touch safe.
#
# ── Why a procedural body at all ─────────────────────────────────────────────
# Spike gm-database-schema-9c8.3 measured three level-synchronous searches and
# concluded that what separates PostgreSQL from Neo4j here is not storage and
# not the index but that "Neo4j's shortest-path expander can stop in the middle
# of a level and a SQL statement cannot". That is true of a SQL statement. It is
# not true of a PL/pgSQL loop, and this function is the difference.
#
# A level-synchronous expansion is one statement per level: it joins the whole
# frontier against the whole edge surface and produces the whole next level. At
# level 3 out of the spike's seed artist the frontier is 1,251,839 vertices, the
# join yields 11,006,163 candidate arrivals, and 1.3% of them are new — while
# the answer was inside the first fraction of that level and the statement had
# no way to say so. Here the unit of work is ONE VERTEX, and two statements run
# for each of them: a touch probe, and an expansion. If the probe hits, the
# function returns and the rest of the level is never materialised.
#
# ── Why first touch is the shortest path, and not one hop too long ───────────
# 9c8.3 warns that "stopping the moment the frontiers touch is the version of
# this algorithm that is off by one", and it is right about the version it
# describes — one that compares the two FRONTIERS. This one compares each newly
# reachable vertex against the whole of the opposite SEEN set, and that version
# is exact:
#
#   Let df and db be the depths to which the forward and backward searches are
#   COMPLETE, and let the invariant be: no path of length <= df + db exists. It
#   holds at the start, when df = db = 0 and the source-equals-target case has
#   already been answered.
#
#   Suppose the forward side now expands level df + 1 and a probe on a frontier
#   vertex v (at depth df) finds a neighbour w in the backward seen set at depth
#   b <= db. That witnesses a walk of length df + 1 + b. By the invariant no
#   path of length <= df + db exists, so the true distance is at least
#   df + db + 1. And df + 1 + b <= df + 1 + db. So the witnessed walk has length
#   exactly df + db + 1, which IS the true distance. FIRST TOUCH IS EXACT — and,
#   incidentally, every touch found anywhere in this level has the same length,
#   which is why the loop does not have to keep looking for a better one.
#
#   The invariant survives a level that finds nothing. Take a shortest path P of
#   length L <= df + 1 + db and let x be the vertex on P at distance
#   min(df + 1, L) from the source. If L >= df + 1 then x is at forward depth
#   df + 1 and at backward depth L - (df + 1) <= db, so x is in the backward
#   seen set and the probe on x's forward parent would have found it. If
#   L < df + 1 then x is the target, at backward depth 0, and an earlier level
#   would have found it. Either way the level cannot have found nothing.
#
# Three things in the body are that argument's preconditions rather than
# incidental structure, and each is commented where it happens:
#
# - **The completed depth advances only after a level FINISHES.** `df` and `db`
#   are what the invariant is stated over. Advancing one mid-level would assert
#   a completeness the search has not reached and the bound would be wrong.
# - **The opposite side's seen set is frozen for the duration of a level.** The
#   expansion writes rows for the side being expanded and no other, so `b <= db`
#   holds for every probe in the level rather than for the first one only.
# - **The distance is derived from the recorded depths**, `this_gen + 1 +
#   other_depth`, and not from `df + db + 1`. The two are equal by the argument
#   above; reading it off the data means a mistake in the argument shows up as a
#   disagreement with Neo4j instead of as a silently wrong answer.
#
# ── The seen set ─────────────────────────────────────────────────────────────
# One request-scoped relation, and the spike is emphatic about all three of its
# properties:
#
# - **`TEMPORARY ... ON COMMIT DELETE ROWS`, not `UNLOGGED`.** The harness used
#   `UNLOGGED` only so plans could be captured from a second connection, and it
#   says so; two concurrent path requests against one unlogged table would
#   corrupt each other's search. A temporary relation is per-session, which is
#   what makes concurrent searches independent. `ON COMMIT DELETE ROWS` is also
#   what retires the spike's per-call `TRUNCATE`: that truncate was about 4 ms
#   of a 5.2 ms floor, paid by every call including the ones that expand nothing.
# - **No second frontier relation.** The frontier is `WHERE side = s AND
#   depth = d` over the relation being written anyway, which the secondary index
#   on `(side, depth, kind, key)` makes an index-only scan of the level. An
#   earlier revision of the harness kept a separate queue — the obvious shape —
#   and it cost a second heap insert, a second index insert and a sequence
#   `nextval` for every vertex discovered. Dropping it cut the worst measured
#   case by about two fifths.
# - **Not an hstore and not an array.** A PL/pgSQL variable is passed into a SQL
#   statement by value and re-serialised on every statement, so an hstore seen
#   set is three to six times faster below a few thousand vertices and does not
#   finish at all above a hundred thousand. The crossover is inside the range
#   this workload visits. The spike measured the hstore variant rather than
#   asserting this.
#
# The relation is created on demand because a temporary relation cannot be
# declared by a schema: it belongs to the session that uses it, and the session
# that applied the schema is long gone. `IF NOT EXISTS` makes that a first-call
# cost rather than a per-call one.
#
# ── The two statements ───────────────────────────────────────────────────────
# The touch probe is a LATERAL subquery carrying its own `LIMIT`. That is not
# decoration: a LATERAL with a LIMIT cannot be pulled up into a join, so the
# planner is left with a nested loop that probes the seen set's primary key once
# per candidate neighbour, and the outer `LIMIT 1` stops the whole scan at the
# first hit. Written as a plain join the planner is free to hash the entire seen
# set — which at 1.25 million rows is the level-synchronous cost this function
# exists to avoid, reintroduced through the back door. The seen set's statistics
# are worthless by construction, so forcing the access path through the query's
# shape rather than trusting the planner is the only way to get a stable plan.
#
# The expansion is an `INSERT ... ON CONFLICT DO NOTHING`, and the conflict IS
# the seen check: one probe against the primary key that is being maintained
# anyway, and what survives it is by construction the set of vertices whose
# shortest distance from this end is the next depth. It is also what collapses a
# dual-provenance membership — two rows of `graph.artist_member_of` for one pair
# — into one visited vertex, because the seen set is keyed on the vertex and not
# on the edge.
#
# Both statements are plain SQL inside PL/pgSQL, so PostgreSQL prepares and
# caches each one per session on first execution and reuses the plan for every
# vertex afterwards: a search that expands 3,000 vertices pays for two plans,
# not six thousand.
#
# ── The depth cap ────────────────────────────────────────────────────────────
# `[1, 10]` with a default of 6, clamped server-side, which is
# `MIN_PATH_DEPTH` / `MAX_PATH_DEPTH` / `DEFAULT_PATH_DEPTH` in
# `catalog-api`'s `api/queries/neo4j_queries.py` unchanged. The Cypher clamps
# because it interpolates the number as a literal and an unbounded value
# produces an exhaustive bidirectional search; this clamps so that the
# replacement cannot be asked for something the Cypher would have refused.
#
# **This is not the spike's recommendation, and the divergence is deliberate.**
# gkt.1 recommended a cap of 4, because at cap 10 a distance-6 pair costs 4.1 s
# on its cloud machine against 10.5 ms at cap 4, and nothing in the catalog is
# answerable at 5 or 6 inside the request budget. The owner chose 10 anyway, for
# exact parity with the Cypher this function replaces: a caller that asks for 10
# today gets the answer for 10, and accepts seconds beyond depth 4 for it.
# Lowering the default is a change to the callers' contract, not to this
# function, and the spike's argument for making it is on the record.
PATH_MIN_DEPTH = 1
PATH_MAX_DEPTH = 10
PATH_DEFAULT_DEPTH = 6

# The session-scoped seen set, by name, so the tests and the concurrency proof
# name the same relation this renders.
PATH_SEEN_RELATION = "graph_path_seen"

# The Neo4j relationship type each path relation carries, which is what `rels[]`
# reports. Six types over ten relations — `BY`, `ON`, `IS`, `ALIAS_OF`,
# `MEMBER_OF`, `DERIVED_FROM` — exactly `_PATH_REL_TYPES` in `catalog-api`.
#
# **The type is reported, not the provenance.** `graph.artist_member_of` carries
# `source`, and a path through it is a `MEMBER_OF` hop whichever provider
# asserted it — Neo4j has one relationship space for both and reports one type.
# Projecting `source` would also cost a heap fetch on every backward hop: the
# reverse index is `(group_artist_id, member_artist_id)` and does not cover it,
# so a walk entering the relation from the group end would leave an index-only
# scan for a fetch it has no use for.
_PATH_RELATIONSHIP_TYPES: dict[str, str] = {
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


def _path_neighbour_branches(kind_variable: str, key_variable: str, indent: str) -> str:
    """Return the neighbours of one vertex as a UNION ALL over the traversal surface.

    Twenty branches over the ten relations of `_PATH_RELATIONS`, each relation
    once per direction, so the surface is undirected without a row being stored
    for the reverse of anything. Both directions of all ten are already indexed
    — every edge table carries its primary key and a reverse index — so every
    branch is an index scan on the column the search arrived by.

    The predicate is pushed INTO each branch rather than applied over the union.
    `{kind} = 'r'` holds no column reference, only a parameter and a constant, so
    the planner renders it a one-time filter and skips the branch outright for a
    vertex of the wrong kind; written outside, the same qual would have to be
    pushed down before it could do that.

    This is the spike's `pf.edge` narrowed to one vertex, and it is the same
    surface `graph.vertex_degree` counts — both are generated from
    `_PATH_RELATIONS`, so the degree that orders an expansion cannot come to
    describe a different set of edges from the one the expansion walks.
    """
    branches: list[str] = []
    for relation, source_kind, source_column, target_kind, target_column in _PATH_RELATIONS:
        relationship = _PATH_RELATIONSHIP_TYPES[relation]
        for from_kind, from_column, to_kind, to_column in (
            (source_kind, source_column, target_kind, target_column),
            (target_kind, target_column, source_kind, source_column),
        ):
            branches.append(
                f"""SELECT '{to_kind}'::"char" AS dst_kind, edge.{to_column} AS dst_key, '{relationship}'::text AS rel
FROM graph.{relation} AS edge
WHERE {kind_variable} = '{from_kind}'::"char" AND edge.{from_column} = {key_variable}"""  # noqa: S608 -- composed of module constants only
            )
    body = "\nUNION ALL\n".join(branches)
    return "\n".join(f"{indent}{line}" if line else "" for line in body.splitlines())


def _find_shortest_path_function() -> str:
    """Return `graph.find_shortest_path()`, the vertex-at-a-time bidirectional search.

    The signature mirrors `find_shortest_path` in `catalog-api`'s
    `api/queries/neo4j_queries.py`: two endpoints and a maximum depth clamped
    server-side to `[1, 10]` with a default of 6.

    `(kind, key)` is two arguments rather than one `'a:5665'` token, for the
    reason `graph.vertex_degree` is keyed the same way: an equality on a
    concatenation cannot use the `text` indexes the edge tables already carry,
    so every frontier step would degrade to a scan and the surface would need an
    expression index on all ten relations in both directions.

    `nodes[]` carries that identity back as `kind:key`, one entry per vertex from
    the source to the target. The key half is exactly what the Cypher returns per
    node — `coalesce(node.id, node.name)`, so a Genre or a Style is its name and
    everything else is its Discogs id — and the kind half is the label that node
    carried, one-byte-encoded. The pair is what makes the answer unambiguous: an
    Artist and a Release can hold the same numeric key, and a bare id could not
    tell a caller which vertex a hop went through.

    `rels[]` carries the relationship type of each hop, so it is one entry
    shorter than `nodes[]` and reads `BY`, `ON`, `IS`, `ALIAS_OF`, `MEMBER_OF`,
    or `DERIVED_FROM` — the Neo4j type, never the provenance.

    A search that finds nothing returns one row with `found` false and the other
    three columns null, rather than no row at all: the caller asked a question
    and "there is no path within this depth" is an answer to it. The Cypher
    returns no row instead, which a caller has to distinguish from a failure.

    The frontier is expanded ONE VERTEX AT A TIME, in ascending
    `graph.vertex_degree` order, and the side expanded next is the one whose
    frontier has the smaller summed degree. Neither choice can change an answer —
    the exactness argument above shows every touch anywhere in a level reports
    the same distance, so a level may be expanded in any order — and both change
    the cost enormously: a level here mixes vertices of degree 4 with Genre
    vertices of degree ~137,000, and the search pays for whatever it expands
    BEFORE it touches. Expanding cheap vertices first is free insurance. If a
    cheap vertex touches, the hub is never expanded at all; if none does, the hub
    is expanded exactly as it would have been. The spike measured the
    distance-5 variance falling from 1,774 ms to 334 ms with this ordering and
    every path it returned unchanged.

    A vertex with no row in `graph.vertex_degree` reads as degree zero, which is
    what it is — that relation holds only vertices carrying an edge — so a
    degree relation that has never been refreshed degrades the ordering to
    arbitrary rather than breaking the search.
    """
    seen = PATH_SEEN_RELATION
    neighbours_probe = _path_neighbour_branches("frontier_kind", "frontier_key", " " * 16)
    neighbours_expand = _path_neighbour_branches("frontier_kind", "frontier_key", " " * 16)
    return f"""CREATE OR REPLACE FUNCTION graph.find_shortest_path(
    from_kind "char",
    from_key  text,
    to_kind   "char",
    to_key    text,
    max_depth int DEFAULT {PATH_DEFAULT_DEPTH}
)
RETURNS TABLE (found boolean, depth int, nodes text[], rels text[])
LANGUAGE plpgsql
AS $find_shortest_path$
DECLARE
    -- The clamp `catalog-api` applies to the same argument, for the same
    -- reason, with the same bounds.
    cap            int;
    -- `df` and `db` of the exactness argument: the depths to which each side is
    -- COMPLETE. They advance only when a level finishes, which is what makes
    -- "no path of length <= df + db exists" true when a probe reads it.
    forward_depth  int := 0;
    backward_depth int := 0;
    this_side      smallint;
    other_side     smallint;
    this_gen       int;
    next_gen       int;
    -- The summed degree of each frontier, which is what chooses a side, beside
    -- its cardinality, which is what "this component is exhausted" means.
    forward_cost   bigint;
    backward_cost  bigint;
    forward_size   bigint;
    backward_size  bigint;
    frontier       record;
    frontier_kind  "char";
    frontier_key   text;
    hit            record;
    probe_rows     bigint;
    fwd_kind       "char";
    fwd_key        text;
    bwd_kind       "char";
    bwd_key        text;
    head_nodes     text[];
    head_rels      text[];
    tail_nodes     text[];
    tail_rels      text[];
    -- The answer is assembled in locals and returned once at the end. The four
    -- output columns are PL/pgSQL variables too, and one of them is named
    -- `found`, which would otherwise shadow the statement-result flag of the
    -- same name; nothing below reads either.
    answer_found   boolean := false;
    answer_depth   int;
    answer_nodes   text[];
    answer_rels    text[];
BEGIN
    cap := greatest({PATH_MIN_DEPTH}, least(coalesce(max_depth, {PATH_DEFAULT_DEPTH}), {PATH_MAX_DEPTH}));

    -- The seen set. TEMPORARY, so two sessions searching at once cannot see or
    -- corrupt each other's state, and ON COMMIT DELETE ROWS, so the emptying is
    -- the commit's work rather than a per-call TRUNCATE — which the spike
    -- measured at about 4 ms of a 5.2 ms floor. A schema cannot declare this
    -- relation, because it belongs to the session; the guard makes it a
    -- first-call cost rather than a per-call one. `to_regclass` rather than
    -- IF NOT EXISTS, which would raise a NOTICE on every call after the first
    -- and put one line of noise per path lookup into the server log.
    IF to_regclass('pg_temp.{seen}') IS NULL THEN
        CREATE TEMPORARY TABLE {seen} (
            side     smallint NOT NULL,
            kind     "char"   NOT NULL,
            key      text     NOT NULL,
            depth    int      NOT NULL,
            par_kind "char",
            par_key  text,
            rel      text,
            PRIMARY KEY (side, kind, key)
        ) ON COMMIT DELETE ROWS;

        -- The frontier is not a second relation: it is `side = s AND depth = d`
        -- over the relation being written anyway, and this index is what makes
        -- that a scan of the level rather than of the table. It leads on the two
        -- columns the predicate fixes and carries the two the scan reads, so it
        -- is index-only and touches no heap page.
        CREATE INDEX {seen}_level ON pg_temp.{seen} (side, depth, kind, key);
    END IF;

    -- ON COMMIT DELETE ROWS empties this at every commit, so in the ordinary
    -- one-call-per-transaction case this deletes from an empty relation and
    -- costs nothing. It is here for the other case: two calls inside ONE
    -- transaction, where the second would otherwise start from the first's
    -- seen set. DELETE rather than TRUNCATE precisely because the empty case is
    -- the common one and TRUNCATE is the 4 ms this design set out to remove.
    DELETE FROM pg_temp.{seen};

    -- Answered before the invariant is stated, because the invariant assumes it.
    IF from_kind = to_kind AND from_key = to_key THEN
        RETURN QUERY SELECT true, 0, ARRAY[from_kind::text || ':' || from_key], ARRAY[]::text[];
        RETURN;
    END IF;

    INSERT INTO pg_temp.{seen} (side, kind, key, depth)
    VALUES (0, from_kind, from_key, 0), (1, to_kind, to_key, 0);

    <<search>>
    WHILE forward_depth + backward_depth < cap LOOP
        -- Which side to expand, and whether either has run out. Against a graph
        -- with hub vertices the two ends grow at wildly different rates, and the
        -- cost of a level is the work its vertices will make the expansion do —
        -- which is their summed degree, not how many of them there are.
        SELECT coalesce(sum(coalesce(degree.degree, 0)) FILTER (WHERE seen.side = 0 AND seen.depth = forward_depth), 0),
               coalesce(sum(coalesce(degree.degree, 0)) FILTER (WHERE seen.side = 1 AND seen.depth = backward_depth), 0),
               count(*) FILTER (WHERE seen.side = 0 AND seen.depth = forward_depth),
               count(*) FILTER (WHERE seen.side = 1 AND seen.depth = backward_depth)
          INTO forward_cost, backward_cost, forward_size, backward_size
          FROM pg_temp.{seen} AS seen
          LEFT JOIN graph.vertex_degree AS degree ON degree.kind = seen.kind AND degree.key = seen.key;

        -- One side has nothing left to expand: its component is closed and no
        -- path exists at any depth, so the cap never enters into it.
        EXIT search WHEN forward_size = 0 OR backward_size = 0;

        IF forward_cost <= backward_cost THEN
            this_side := 0; other_side := 1; this_gen := forward_depth; next_gen := forward_depth + 1;
        ELSE
            this_side := 1; other_side := 0; this_gen := backward_depth; next_gen := backward_depth + 1;
        END IF;

        -- ---- the level, one vertex at a time -------------------------------
        -- Ascending degree. Correctness does not care about the order — every
        -- touch anywhere in this level reports the same distance — and cost
        -- cares enormously, because the search pays for what it expands BEFORE
        -- it touches.
        FOR frontier IN
            SELECT seen.kind AS kind, seen.key AS key
            FROM pg_temp.{seen} AS seen
            LEFT JOIN graph.vertex_degree AS degree ON degree.kind = seen.kind AND degree.key = seen.key
            WHERE seen.side = this_side AND seen.depth = this_gen
            ORDER BY coalesce(degree.degree, 0), seen.kind, seen.key
        LOOP
            frontier_kind := frontier.kind;
            frontier_key  := frontier.key;

            -- 1. THE TOUCH PROBE. Does this vertex have a neighbour the OTHER
            -- side has already seen? The LATERAL carries its own LIMIT so the
            -- planner cannot pull it up into a join and must probe the seen
            -- set's primary key once per candidate neighbour; the outer LIMIT 1
            -- stops the whole scan at the first hit.
            SELECT candidate.dst_kind, candidate.dst_key, candidate.rel, opposite.depth AS other_depth
              INTO hit
              FROM (
{neighbours_probe}
              ) AS candidate,
              LATERAL (
                  SELECT seen.depth
                  FROM pg_temp.{seen} AS seen
                  WHERE seen.side = other_side AND seen.kind = candidate.dst_kind AND seen.key = candidate.dst_key
                  LIMIT 1
              ) AS opposite
             LIMIT 1;

            GET DIAGNOSTICS probe_rows = ROW_COUNT;

            IF probe_rows > 0 THEN
                answer_found := true;
                -- The distance, read off the recorded depths rather than
                -- asserted as `forward_depth + backward_depth + 1`. The two are
                -- equal by the argument this function is documented with, and
                -- deriving it means a mistake in that argument shows up as a
                -- disagreement with Neo4j rather than as a silently wrong answer.
                answer_depth := this_gen + 1 + hit.other_depth;

                IF this_side = 0 THEN
                    fwd_kind := frontier_kind;  fwd_key := frontier_key;
                    bwd_kind := hit.dst_kind;   bwd_key := hit.dst_key;
                ELSE
                    fwd_kind := hit.dst_kind;   fwd_key := hit.dst_key;
                    bwd_kind := frontier_kind;  bwd_key := frontier_key;
                END IF;

                -- Both halves of the path, walked back up the parent pointers.
                -- One statement over both sides, joined on `side`, so the two
                -- traces cannot drift apart in anything.
                WITH RECURSIVE endpoint (side, kind, key) AS (
                    VALUES (0::smallint, fwd_kind::"char", fwd_key::text),
                           (1::smallint, bwd_kind::"char", bwd_key::text)
                ),
                back AS (
                    SELECT seen.side, seen.kind, seen.key, seen.depth, seen.par_kind, seen.par_key, seen.rel
                    FROM pg_temp.{seen} AS seen
                    JOIN endpoint ON endpoint.side = seen.side AND endpoint.kind = seen.kind AND endpoint.key = seen.key
                    UNION ALL
                    SELECT parent.side, parent.kind, parent.key, parent.depth, parent.par_kind, parent.par_key, parent.rel
                    FROM back
                    JOIN pg_temp.{seen} AS parent
                      ON parent.side = back.side AND parent.kind = back.par_kind AND parent.key = back.par_key
                )
                SELECT (SELECT array_agg(step.kind::text || ':' || step.key ORDER BY step.depth)
                          FROM back AS step WHERE step.side = 0),
                       (SELECT coalesce(array_remove(array_agg(step.rel ORDER BY step.depth), NULL), ARRAY[]::text[])
                          FROM back AS step WHERE step.side = 0),
                       -- The backward trace runs target-first, so it is reversed
                       -- here and the returned path reads source to target like
                       -- the Cypher's does.
                       (SELECT array_agg(step.kind::text || ':' || step.key ORDER BY step.depth DESC)
                          FROM back AS step WHERE step.side = 1),
                       (SELECT coalesce(array_remove(array_agg(step.rel ORDER BY step.depth DESC), NULL), ARRAY[]::text[])
                          FROM back AS step WHERE step.side = 1)
                  INTO head_nodes, head_rels, tail_nodes, tail_rels;

                answer_nodes := head_nodes || tail_nodes;
                answer_rels  := head_rels || ARRAY[hit.rel] || tail_rels;
                EXIT search;
            END IF;

            -- 2. THE EXPANSION. `ON CONFLICT DO NOTHING` is the seen check: one
            -- probe against the primary key that is being maintained anyway, and
            -- what survives it is by construction the set of vertices whose
            -- shortest distance from this end is `next_gen`. It writes rows for
            -- `this_side` and no other, which is what FREEZES the opposite
            -- side's seen set for the duration of this level — the `b <= db` the
            -- exactness argument needs holds for every probe in the level, not
            -- only for the first. It is also what collapses a membership both
            -- provenances assert, two rows of `graph.artist_member_of` for one
            -- pair, into one visited vertex.
            INSERT INTO pg_temp.{seen} (side, kind, key, depth, par_kind, par_key, rel)
            SELECT this_side, candidate.dst_kind, candidate.dst_key, next_gen, frontier_kind, frontier_key, candidate.rel
            FROM (
{neighbours_expand}
            ) AS candidate
            ON CONFLICT (side, kind, key) DO NOTHING;
        END LOOP;

        -- The level is over, and only now is this side complete to `next_gen`.
        IF this_side = 0 THEN forward_depth := next_gen; ELSE backward_depth := next_gen; END IF;
    END LOOP search;

    RETURN QUERY SELECT answer_found, answer_depth, answer_nodes, answer_rels;
END
$find_shortest_path$"""  # noqa: S608 -- composed of module constants only


EXPLORE_MIN_HOPS = 1
EXPLORE_MAX_HOPS = 3
EXPLORE_DEFAULT_HOPS = 2
EXPLORE_DEFAULT_ROW_LIMIT = 100


def _explore_traversal_function() -> str:
    """Return the bounded breadth-first traversal used by catalog-api Explore.

    Breadth-first discovery is already ordered by distance, so once the requested
    number of qualifying vertices has been discovered, no later vertex can displace
    one of them from ``ORDER BY dist LIMIT row_limit``. Parent pointers in the shared
    session-local seen relation reconstruct the same path-name and relationship-type
    arrays as the Cypher query.
    """
    seen = PATH_SEEN_RELATION
    neighbours = _path_neighbour_branches("frontier_kind", "frontier_key", " " * 16)
    return f"""CREATE OR REPLACE FUNCTION graph.explore_traversal(
    from_kind "char",
    from_key  text,
    hops      int DEFAULT {EXPLORE_DEFAULT_HOPS},
    row_limit int DEFAULT {EXPLORE_DEFAULT_ROW_LIMIT}
)
RETURNS TABLE (id text, name text, type text, path_names text[], rel_types text[], dist int)
LANGUAGE plpgsql
AS $explore_traversal$
DECLARE
    cap           int;
    current_depth int;
    frontier      record;
    frontier_kind "char";
    frontier_key  text;
    added         bigint;
    qualifying    bigint := 0;
BEGIN
    IF row_limit IS NULL THEN
        RAISE EXCEPTION 'row_limit must not be null' USING ERRCODE = '22004';
    END IF;
    IF row_limit < 0 THEN
        RAISE EXCEPTION 'row_limit must be non-negative' USING ERRCODE = '22023';
    END IF;

    cap := greatest({EXPLORE_MIN_HOPS}, least(coalesce(hops, {EXPLORE_DEFAULT_HOPS}), {EXPLORE_MAX_HOPS}));

    IF to_regclass('pg_temp.{seen}') IS NULL THEN
        CREATE TEMPORARY TABLE {seen} (
            side     smallint NOT NULL,
            kind     "char"   NOT NULL,
            key      text     NOT NULL,
            depth    int      NOT NULL,
            par_kind "char",
            par_key  text,
            rel      text,
            PRIMARY KEY (side, kind, key)
        ) ON COMMIT DELETE ROWS;
        CREATE INDEX {seen}_level ON pg_temp.{seen} (side, depth, kind, key);
    END IF;

    DELETE FROM pg_temp.{seen};
    INSERT INTO pg_temp.{seen} (side, kind, key, depth)
    VALUES (0, from_kind, from_key, 0);

    IF row_limit > 0 THEN
        <<walk>>
        FOR current_depth IN 1..cap LOOP
            FOR frontier IN
                SELECT visited.kind, visited.key
                FROM pg_temp.{seen} AS visited
                WHERE visited.side = 0 AND visited.depth = current_depth - 1
                ORDER BY visited.kind, visited.key
            LOOP
                frontier_kind := frontier.kind;
                frontier_key := frontier.key;

                WITH inserted AS (
                    INSERT INTO pg_temp.{seen} (side, kind, key, depth, par_kind, par_key, rel)
                    SELECT 0, candidate.dst_kind, candidate.dst_key, current_depth,
                           frontier_kind, frontier_key, candidate.rel
                    FROM (
{neighbours}
                    ) AS candidate
                    ON CONFLICT (side, kind, key) DO NOTHING
                    RETURNING kind
                )
                SELECT count(*) FILTER (WHERE kind IN ('a', 'l', 'g', 's'))
                INTO added
                FROM inserted;

                qualifying := qualifying + added;
                EXIT walk WHEN qualifying >= row_limit;
            END LOOP;
        END LOOP walk;
    END IF;

    RETURN QUERY
    WITH discovered AS (
        SELECT visited.kind, visited.key, visited.depth
        FROM pg_temp.{seen} AS visited
        WHERE visited.side = 0
          AND visited.depth > 0
          AND visited.kind IN ('a', 'l', 'g', 's')
        ORDER BY visited.depth, visited.kind, visited.key
        LIMIT row_limit
    )
    SELECT discovered.key,
           coalesce(
               CASE discovered.kind
                   WHEN 'a' THEN (SELECT artist.name FROM graph.artist AS artist WHERE artist.artist_id = discovered.key)
                   WHEN 'l' THEN (SELECT label.name FROM graph.label AS label WHERE label.label_id = discovered.key)
                   ELSE discovered.key
               END,
               discovered.key
           ),
           CASE discovered.kind
               WHEN 'a' THEN 'artist'
               WHEN 'l' THEN 'label'
               WHEN 'g' THEN 'genre'
               ELSE 'style'
           END,
           trace.path_names,
           trace.rel_types,
           discovered.depth
    FROM discovered
    CROSS JOIN LATERAL (
        WITH RECURSIVE back AS (
            SELECT visited.kind, visited.key, visited.depth, visited.par_kind, visited.par_key, visited.rel
            FROM pg_temp.{seen} AS visited
            WHERE visited.side = 0 AND visited.kind = discovered.kind AND visited.key = discovered.key
            UNION ALL
            SELECT parent.kind, parent.key, parent.depth, parent.par_kind, parent.par_key, parent.rel
            FROM back
            JOIN pg_temp.{seen} AS parent
              ON parent.side = 0 AND parent.kind = back.par_kind AND parent.key = back.par_key
        )
        SELECT array_agg(
                   coalesce(
                       CASE back.kind
                           WHEN 'a' THEN (SELECT artist.name FROM graph.artist AS artist WHERE artist.artist_id = back.key)
                           WHEN 'l' THEN (SELECT label.name FROM graph.label AS label WHERE label.label_id = back.key)
                           WHEN 'r' THEN (SELECT release.title FROM graph.release AS release WHERE release.release_id = back.key)
                           WHEN 'm' THEN (SELECT master.title FROM graph.master AS master WHERE master.master_id = back.key)
                           ELSE back.key
                       END,
                       back.key
                   )
                   ORDER BY back.depth
               ) AS path_names,
               coalesce(array_remove(array_agg(back.rel ORDER BY back.depth), NULL), ARRAY[]::text[]) AS rel_types
        FROM back
    ) AS trace
    ORDER BY discovered.depth, discovered.kind, discovered.key;
END
$explore_traversal$"""  # noqa: S608 -- composed of module constants only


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


# ── The Identity Ledger, precomputed (epic gm-database-schema-k8e9) ──────────
# catalog-api's Identity Ledger works list and density routes
# (`api/queries/identity_ledger_queries.py`) computed every release item's
# event history on each request: a window function over all of
# `provider_aliases` joined to `catalog_items`, and only then the filter.
# gm-catalog-api-278z measured the default works list at 28.5 s p95 at 25%
# scale and 71.5 s at 50%, against a 2 s budget, and no index helps, because
# each statement aggregates the whole history before it filters.  Four tables
# hold what those statements compute, so a request reads rows instead of
# history.
#
# They were materialized views until gm-database-schema-xen5.  REFRESH recomputes
# all history whether or not anything changed (45 s on lux to produce 4 rows,
# estimated 3 to 6 minutes at full size), and CONCURRENTLY then diffs every row,
# so no definition of a materialized view can cost less than its history.  They
# are now tables of the same names, columns, and indexes, maintained per item.
#
# How a change reaches them.  Statement-level AFTER triggers on the six sources
# append what changed to `identity_ledger_changes` in the writer's own
# transaction, so a change and its record commit or roll back together, and a
# transaction that started before a refresh and commits after it is never lost,
# which a timestamp watermark cannot promise.  The log has no unique key on
# purpose: two loaders inserting the same keys in different orders would
# otherwise deadlock on it.  TRUNCATE records a rebuild instead.
#
# The dirty unit is the whole item, not the event: `linked_at_ingest` reads
# `discogs_at`, so a later Discogs alias reclassifies an older MusicBrainz event,
# and a supersession moves events between items.  So a refresh deletes and
# recomputes every dirty item's rows.  An item's alias-derived events are stored
# per item (`identity_ledger_item_mints`, `identity_ledger_item_events`), because
# density's old counts cannot be subtracted from base tables after they change.
#
# Density's link and supersession counts need no per-item state, and depend on no
# holder: the triggers log their signed deltas to
# `identity_ledger_density_changes`, which each refresh folds in exactly once.
# Deltas are not idempotent, so the rebuild drains them in the one statement that
# counts the base tables, which gives both one snapshot.  Dirty items are
# idempotent, so draining them first and recomputing later only ever repeats work.
#
# What each dirty item reaches.  An edition is recomputed when an item it holds
# changed, which covers a supersession because its row dirties both sides.  A
# dirty master reaches its editions backwards through `graph.derived_from` and
# `musicbrainz.releases`.  A work's summary is recomputed when any edition under
# it, before or after, was.
#
# Keeping the full recompute.  The first refresh, a TRUNCATE, a change to an
# item's kind, and a refresh that finds a large share of the catalog dirty all rebuild from
# the base tables.  `_ledger_*_select` below are the view bodies as they were, and
# remain the definition of correct: `identity_ledger_verify()` runs them in one
# statement against the tables, so results can be proved equal to a full recompute
# on any database, and the integration suite holds both to catalog-api's prototype.
# An *edition* is a release-kind item resolved one hop through an open
# supersession; a *work* is a master-kind item, resolved the same way.
#
# Populate semantics.  The tables are created empty, so applying the schema to a
# loaded catalog never runs the whole history inline.  `identity_ledger_refresh_state`
# holds no row until the first refresh commits, and that row, not the tables'
# emptiness, answers "refreshed yet?": a catalog with no events is empty too.
# Everything a refresh writes runs in the caller's one transaction, so readers
# keep the previous rows until it commits and never block, and all four tables change
# at one instant.  It runs READ COMMITTED, so a change committed while it runs can
# show in part; that change's log row outlived the drain, so the next refresh is exact.
#
# Who may refresh.  The function is SECURITY INVOKER; its caller needs SELECT,
# INSERT, UPDATE, DELETE on the tables named in `IDENTITY_LEDGER_REFRESH_GRANTS`.
# catalog-api holds them as the owner: every service connects as the one login
# that owns `public` (deployment's `.env.example`, `POSTGRES_USERNAME`), and EXECUTE
# on a function is granted to PUBLIC by default, so no grant is declared.  The
# capture functions are SECURITY DEFINER, so a role that may write a source needs
# no grant on the log, and writers keep working as they did.
#
# Changing a definition.  Change `_ledger_*_select` and the maintenance together,
# and let the guarded migration or `identity_ledger_request_rebuild()` rebuild.
# A table added to `IDENTITY_LEDGER_VIEWS` is rebuilt on a populated ledger by
# `_ledger_request_rebuild_for_new_tables`; an emptiness check for it is added there.

# The relations catalog-api reads, in maintenance order: each reads only those before it.
IDENTITY_LEDGER_VIEWS = (
    "identity_ledger_edition_events",
    "identity_ledger_edition_parents",
    "identity_ledger_work_summary",
    "identity_ledger_work_events",
    "identity_ledger_density",
)

# The per-item state and the two change logs behind them.  Nothing outside this module reads these.
IDENTITY_LEDGER_STORES = (
    "identity_ledger_item_mints",
    "identity_ledger_item_events",
    "identity_ledger_changes",
    "identity_ledger_density_changes",
)

# What a login that is not the owner needs on each table to refresh.
IDENTITY_LEDGER_REFRESH_GRANTS = (*IDENTITY_LEDGER_VIEWS, *IDENTITY_LEDGER_STORES, "identity_ledger_refresh_state")

# The catalog kinds the density view reports, in catalog-api's order.
_LEDGER_KINDS = ("release", "master", "artist", "label")
_LEDGER_KINDS_SQL = "(" + ", ".join(_sql_literal(kind) for kind in _LEDGER_KINDS) + ")"

# The event types that repair an edition's identity rather than add evidence.
_LEDGER_REPAIRS = "('reattached', 'promoted', 'reverted')"

# The advisory lock catalog-api takes around a refresh (`api/ledger_refresh.py`).  It is
# reentrant in a session, so the refresh taking it too serializes every other caller.
_LEDGER_LOCK_KEY = "groovemap:identity-ledger-refresh"

# Past this share of the catalog dirty, a rebuild is cheaper than per-item maintenance:
# they cost about the same there (architecture notes, "Measured").
_LEDGER_REBUILD_SHARE = 0.1

# An RFC 4122 text form as PostgreSQL prints a uuid: the only text a release group's
# `::text` can equal, so testing it first keeps the reverse cast from raising.
_LEDGER_UUID_TEXT = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

# Every source, with the capture function of its row changes.
_LEDGER_SOURCES = (
    ("public.provider_aliases", "identity_ledger_capture_aliases"),
    ("public.catalog_items", "identity_ledger_capture_items"),
    ("public.catalog_item_supersessions", "identity_ledger_capture_supersessions"),
    ("public.identity_link_events", "identity_ledger_capture_links"),
    ("graph.derived_from", "identity_ledger_capture_derived_from"),
    ("musicbrainz.releases", "identity_ledger_capture_mb_releases"),
)
_LEDGER_CAPTURE_TRIGGERS = ("insert", "update", "delete", "truncate")


def _ledger_month(at: str) -> str:
    """Return the UTC month of the timestamp expression AT, as the density view keys it."""
    return f"to_char({at} AT TIME ZONE 'UTC', 'YYYY-MM')"


def _ledger_resolved(alias: str, item: str) -> str:
    """Return the LEFT JOIN naming ITEM's open supersession, if any, as ALIAS.

    `COALESCE(ALIAS.survivor_id, ITEM)` through it is `resolve_catalog_item`
    without a function call per row.
    """
    return f"LEFT JOIN public.catalog_item_supersessions AS {alias} ON {alias}.superseded_id = {item} AND {alias}.valid_to IS NULL"


def _ledger_item_events(kind: str) -> str:
    """Return the CTEs naming every event of each KIND item, ending in `supersession_of_kind`.

    `item_event` holds an item's mint, the aliases opened after it, the aliases
    closed other than by a supersession, and the dated link changes of the
    MusicBrainz rows it currently holds (`item_id` is NULL when no current
    alias holds the row).  An alias opened or closed at the instant of a
    supersession of its item was moved by it, not attached or closed, so
    `moved_in` and `moved_out` exclude it.  The first MusicBrainz alias opened
    later on an item that already holds a Discogs one is `linked_at_ingest`.
    Supersession events are left to each view, which counts them per side or
    once.
    """
    literal = _sql_literal(kind)
    return f"""
kind_alias AS (
    SELECT alias.native_id, alias.provider, alias.external_id, alias.valid_from, alias.valid_to,
           min(alias.valid_from) OVER item AS mint,
           min(alias.valid_from) FILTER (WHERE alias.provider = 'discogs') OVER item AS discogs_at
    FROM public.provider_aliases AS alias
    JOIN public.catalog_items AS catalog_item ON catalog_item.id = alias.native_id AND catalog_item.kind = {literal}
    WINDOW item AS (PARTITION BY alias.native_id)
),
moved_in AS (
    SELECT survivor_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions
    UNION
    SELECT superseded_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL
),
moved_out AS (
    SELECT superseded_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions
    UNION
    SELECT survivor_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL
),
later AS (
    SELECT kind_alias.native_id, kind_alias.provider, kind_alias.valid_from, kind_alias.discogs_at,
           row_number() OVER (
               PARTITION BY kind_alias.native_id, kind_alias.provider = 'musicbrainz'
               ORDER BY kind_alias.valid_from, kind_alias.external_id
           ) AS position
    FROM kind_alias
    LEFT JOIN moved_in ON moved_in.item_id = kind_alias.native_id AND moved_in.at = kind_alias.valid_from
    WHERE kind_alias.valid_from > kind_alias.mint AND moved_in.item_id IS NULL
),
item_event AS (
    SELECT DISTINCT native_id AS item_id, mint AS at, 'minted' AS type, 'groovemap' AS dated_from
    FROM kind_alias
    UNION ALL
    SELECT native_id, valid_from,
           CASE WHEN provider = 'musicbrainz' AND discogs_at IS NOT NULL AND position = 1
                THEN 'linked_at_ingest' ELSE 'evidence_attached' END,
           'groovemap'
    FROM later
    UNION ALL
    SELECT kind_alias.native_id, kind_alias.valid_to, 'alias_closed', 'groovemap'
    FROM kind_alias
    LEFT JOIN moved_out ON moved_out.item_id = kind_alias.native_id AND moved_out.at = kind_alias.valid_to
    WHERE kind_alias.valid_to IS NOT NULL AND moved_out.item_id IS NULL
    UNION ALL
    SELECT holder.native_id, link.event_at, link.event,
           CASE link.dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END
    FROM public.identity_link_events AS link
    LEFT JOIN public.provider_aliases AS holder
           ON holder.provider = link.provider AND holder.entity_kind = link.entity_kind
          AND holder.external_id = link.external_id AND holder.valid_to IS NULL
    WHERE link.provider = 'musicbrainz' AND link.entity_kind = {literal}
),
supersession_of_kind AS (
    SELECT supersession.*
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = {literal}
)"""  # noqa: S608 -- KIND is one of the module's own catalog kinds, not caller input


def _ledger_edition_events_select() -> str:
    """Return the full recompute of `identity_ledger_edition_events`: every non-mint event per edition.

    One row per (edition, instant, type) with the number of events behind it.
    A supersession counts once per side, and each side resolves one hop, so a
    merge's two sides land on the survivor as two events.
    """
    return f"""
WITH {_ledger_item_events("release")},
side_event AS (
    SELECT item_id, at, type, dated_from FROM item_event WHERE type <> 'minted' AND item_id IS NOT NULL
    UNION ALL
    SELECT side.item_id, supersession.valid_from,
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap'
    FROM supersession_of_kind AS supersession
    CROSS JOIN LATERAL (VALUES (supersession.superseded_id), (supersession.survivor_id)) AS side (item_id)
    UNION ALL
    SELECT side.item_id, supersession.valid_to, 'reverted', 'groovemap'
    FROM supersession_of_kind AS supersession
    CROSS JOIN LATERAL (VALUES (supersession.superseded_id), (supersession.survivor_id)) AS side (item_id)
    WHERE supersession.valid_to IS NOT NULL
)
SELECT COALESCE(edition_open.survivor_id, side_event.item_id) AS edition_id, side_event.at, side_event.type, count(*) AS events
FROM side_event
{_ledger_resolved("edition_open", "side_event.item_id")}
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_edition_parents_select(evented: str) -> str:
    """Return every work parent of each edition EVENTED names, a query of `edition_id`.

    An edition's members are itself and the items it currently survives.  A
    member's current Discogs release alias names a master through
    `graph.derived_from`, and its current MusicBrainz release alias names a
    release group through `musicbrainz.releases`; each parent is that master's
    current alias, resolved one hop.  An edition with two rows disagrees about
    its work.
    """
    return f"""
WITH evented AS MATERIALIZED ({evented}),
member AS MATERIALIZED (
    SELECT edition_id, edition_id AS item_id FROM evented
    UNION
    SELECT supersession.survivor_id, supersession.superseded_id
    FROM public.catalog_item_supersessions AS supersession
    JOIN evented ON evented.edition_id = supersession.survivor_id
    WHERE supersession.valid_to IS NULL
),
member_mbid AS MATERIALIZED (
    SELECT member.edition_id, release.external_id::uuid AS mbid
    FROM member
    JOIN public.provider_aliases AS release ON release.native_id = member.item_id
    WHERE release.provider = 'musicbrainz' AND release.entity_kind = 'release' AND release.valid_to IS NULL
),
edition_parent AS (
    SELECT member.edition_id, COALESCE(work_open.survivor_id, master.native_id) AS work_id
    FROM member
    JOIN public.provider_aliases AS release
      ON release.native_id = member.item_id AND release.provider = 'discogs'
     AND release.entity_kind = 'release' AND release.valid_to IS NULL
    JOIN graph.derived_from AS derived ON derived.release_id = release.external_id
    JOIN public.provider_aliases AS master
      ON master.provider = 'discogs' AND master.entity_kind = 'master'
     AND master.external_id = derived.master_id AND master.valid_to IS NULL
    {_ledger_resolved("work_open", "master.native_id")}
    UNION
    SELECT member_mbid.edition_id, COALESCE(work_open.survivor_id, master.native_id)
    FROM member_mbid
    JOIN musicbrainz.releases AS mb_release ON mb_release.mbid = member_mbid.mbid
    JOIN public.provider_aliases AS master
      ON master.provider = 'musicbrainz' AND master.entity_kind = 'master'
     AND master.external_id = mb_release.release_group_mbid::text AND master.valid_to IS NULL
    {_ledger_resolved("work_open", "master.native_id")}
)
SELECT DISTINCT edition_id, work_id FROM edition_parent
"""  # noqa: S608 -- composed of module constants only


def _ledger_work_summary_select(events: str, parents: str, works: str = "") -> str:
    """Return the works list's rows from EVENTS and PARENTS, per event filter, limited by the join WORKS.

    One row per work with `event = 'any'`, over every event type, and one per
    (work, event type).  `repaired_editions` counts the editions with a
    reattached, promoted, or reverted event.  The unfiltered row is the
    sentinel `'any'` rather than NULL so `(event, work_id)` stays a unique key,
    and NULLs never compare equal.
    """
    return f"""
WITH by_type AS (
    SELECT parent.work_id, event.edition_id, event.type, min(event.at) AS first_at, max(event.at) AS last_at
    FROM {events} AS event
    JOIN {parents} AS parent ON parent.edition_id = event.edition_id
    {works}
    GROUP BY parent.work_id, event.edition_id, event.type
),
by_edition AS (
    SELECT work_id, edition_id, min(first_at) AS first_at, max(last_at) AS last_at, bool_or(type IN {_LEDGER_REPAIRS}) AS repaired
    FROM by_type
    GROUP BY work_id, edition_id
)
SELECT work_id, 'any'::text AS event, count(*) AS evented_editions, count(*) FILTER (WHERE repaired) AS repaired_editions,
       min(first_at) AS first_event, max(last_at) AS last_event
FROM by_edition
GROUP BY work_id
UNION ALL
SELECT work_id, type, count(*), count(*) FILTER (WHERE type IN {_LEDGER_REPAIRS}), min(first_at), max(last_at)
FROM by_type
GROUP BY work_id, type
"""  # noqa: S608 -- composed of module constants only


def _ledger_work_events_select(events: str, parents: str, works: str = "") -> str:
    """Return each work's distinct event instants from EVENTS and PARENTS, per event filter, limited by the join WORKS.

    Rows are `(event, work_id, at, prev_at, next_at)`: one per distinct instant at which any of
    the work's editions has an event of the filter, where `event` is `'any'` or an event type,
    the filter set `identity_ledger_work_summary` has.  `prev_at` and `next_at` are the work's
    previous and next instant of the same filter, NULL at either end of its history.  So for a
    window `[since, until)`, each work with an event of the filter in it has exactly one row with
    `at` in the window and `prev_at` NULL or before `since` (its first event in the window), and
    exactly one with `next_at` NULL or at or after `until` (its last).  The works list counts the
    first and pages the last, from an index on `(event, at)`, instead of grouping every event in
    range per work.  Both neighbours span the work's whole history, so a refresh recomputes every
    row of each dirty work.
    """
    return f"""
WITH work_at AS (
    SELECT parent.work_id, event.type, event.at
    FROM {events} AS event
    JOIN {parents} AS parent ON parent.edition_id = event.edition_id
    {works}
    GROUP BY parent.work_id, event.type, event.at
),
filtered AS (
    SELECT 'any'::text AS event, work_id, at FROM work_at GROUP BY work_id, at
    UNION ALL
    SELECT type, work_id, at FROM work_at
)
SELECT event, work_id, at, lag(at) OVER work AS prev_at, lead(at) OVER work AS next_at
FROM filtered
WINDOW work AS (PARTITION BY event, work_id ORDER BY at)
"""  # noqa: S608 -- composed of module constants only


def _ledger_density_select() -> str:
    """Return the full recompute of `identity_ledger_density`: events per UTC month, type, and provenance, per kind.

    catalog-api's density statement once for each catalog kind.  Unlike the
    edition views it counts every event, mints included, and a supersession
    once rather than per side; a link change no alias holds still counts.
    """
    branches = [
        f"""(
WITH {_ledger_item_events(kind)},
event AS (
    SELECT at, type, dated_from FROM item_event
    UNION ALL
    SELECT valid_from, CASE cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap'
    FROM supersession_of_kind
    UNION ALL
    SELECT valid_to, 'reverted', 'groovemap' FROM supersession_of_kind WHERE valid_to IS NOT NULL
)
SELECT {_sql_literal(kind)}::text AS kind, {_ledger_month("at")} AS month, type, dated_from, count(*) AS events
FROM event
GROUP BY 1, 2, 3, 4
)"""  # noqa: S608 -- KIND is one of the module's own catalog kinds, not caller input
        for kind in _LEDGER_KINDS
    ]
    return "\nUNION ALL\n".join(branches)


def _ledger_verify_function() -> str:
    """Return `identity_ledger_verify()`: the full recompute, compared with the tables in one statement.

    One row per table with the rows the recompute has and the table lacks
    (`missing`), the rows the table has and the recompute lacks (`unexpected`),
    and the changes still waiting for a refresh (`pending_changes`).  One
    statement is one snapshot, so a concurrent refresh cannot show as a
    difference, and it writes nothing, so a read-only login can run it.  The
    comparison means "the ledger is correct" only when `pending_changes` is 0;
    otherwise differences are the work the next refresh still has to do.  It
    costs what one full recompute does.
    """
    events, parents, summary, work_events, density = IDENTITY_LEDGER_VIEWS
    compare = "\n    UNION ALL\n".join(
        f"""    SELECT {_sql_literal(view)}::text,
           (SELECT count(*) FROM (TABLE {recomputed} EXCEPT SELECT {columns} FROM public.{view}) AS missing),
           (SELECT count(*) FROM (SELECT {columns} FROM public.{view} EXCEPT TABLE {recomputed}) AS unexpected)"""  # noqa: S608 -- module constants
        for view, recomputed, columns in (
            (events, "recomputed_events", "edition_id, at, type, events"),
            (parents, "recomputed_parents", "edition_id, work_id"),
            (summary, "recomputed_summary", "work_id, event, evented_editions, repaired_editions, first_event, last_event"),
            (work_events, "recomputed_work_events", "event, work_id, at, prev_at, next_at"),
            (density, "recomputed_density", "kind, month, type, dated_from, events"),
        )
    )
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_verify()
RETURNS TABLE (relation text, missing bigint, unexpected bigint, pending_changes bigint)
LANGUAGE sql
STABLE
AS $identity_ledger_verify$
WITH recomputed_events AS MATERIALIZED ({_ledger_edition_events_select()}),
recomputed_parents AS MATERIALIZED ({_ledger_edition_parents_select("SELECT DISTINCT edition_id FROM recomputed_events")}),
recomputed_summary AS MATERIALIZED ({_ledger_work_summary_select("recomputed_events", "recomputed_parents")}),
recomputed_work_events AS MATERIALIZED ({_ledger_work_events_select("recomputed_events", "recomputed_parents")}),
recomputed_density AS MATERIALIZED ({_ledger_density_select()}),
pending AS (
    SELECT (SELECT count(*) FROM public.identity_ledger_changes)
         + (SELECT count(*) FROM public.identity_ledger_density_changes) AS changes
),
compared (relation, missing, unexpected) AS (
{compare}
)
SELECT compared.relation, compared.missing, compared.unexpected, pending.changes FROM compared CROSS JOIN pending
$identity_ledger_verify$
"""  # noqa: S608 -- composed of module constants only


def _ledger_capture_functions() -> list[tuple[str, str]]:
    """Return the capture functions, each writing one statement's changes to the logs.

    They run once per statement over its transition tables, so a statement that
    changes nothing (`ON CONFLICT DO NOTHING` on a row already there) writes nothing.
    What each records:

    - an alias: its item, and for a master alias the key that finds its editions
      backwards, which must be logged because the row may be gone by the refresh;
    - an item: itself, because `kind_alias` joins it;
    - a supersession: both sides, and its density delta;
    - a link event: its release's key, for `edition_events`, and its density delta;
    - a `graph.derived_from` or `musicbrainz.releases` row: the release's key.
    """

    def function(name: str, body: str) -> tuple[str, str]:
        return (
            f"{name} function",
            f"""
CREATE OR REPLACE FUNCTION public.{name}()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS ${name}$
BEGIN
{body}
    RETURN NULL;
END
${name}$
""",
        )

    def each(statements: str) -> str:
        """Return STATEMENTS once per transition table the operation has, as `{rows}` with its `{sign}`."""
        return "\n".join(
            f"    IF TG_OP <> {_sql_literal(absent)} THEN\n{statements.replace('{rows}', table).replace('{sign}', sign)}\n    END IF;"
            for table, absent, sign in (("new_rows", "DELETE", "1"), ("old_rows", "INSERT", "-1"))
        )

    alias = each(
        """        INSERT INTO public.identity_ledger_changes (item_id, provider, entity_kind, external_id)
        SELECT native_id,
               CASE WHEN entity_kind = 'master' THEN provider END,
               CASE WHEN entity_kind = 'master' THEN entity_kind END,
               CASE WHEN entity_kind = 'master' THEN external_id END
        FROM {rows};""",
    )
    item = each("        INSERT INTO public.identity_ledger_changes (item_id) SELECT id FROM {rows};")
    supersession = each(
        f"""        INSERT INTO public.identity_ledger_changes (item_id)
        SELECT superseded_id FROM {{rows}} UNION ALL SELECT survivor_id FROM {{rows}};
        INSERT INTO public.identity_ledger_density_changes (kind, month, type, dated_from, delta)
        SELECT superseded.kind, {_ledger_month("event.at")}, event.type, 'groovemap', {{sign}}
        FROM (
            SELECT superseded_id, valid_from AS at,
                   CASE cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END AS type
            FROM {{rows}}
            UNION ALL
            SELECT superseded_id, valid_to, 'reverted' FROM {{rows}} WHERE valid_to IS NOT NULL
        ) AS event
        JOIN public.catalog_items AS superseded ON superseded.id = event.superseded_id;""",  # noqa: S608 -- composed of module constants only
    )
    link = each(
        f"""        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT provider, entity_kind, external_id FROM {{rows}} WHERE entity_kind = 'release';
        INSERT INTO public.identity_ledger_density_changes (kind, month, type, dated_from, delta)
        SELECT entity_kind, {_ledger_month("event_at")}, event,
               CASE dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END, {{sign}}
        FROM {{rows}}
        WHERE provider = 'musicbrainz' AND entity_kind IN {_LEDGER_KINDS_SQL};""",  # noqa: S608 -- composed of module constants only
    )
    derived_from = each(
        """        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'discogs', 'release', release_id FROM {rows};""",
    )
    # A load upserts every release, so an update records only a release group that moved.
    mb_release = f"""    IF TG_OP = 'UPDATE' THEN
        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'musicbrainz', 'release', moved.mbid::text
        FROM (
            (SELECT mbid, release_group_mbid FROM new_rows EXCEPT SELECT mbid, release_group_mbid FROM old_rows)
            UNION
            (SELECT mbid, release_group_mbid FROM old_rows EXCEPT SELECT mbid, release_group_mbid FROM new_rows)
        ) AS moved;
        RETURN NULL;
    END IF;
{
        each(
            '''        INSERT INTO public.identity_ledger_changes (provider, entity_kind, external_id)
        SELECT 'musicbrainz', 'release', mbid::text FROM {rows} WHERE release_group_mbid IS NOT NULL;''',
        )
    }"""  # noqa: S608 -- composed of module constants only
    return [
        function("identity_ledger_capture_aliases", alias),
        function("identity_ledger_capture_items", item),
        function("identity_ledger_capture_supersessions", supersession),
        function("identity_ledger_capture_links", link),
        function("identity_ledger_capture_derived_from", derived_from),
        function("identity_ledger_capture_mb_releases", mb_release),
        function("identity_ledger_capture_rebuild", "    INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);"),
    ]


def _trigger_marker(create: str) -> str:
    """Return the marker stored as a trigger's comment: a digest of its normalised CREATE text.

    A guard that counts triggers cannot see a changed definition. The marker can: it moves with
    the definition (a function, a column list, a timing, a WHEN clause), not with whitespace.
    """
    return "gm-trigger:" + hashlib.sha256(" ".join(create.split()).encode()).hexdigest()[:16]


def _guarded_triggers(relation: str, triggers: Iterable[tuple[str, str]], *, tag: str, lock_timeout: str | None = None) -> str:
    """Return a DO block that makes RELATION's triggers the wanted ones, replacing only those that differ.

    TRIGGERS is (name, `CREATE TRIGGER ...;`) in creation order. Each is stamped with
    `COMMENT ON TRIGGER` carrying `_trigger_marker` of its definition, and the block compares
    that marker, not how many triggers exist: a missing trigger, one from an older release, and
    one with no marker (every database before this guard) are all replaced, each by DROP
    TRIGGER IF EXISTS and CREATE in this block's one transaction; the rest are left alone. When
    nothing differs the block returns before taking any lock, so a reapply costs no lock. It
    reports the replaced names as a notice.
    """
    wanted = list(triggers)
    values = ", ".join(f"({_sql_literal(name)}, {_sql_literal(_trigger_marker(create))})" for name, create in wanted)
    timeout = f"    SET LOCAL lock_timeout = {_sql_literal(lock_timeout)};\n" if lock_timeout else ""
    replacements = "\n".join(
        f"""    IF {_sql_literal(name)} = ANY (stale) THEN
        DROP TRIGGER IF EXISTS {name} ON {relation};
        {create}
        COMMENT ON TRIGGER {name} ON {relation} IS {_sql_literal(_trigger_marker(create))};
    END IF;"""
        for name, create in wanted
    )
    return f"""DO ${tag}$
DECLARE
    stale text[];
BEGIN
    SELECT pg_catalog.array_agg(wanted.name ORDER BY wanted.name) INTO stale
    FROM (VALUES {values}) AS wanted(name, marker)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger AS existing
        WHERE existing.tgrelid = {_sql_literal(relation)}::pg_catalog.regclass AND existing.tgname = wanted.name
          AND NOT existing.tgisinternal AND pg_catalog.obj_description(existing.oid, 'pg_trigger') = wanted.marker
    );
    IF stale IS NULL THEN
        RETURN;
    END IF;
{timeout}{replacements}
    RAISE NOTICE '% capture triggers replaced: %', {_sql_literal(relation)}, stale;
END
${tag}$
"""  # noqa: S608 -- composed of module constants only


def _ledger_capture_triggers(table: str, function: str) -> tuple[str, str]:
    """Return the guarded statement creating TABLE's four capture triggers.

    A trigger whose definition differs from the wanted one is replaced (`_guarded_triggers`).
    Guarded rather than `CREATE OR REPLACE TRIGGER` so this statement takes no lock on a
    reapply, and with a lock timeout so that a long transaction fails it, which a rerun
    repeats, instead of queueing every writer behind it.  The timeout is this statement's
    alone: the apply's other statements on the same tables wait without one.  One
    transaction per table, so no table is half covered.
    An update of `catalog_items` changes no event unless it changes an id or a kind,
    which moves history between kinds; nothing does, so it asks for a rebuild.
    """
    update = (
        f"CREATE TRIGGER identity_ledger_capture_update AFTER UPDATE OF id, kind ON {table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.identity_ledger_capture_rebuild();"
        if table == "public.catalog_items"
        else f"CREATE TRIGGER identity_ledger_capture_update AFTER UPDATE ON {table} "
        f"REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();"
    )
    return (
        f"{table} identity ledger capture triggers",
        _guarded_triggers(
            table,
            [
                (
                    "identity_ledger_capture_insert",
                    f"CREATE TRIGGER identity_ledger_capture_insert AFTER INSERT ON {table} "
                    f"REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();",
                ),
                ("identity_ledger_capture_update", update),
                (
                    "identity_ledger_capture_delete",
                    f"CREATE TRIGGER identity_ledger_capture_delete AFTER DELETE ON {table} "
                    f"REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{function}();",
                ),
                (
                    "identity_ledger_capture_truncate",
                    f"CREATE TRIGGER identity_ledger_capture_truncate AFTER TRUNCATE ON {table} "
                    "FOR EACH STATEMENT EXECUTE FUNCTION public.identity_ledger_capture_rebuild();",
                ),
            ],
            tag="capture",
            lock_timeout="30s",
        ),
    )


def _ledger_item_rows(*, scoped: bool) -> str:
    """Return the statement writing the alias-derived rows of every item, or only of `ledger_items`.

    `item_event` above, every kind in one pass, without the link rows: those
    depend on the holder and are not stored per item.  An item with no alias, or an
    alias on no item, writes nothing, exactly as `kind_alias`'s join reads them.
    """
    dirty = "JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = alias.native_id" if scoped else ""

    def side(column: str) -> str:
        return f"AND {column} IN (SELECT item_id FROM pg_temp.ledger_items)" if scoped else ""  # noqa: S608 -- composed of module constants only

    return f"""
WITH item_alias AS (
    SELECT alias.native_id, catalog_item.kind, alias.provider, alias.external_id, alias.valid_from, alias.valid_to,
           min(alias.valid_from) OVER item AS mint,
           min(alias.valid_from) FILTER (WHERE alias.provider = 'discogs') OVER item AS discogs_at
    FROM public.provider_aliases AS alias
    JOIN public.catalog_items AS catalog_item ON catalog_item.id = alias.native_id
    {dirty}
    WINDOW item AS (PARTITION BY alias.native_id)
),
moved_in AS (
    SELECT survivor_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions WHERE true {side("survivor_id")}
    UNION
    SELECT superseded_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL {side("superseded_id")}
),
moved_out AS (
    SELECT superseded_id AS item_id, valid_from AS at FROM public.catalog_item_supersessions WHERE true {side("superseded_id")}
    UNION
    SELECT survivor_id, valid_to FROM public.catalog_item_supersessions WHERE valid_to IS NOT NULL {side("survivor_id")}
),
later AS (
    SELECT item_alias.native_id, item_alias.kind, item_alias.provider, item_alias.valid_from, item_alias.discogs_at,
           row_number() OVER (
               PARTITION BY item_alias.native_id, item_alias.provider = 'musicbrainz'
               ORDER BY item_alias.valid_from, item_alias.external_id
           ) AS position
    FROM item_alias
    LEFT JOIN moved_in ON moved_in.item_id = item_alias.native_id AND moved_in.at = item_alias.valid_from
    WHERE item_alias.valid_from > item_alias.mint AND moved_in.item_id IS NULL
),
minted AS (
    INSERT INTO public.identity_ledger_item_mints (item_id, kind, at)
    SELECT DISTINCT native_id, kind, mint FROM item_alias
),
event AS (
    SELECT native_id, kind, valid_from AS at,
           CASE WHEN provider = 'musicbrainz' AND discogs_at IS NOT NULL AND position = 1
                THEN 'linked_at_ingest' ELSE 'evidence_attached' END AS type
    FROM later
    UNION ALL
    SELECT item_alias.native_id, item_alias.kind, item_alias.valid_to, 'alias_closed'
    FROM item_alias
    LEFT JOIN moved_out ON moved_out.item_id = item_alias.native_id AND moved_out.at = item_alias.valid_to
    WHERE item_alias.valid_to IS NOT NULL AND moved_out.item_id IS NULL
)
INSERT INTO public.identity_ledger_item_events (item_id, kind, at, type, events)
SELECT native_id, kind, at, type, count(*) FROM event GROUP BY 1, 2, 3, 4
"""  # noqa: S608 -- composed of module constants only


def _ledger_edition_rows(*, scoped: bool) -> str:
    """Return the statement writing `edition_events` for every edition, or only for `ledger_editions`.

    `_ledger_edition_events_select` over the stored item rows, so a rebuild reads
    the alias history once.  Each source is reached from the members of the dirty
    editions, by index, when scoped.

    Scoped, a member's edition comes from `ledger_members`, never from resolving it
    again here.  The refresh runs READ COMMITTED, so this statement sees a later
    snapshot than the one that chose the members, and a supersession committed between
    them would otherwise send a member to an edition this refresh neither deleted nor
    is writing: a unique violation, or a partial row.  As it is, every key written is a
    dirty edition, whose rows were just deleted.  That supersession's change is still in
    the log, so the next refresh moves the member, whichever way it went.
    """

    def within(column: str) -> str:
        return f"JOIN pg_temp.ledger_members AS member ON member.item_id = {column}" if scoped else ""

    edition = "resolved_member.edition_id" if scoped else "COALESCE(edition_open.survivor_id, side_event.item_id)"
    resolve = (
        "JOIN pg_temp.ledger_members AS resolved_member ON resolved_member.item_id = side_event.item_id"
        if scoped
        else _ledger_resolved("edition_open", "side_event.item_id")
    )
    sides = "\n    UNION ALL".join(
        f"""
    SELECT supersession.{side} AS item_id, supersession.valid_from AS at,
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END AS type, 1::bigint AS events
    FROM public.catalog_item_supersessions AS supersession
    {within(f"supersession.{side}")}
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = 'release'
    UNION ALL
    SELECT supersession.{side}, supersession.valid_to, 'reverted', 1::bigint
    FROM public.catalog_item_supersessions AS supersession
    {within(f"supersession.{side}")}
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id AND superseded.kind = 'release'
    WHERE supersession.valid_to IS NOT NULL"""  # noqa: S608 -- composed of module constants only
        for side in ("superseded_id", "survivor_id")
    )
    return f"""
INSERT INTO public.identity_ledger_edition_events (edition_id, at, type, events)
WITH side_event AS (
    SELECT event.item_id, event.at, event.type, event.events
    FROM public.identity_ledger_item_events AS event
    {within("event.item_id")}
    WHERE event.kind = 'release'
    UNION ALL
    SELECT holder.native_id, link.event_at, link.event, 1::bigint
    FROM public.provider_aliases AS holder
    {within("holder.native_id")}
    JOIN public.identity_link_events AS link
      ON link.provider = holder.provider AND link.entity_kind = holder.entity_kind AND link.external_id = holder.external_id
    WHERE holder.provider = 'musicbrainz' AND holder.entity_kind = 'release' AND holder.valid_to IS NULL
    UNION ALL{sides}
)
SELECT {edition}, side_event.at, side_event.type, sum(side_event.events)::bigint
FROM side_event
{resolve}
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_density_rebuild() -> str:
    """Return the statement refilling density, draining the deltas in the same snapshot.

    Mints and alias events come from the stored item rows, and link and supersession
    events from their tables, as the deltas will carry them from here on.
    """
    return f"""
WITH drained AS (DELETE FROM public.identity_ledger_density_changes RETURNING 1),
event AS (
    SELECT kind, date_trunc('month', at AT TIME ZONE 'UTC') AS month, 'minted' AS type, 'groovemap' AS dated_from, count(*) AS events
    FROM public.identity_ledger_item_mints
    GROUP BY 1, 2
    UNION ALL
    SELECT kind, date_trunc('month', at AT TIME ZONE 'UTC'), type, 'groovemap', sum(events)::bigint
    FROM public.identity_ledger_item_events
    GROUP BY 1, 2, 3
    UNION ALL
    SELECT entity_kind, date_trunc('month', event_at AT TIME ZONE 'UTC'), event,
           CASE dated_from WHEN 'musicbrainz_fullexport' THEN 'musicbrainz_fullexport' ELSE 'groovemap' END, count(*)
    FROM public.identity_link_events
    WHERE provider = 'musicbrainz' AND entity_kind IN {_LEDGER_KINDS_SQL}
    GROUP BY 1, 2, 3, 4
    UNION ALL
    SELECT superseded.kind, date_trunc('month', supersession.valid_from AT TIME ZONE 'UTC'),
           CASE supersession.cause WHEN 'catalog_reattachment' THEN 'reattached' ELSE 'promoted' END, 'groovemap', count(*)
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id
    GROUP BY 1, 2, 3
    UNION ALL
    SELECT superseded.kind, date_trunc('month', supersession.valid_to AT TIME ZONE 'UTC'), 'reverted', 'groovemap', count(*)
    FROM public.catalog_item_supersessions AS supersession
    JOIN public.catalog_items AS superseded ON superseded.id = supersession.superseded_id
    WHERE supersession.valid_to IS NOT NULL
    GROUP BY 1, 2
)
INSERT INTO public.identity_ledger_density (kind, month, type, dated_from, events)
SELECT kind, to_char(month, 'YYYY-MM'), type, dated_from, sum(events)::bigint
FROM event
GROUP BY 1, 2, 3, 4
"""  # noqa: S608 -- composed of module constants only


def _ledger_item_density(sign: int) -> str:
    """Return the statement adding SIGN times every dirty item's stored density to `ledger_density`."""
    return f"""
INSERT INTO pg_temp.ledger_density (kind, month, type, dated_from, delta)
SELECT kind, {_ledger_month("at")}, type, 'groovemap', sum(events)::bigint * {sign}
FROM (
    SELECT mint.kind, mint.at, 'minted' AS type, 1::bigint AS events
    FROM public.identity_ledger_item_mints AS mint
    JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = mint.item_id
    UNION ALL
    SELECT event.kind, event.at, event.type, event.events
    FROM public.identity_ledger_item_events AS event
    JOIN pg_temp.ledger_items AS dirty ON dirty.item_id = event.item_id
) AS stored
GROUP BY 1, 2, 3
"""  # noqa: S608 -- composed of module constants only


def _ledger_maintain_function() -> str:
    """Return `identity_ledger_maintain()`, the per-item half of the refresh.

    Reads the drained `ledger_changed` and the dirty `ledger_items`, and costs what
    those items and their editions and works hold, not what the catalog does.
    """
    columns = "kind, month, type, dated_from"
    dirty_works = "JOIN pg_temp.ledger_works AS dirty_work ON dirty_work.work_id = parent.work_id"
    summary = _ledger_work_summary_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents", dirty_works)
    work_events = _ledger_work_events_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents", dirty_works)
    evented = """SELECT DISTINCT event.edition_id
    FROM public.identity_ledger_edition_events AS event
    JOIN pg_temp.ledger_parent_editions AS dirty ON dirty.edition_id = event.edition_id"""
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_maintain()
RETURNS void
LANGUAGE plpgsql
AS $identity_ledger_maintain$
BEGIN
    -- Density first: an item's stored rows are subtracted before they are replaced.
    CREATE TEMP TABLE ledger_density (kind text, month text, type text, dated_from text, delta bigint) ON COMMIT DROP;
    WITH drained AS (DELETE FROM public.identity_ledger_density_changes RETURNING kind, month, type, dated_from, delta)
    INSERT INTO pg_temp.ledger_density SELECT * FROM drained;
    {_ledger_item_density(-1)};

    DELETE FROM public.identity_ledger_item_mints AS stored USING pg_temp.ledger_items AS dirty WHERE stored.item_id = dirty.item_id;
    DELETE FROM public.identity_ledger_item_events AS stored USING pg_temp.ledger_items AS dirty WHERE stored.item_id = dirty.item_id;
    {_ledger_item_rows(scoped=True)};
    {_ledger_item_density(1)};

    INSERT INTO public.identity_ledger_density AS density (kind, month, type, dated_from, events)
    SELECT {columns}, sum(delta)::bigint FROM pg_temp.ledger_density GROUP BY {columns}
    ON CONFLICT (kind, month, type, dated_from) DO UPDATE SET events = density.events + EXCLUDED.events;
    DELETE FROM public.identity_ledger_density WHERE events = 0;

    -- An item's edition, now; a change of edition dirtied both sides of the supersession.
    CREATE TEMP TABLE ledger_editions (edition_id uuid PRIMARY KEY) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_editions
    SELECT item_id FROM pg_temp.ledger_items
    UNION
    SELECT supersession.survivor_id
    FROM pg_temp.ledger_items AS dirty
    JOIN public.catalog_item_supersessions AS supersession ON supersession.superseded_id = dirty.item_id AND supersession.valid_to IS NULL;
    ANALYZE pg_temp.ledger_editions;

    -- Every item that resolves to a dirty edition, with that edition: this one snapshot
    -- decides where each item's rows go (see _ledger_edition_rows).
    CREATE TEMP TABLE ledger_members (item_id uuid PRIMARY KEY, edition_id uuid NOT NULL) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_members
    SELECT candidate.item_id, COALESCE(resolved.survivor_id, candidate.item_id)
    FROM (
        SELECT edition_id AS item_id FROM pg_temp.ledger_editions
        UNION
        SELECT supersession.superseded_id
        FROM pg_temp.ledger_editions AS dirty
        JOIN public.catalog_item_supersessions AS supersession ON supersession.survivor_id = dirty.edition_id AND supersession.valid_to IS NULL
    ) AS candidate
    {_ledger_resolved("resolved", "candidate.item_id")}
    WHERE COALESCE(resolved.survivor_id, candidate.item_id) IN (SELECT edition_id FROM pg_temp.ledger_editions);
    ANALYZE pg_temp.ledger_members;

    DELETE FROM public.identity_ledger_edition_events AS stored USING pg_temp.ledger_editions AS dirty WHERE stored.edition_id = dirty.edition_id;
    {_ledger_edition_rows(scoped=True)};

    -- The masters whose editions' parents may have moved: the keys logged, and the
    -- dirty items' current ones, which a supersession of the work reaches.
    CREATE TEMP TABLE ledger_masters (provider text, external_id text, group_mbid uuid) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_masters
    SELECT master.provider, master.external_id,
           CASE WHEN master.provider = 'musicbrainz' AND master.external_id ~ {_sql_literal(_LEDGER_UUID_TEXT)} THEN master.external_id::uuid END
    FROM (
        SELECT provider, external_id FROM pg_temp.ledger_changed WHERE entity_kind = 'master'
        UNION
        SELECT alias.provider, alias.external_id
        FROM pg_temp.ledger_items AS dirty
        JOIN public.provider_aliases AS alias ON alias.native_id = dirty.item_id
        WHERE alias.entity_kind = 'master' AND alias.valid_to IS NULL
    ) AS master;
    ANALYZE pg_temp.ledger_masters;

    CREATE TEMP TABLE ledger_parent_editions (edition_id uuid PRIMARY KEY) ON COMMIT DROP;
    INSERT INTO pg_temp.ledger_parent_editions
    SELECT edition_id FROM pg_temp.ledger_editions
    UNION
    SELECT side.edition_id
    FROM (
        SELECT holder.native_id
        FROM pg_temp.ledger_masters AS master
        JOIN graph.derived_from AS derived ON derived.master_id = master.external_id
        JOIN public.provider_aliases AS holder
          ON holder.provider = 'discogs' AND holder.entity_kind = 'release' AND holder.external_id = derived.release_id AND holder.valid_to IS NULL
        WHERE master.provider = 'discogs'
        UNION
        SELECT holder.native_id
        FROM pg_temp.ledger_masters AS master
        JOIN musicbrainz.releases AS mb_release ON mb_release.release_group_mbid = master.group_mbid
        JOIN public.provider_aliases AS holder
          ON holder.provider = 'musicbrainz' AND holder.entity_kind = 'release' AND holder.external_id = mb_release.mbid::text AND holder.valid_to IS NULL
    ) AS reached
    {_ledger_resolved("resolved", "reached.native_id")}
    CROSS JOIN LATERAL (VALUES (reached.native_id), (COALESCE(resolved.survivor_id, reached.native_id))) AS side (edition_id);
    ANALYZE pg_temp.ledger_parent_editions;

    -- Every work a dirty edition sat under before, and sits under now.
    CREATE TEMP TABLE ledger_works (work_id uuid PRIMARY KEY) ON COMMIT DROP;
    WITH moved AS (
        DELETE FROM public.identity_ledger_edition_parents AS stored USING pg_temp.ledger_parent_editions AS dirty
        WHERE stored.edition_id = dirty.edition_id
        RETURNING stored.work_id
    )
    INSERT INTO pg_temp.ledger_works SELECT DISTINCT work_id FROM moved;
    WITH written AS (
        INSERT INTO public.identity_ledger_edition_parents (edition_id, work_id)
        {_ledger_edition_parents_select(evented)}
        RETURNING work_id
    )
    INSERT INTO pg_temp.ledger_works SELECT DISTINCT work_id FROM written ON CONFLICT (work_id) DO NOTHING;
    ANALYZE pg_temp.ledger_works;

    DELETE FROM public.identity_ledger_work_summary AS stored USING pg_temp.ledger_works AS dirty WHERE stored.work_id = dirty.work_id;
    INSERT INTO public.identity_ledger_work_summary (work_id, event, evented_editions, repaired_editions, first_event, last_event)
    {summary};

    -- Every row of a dirty work: its neighbours span the work's whole history.
    DELETE FROM public.identity_ledger_work_events AS stored USING pg_temp.ledger_works AS dirty WHERE stored.work_id = dirty.work_id;
    INSERT INTO public.identity_ledger_work_events (event, work_id, at, prev_at, next_at)
    {work_events};

    DROP TABLE IF EXISTS pg_temp.ledger_density, pg_temp.ledger_editions, pg_temp.ledger_members, pg_temp.ledger_masters,
               pg_temp.ledger_parent_editions, pg_temp.ledger_works;
END
$identity_ledger_maintain$
"""  # noqa: S608 -- composed of module constants only


def _ledger_rebuild_function() -> str:
    """Return `identity_ledger_rebuild()`, the full recompute of the refresh.

    DELETE rather than TRUNCATE, whose ACCESS EXCLUSIVE would block every reader until
    the refresh commits.  ANALYZE because the next refresh plans against these tables.
    """
    parents = _ledger_edition_parents_select("SELECT DISTINCT edition_id FROM public.identity_ledger_edition_events")
    summary = _ledger_work_summary_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents")
    work_events = _ledger_work_events_select("public.identity_ledger_edition_events", "public.identity_ledger_edition_parents")
    tables = (*reversed(IDENTITY_LEDGER_VIEWS), "identity_ledger_item_events", "identity_ledger_item_mints")
    empty = "\n    ".join(f"DELETE FROM public.{table};" for table in tables)  # noqa: S608 -- composed of module constants only
    analyze = "\n    ".join(
        f"ANALYZE public.{table};" for table in (*IDENTITY_LEDGER_VIEWS, "identity_ledger_item_events", "identity_ledger_item_mints")
    )
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_rebuild()
RETURNS void
LANGUAGE plpgsql
AS $identity_ledger_rebuild$
BEGIN
    {empty}
    {_ledger_item_rows(scoped=False)};
    {_ledger_edition_rows(scoped=False)};
    INSERT INTO public.identity_ledger_edition_parents (edition_id, work_id)
    {parents};
    INSERT INTO public.identity_ledger_work_summary (work_id, event, evented_editions, repaired_editions, first_event, last_event)
    {summary};
    INSERT INTO public.identity_ledger_work_events (event, work_id, at, prev_at, next_at)
    {work_events};
    {_ledger_density_rebuild()};
    {analyze}
END
$identity_ledger_rebuild$
"""


def _ledger_refresh_function() -> str:
    """Return `identity_ledger_refresh(source_watermark)`, the one refresh of all four tables.

    It drains the change log, then maintains the items it names, or rebuilds when
    there has been no refresh, a rebuild was asked for, or too much of the catalog is
    dirty.  With no change it writes nothing but the state row.  The drain comes
    first: a change committed after it stays in the log for the next refresh, and
    one committed before it is visible to every statement after it.  Everything
    runs in the caller's one transaction, so a failed refresh leaves every table,
    the log, and the state row as they were.  The state row then records
    `refreshed_at`, the instant the refresh started, the duration, and the
    caller's watermark (whatever names the source state the caller refreshed from;
    NULL when it names none), and the function returns `refreshed_at`.

    A source without its triggers would silently stop the ledger following it, so
    the refresh refuses to run: a failed or partial schema apply, or a trigger
    someone disabled, fails loudly here instead of answering stale rows.
    """
    expected = len(_LEDGER_SOURCES) * len(_LEDGER_CAPTURE_TRIGGERS)
    sources = ", ".join(_sql_literal(table) + "::regclass" for table, _function in _LEDGER_SOURCES)
    return f"""
CREATE OR REPLACE FUNCTION public.identity_ledger_refresh(source_watermark jsonb DEFAULT NULL)
RETURNS timestamptz
LANGUAGE plpgsql
AS $identity_ledger_refresh$
DECLARE
    started timestamptz := clock_timestamp();
    rebuild_all boolean;
    dirty_items bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext({_sql_literal(_LEDGER_LOCK_KEY)}));
    IF (SELECT count(*) FROM pg_catalog.pg_trigger
        WHERE tgrelid IN ({sources}) AND tgname LIKE 'identity\\_ledger\\_capture\\_%' AND tgenabled IN ('O', 'A')) <> {expected} THEN
        RAISE EXCEPTION 'identity_ledger_refresh: the capture triggers are incomplete; apply the schema again'
            USING ERRCODE = 'object_not_in_prerequisite_state';
    END IF;

    CREATE TEMP TABLE ledger_changed (LIKE public.identity_ledger_changes) ON COMMIT DROP;
    WITH drained AS (DELETE FROM public.identity_ledger_changes RETURNING *)
    INSERT INTO pg_temp.ledger_changed SELECT * FROM drained;

    rebuild_all := NOT EXISTS (SELECT 1 FROM public.identity_ledger_refresh_state)
        OR EXISTS (SELECT 1 FROM pg_temp.ledger_changed AS changed WHERE changed.rebuild);

    CREATE TEMP TABLE ledger_items (item_id uuid PRIMARY KEY) ON COMMIT DROP;
    IF NOT rebuild_all THEN
        INSERT INTO pg_temp.ledger_items
        SELECT item_id FROM pg_temp.ledger_changed WHERE item_id IS NOT NULL
        UNION
        SELECT holder.native_id
        FROM (SELECT DISTINCT provider, entity_kind, external_id FROM pg_temp.ledger_changed WHERE entity_kind = 'release') AS release
        JOIN public.provider_aliases AS holder
          ON holder.provider = release.provider AND holder.entity_kind = release.entity_kind
         AND holder.external_id = release.external_id AND holder.valid_to IS NULL;
        GET DIAGNOSTICS dirty_items = ROW_COUNT;
        ANALYZE pg_temp.ledger_items;
        rebuild_all := dirty_items > (SELECT GREATEST(reltuples, 0) * {_LEDGER_REBUILD_SHARE}
                                      FROM pg_catalog.pg_class WHERE oid = 'public.catalog_items'::regclass)
                       AND dirty_items > 100000;
    END IF;

    IF rebuild_all THEN
        PERFORM public.identity_ledger_rebuild();
    ELSIF dirty_items > 0 OR EXISTS (SELECT 1 FROM public.identity_ledger_density_changes) THEN
        PERFORM public.identity_ledger_maintain();
    END IF;
    DROP TABLE IF EXISTS pg_temp.ledger_changed, pg_temp.ledger_items;

    INSERT INTO public.identity_ledger_refresh_state (singleton, refreshed_at, duration, source_watermark)
    VALUES (true, started, clock_timestamp() - started, identity_ledger_refresh.source_watermark)
    ON CONFLICT (singleton) DO UPDATE
        SET refreshed_at = EXCLUDED.refreshed_at, duration = EXCLUDED.duration, source_watermark = EXCLUDED.source_watermark;
    RETURN started;
END
$identity_ledger_refresh$
"""  # noqa: S608 -- composed of module constants only


def _ledger_retire_matviews() -> str:
    """Return the guarded migration from the materialized views, in one transaction.

    Each view is dropped only while it still is one, in reverse dependency order, so
    a second run is a no-op.  The views hold only derived rows, so nothing is lost,
    and removing the state row is what makes the next refresh build the tables and
    what keeps a reader from taking the empty tables for a refreshed ledger.
    """
    drops = "\n".join(
        f"""    IF (SELECT relkind FROM pg_catalog.pg_class WHERE oid = to_regclass('public.{view}')) = 'm' THEN
        DROP MATERIALIZED VIEW IF EXISTS public.{view};
        retired := true;
    END IF;"""  # noqa: S608 -- composed of module constants only
        for view in reversed(IDENTITY_LEDGER_VIEWS)
    )
    return f"""DO $retire$
DECLARE
    retired boolean := false;
BEGIN
{drops}
    IF retired THEN
        DELETE FROM public.identity_ledger_refresh_state;
    END IF;
END
$retire$
"""  # noqa: S608 -- composed of module constants only


def _ledger_request_rebuild_for_new_tables() -> str:
    """Return the guarded step that asks for a rebuild when a derived table is missing or never filled.

    Maintenance rewrites only the works that changed, so a derived table created on a
    ledger that already has rows would stay empty or partial until something forced a
    full rebuild.  This runs before any table is created: a ledger that has been
    refreshed (its state row exists) and lacks one of `IDENTITY_LEDGER_VIEWS` gets a
    rebuild request, which the next `identity_ledger_refresh()` serves.  It also heals a
    database an earlier release already upgraded without one (v0.11.0 left a derived table
    empty beside a filled `identity_ledger_work_summary`), and likewise
    `identity_ledger_work_events`, which a filled ledger always has rows in.
    A fresh database has no state row, and a rerun finds every table, filled, or a request
    already waiting, so neither adds one.  The retirement runs first and removes the state
    row itself, so the two never both ask.
    """
    missing = " OR ".join(f"to_regclass('public.{table}') IS NULL" for table in IDENTITY_LEDGER_VIEWS)
    # The emptiness check is dynamic: a static reference to a table that does not exist yet fails to parse.
    return f"""DO $request$
DECLARE
    unfilled boolean := false;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.identity_ledger_refresh_state) OR to_regclass('public.identity_ledger_changes') IS NULL THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.identity_ledger_changes WHERE rebuild) THEN
        RETURN;
    END IF;
    IF {missing} THEN
        unfilled := true;
    ELSE
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.identity_ledger_work_summary)'
            ' AND NOT EXISTS (SELECT 1 FROM public.identity_ledger_work_events)' INTO unfilled;
    END IF;
    IF unfilled THEN
        INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);
    END IF;
END
$request$
"""  # noqa: S608 -- composed of module constants only


# Declared after `_GRAPH_STATEMENTS` because the triggers and the refresh reach
# `graph.derived_from` as well as the identity and MusicBrainz tables.  The
# triggers precede the refresh function: until they all exist the refresh refuses
# to run, so no build can miss a change made before capture started.
_IDENTITY_LEDGER_STATEMENTS: list[tuple[str, str]] = [
    # One row, written only by the refresh; absent until the first one.
    (
        "identity_ledger_refresh_state table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_refresh_state (
            singleton        BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
            refreshed_at     TIMESTAMPTZ NOT NULL,
            duration         INTERVAL NOT NULL,
            source_watermark JSONB
        )
        """,
    ),
    ("identity ledger materialized views retirement", _ledger_retire_matviews()),
    ("identity ledger rebuild request for new derived tables", _ledger_request_rebuild_for_new_tables()),
    (
        "identity_ledger_edition_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_edition_events (
            edition_id UUID NOT NULL,
            at         TIMESTAMPTZ NOT NULL,
            type       TEXT NOT NULL,
            events     BIGINT NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_edition_events_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_key ON public.identity_ledger_edition_events (edition_id, at, type)",
    ),
    # The works list in a time window reads the event rows in its range,
    # optionally of one type.
    (
        "idx_identity_ledger_edition_events_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_at ON public.identity_ledger_edition_events (at)",
    ),
    (
        "idx_identity_ledger_edition_events_type_at",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_events_type_at ON public.identity_ledger_edition_events (type, at)",
    ),
    (
        "identity_ledger_edition_parents table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_edition_parents (
            edition_id UUID NOT NULL,
            work_id    UUID NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_edition_parents_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_edition_parents_key ON public.identity_ledger_edition_parents (edition_id, work_id)",
    ),
    # A refresh reads a dirty work's editions.
    (
        "idx_identity_ledger_edition_parents_work",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_edition_parents_work ON public.identity_ledger_edition_parents (work_id)",
    ),
    (
        "identity_ledger_work_summary table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_work_summary (
            work_id           UUID NOT NULL,
            event             TEXT NOT NULL,
            evented_editions  BIGINT NOT NULL,
            repaired_editions BIGINT NOT NULL,
            first_event       TIMESTAMPTZ NOT NULL,
            last_event        TIMESTAMPTZ NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_work_summary_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_key ON public.identity_ledger_work_summary (event, work_id)",
    ),
    # The works list's page: one event filter, most recent event first.
    (
        "idx_identity_ledger_work_summary_page",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_page ON public.identity_ledger_work_summary (event, last_event DESC, work_id)",
    ),
    # A refresh replaces a dirty work's rows.
    (
        "idx_identity_ledger_work_summary_work",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_summary_work ON public.identity_ledger_work_summary (work_id)",
    ),
    # Retired (gm-database-schema-ahg8): the works list's per-day rollup. catalog-api v0.15.2 reads
    # `identity_ledger_work_events` instead, so nothing reads this table. Dropping it takes its two
    # indexes with it, and it is no longer filled by a rebuild or a refresh. It must stay a
    # DROP ... IF EXISTS: a database that never had it, or that already dropped it, is a no-op.
    (
        "identity_ledger_work_summary_day table retired",
        "DROP TABLE IF EXISTS public.identity_ledger_work_summary_day",
    ),
    # The works list in a [since, until) window (gm-database-schema-xq8r): one row per work,
    # filter, and distinct event instant, with the work's neighbouring instants, so the window's
    # total and its page read the rows in range from an index instead of grouping the events
    # per work.
    (
        "identity_ledger_work_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_work_events (
            event   TEXT NOT NULL,
            work_id UUID NOT NULL,
            at      TIMESTAMPTZ NOT NULL,
            prev_at TIMESTAMPTZ,
            next_at TIMESTAMPTZ
        )
        """,
    ),
    (
        "idx_identity_ledger_work_events_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_work_events_key ON public.identity_ledger_work_events (event, work_id, at)",
    ),
    # Both reads of a window, index-only: the total counts each work's first instant in it (at in
    # the window, prev_at NULL or before since), in any order; the page reads each work's last
    # (next_at NULL or at or after until), most recent first.  One index rather than one per read,
    # because a rebuild's cost is these random-order inserts (architecture notes, "Measured").
    # A refresh deletes a dirty work's rows through the key, skipping over its few filters.
    (
        "idx_identity_ledger_work_events_page",
        "CREATE INDEX IF NOT EXISTS idx_identity_ledger_work_events_page "
        "ON public.identity_ledger_work_events (event, at DESC, work_id) INCLUDE (prev_at, next_at)",
    ),
    (
        "identity_ledger_density table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_density (
            kind       TEXT NOT NULL,
            month      TEXT NOT NULL,
            type       TEXT NOT NULL,
            dated_from TEXT NOT NULL,
            events     BIGINT NOT NULL
        )
        """,
    ),
    (
        "idx_identity_ledger_density_key",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_ledger_density_key ON public.identity_ledger_density (kind, month, type, dated_from)",
    ),
    # Each item's mint and alias events as the last refresh computed them, which a
    # later refresh subtracts from density.  Mints get their own table because
    # every item has one and most have nothing else, so this is the ledger's largest
    # table and the row is kept to three columns.
    (
        "identity_ledger_item_mints table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_item_mints (
            item_id UUID PRIMARY KEY,
            at      TIMESTAMPTZ NOT NULL,
            kind    TEXT NOT NULL
        )
        """,
    ),
    (
        "identity_ledger_item_events table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_item_events (
            item_id UUID NOT NULL,
            at      TIMESTAMPTZ NOT NULL,
            type    TEXT NOT NULL,
            kind    TEXT NOT NULL,
            events  BIGINT NOT NULL,
            PRIMARY KEY (item_id, at, type)
        )
        """,
    ),
    # What changed since the last refresh, appended in the writer's transaction
    # and drained by the refresh.  An item, a provider key, or a request to rebuild.
    # No key and no index: see the note above, and the refresh reads it whole.
    (
        "identity_ledger_changes table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_changes (
            item_id     UUID,
            provider    TEXT,
            entity_kind TEXT,
            external_id TEXT,
            rebuild     BOOLEAN NOT NULL DEFAULT false
        )
        """,
    ),
    (
        "identity_ledger_density_changes table",
        """
        CREATE TABLE IF NOT EXISTS identity_ledger_density_changes (
            kind       TEXT NOT NULL,
            month      TEXT NOT NULL,
            type       TEXT NOT NULL,
            dated_from TEXT NOT NULL,
            delta      BIGINT NOT NULL
        )
        """,
    ),
    # Maintenance finds a closed supersession by its superseded item, which the
    # partial index on current rows cannot answer.
    (
        "idx_catalog_item_supersessions_superseded_all",
        "CREATE INDEX IF NOT EXISTS idx_catalog_item_supersessions_superseded_all ON public.catalog_item_supersessions (superseded_id)",
    ),
    *_ledger_capture_functions(),
    *(_ledger_capture_triggers(table, function) for table, function in _LEDGER_SOURCES),
    (
        "identity_ledger_request_rebuild function",
        """
CREATE OR REPLACE FUNCTION public.identity_ledger_request_rebuild()
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $identity_ledger_request_rebuild$
    INSERT INTO public.identity_ledger_changes (rebuild) VALUES (true);
$identity_ledger_request_rebuild$
""",
    ),
    ("identity_ledger_maintain function", _ledger_maintain_function()),
    ("identity_ledger_rebuild function", _ledger_rebuild_function()),
    ("identity_ledger_refresh function", _ledger_refresh_function()),
    ("identity_ledger_verify function", _ledger_verify_function()),
]


# What the upgrade to the tables added, removed again, for the rollback in
# `docs/architecture.md`.  Nothing here touches a source's rows, the tables hold only
# derived rows, and emptying the state row is what the previous release reads as "not
# refreshed yet" once its statements have recreated the views.
IDENTITY_LEDGER_ROLLBACK_STATEMENTS: tuple[str, ...] = (
    *(
        f"DROP TRIGGER IF EXISTS identity_ledger_capture_{operation} ON {table}"
        for table, _function in _LEDGER_SOURCES
        for operation in _LEDGER_CAPTURE_TRIGGERS
    ),
    *(
        f"DROP FUNCTION IF EXISTS public.{name}()"
        for name in (
            *(function for _table, function in _LEDGER_SOURCES),
            "identity_ledger_capture_rebuild",
            "identity_ledger_request_rebuild",
            "identity_ledger_maintain",
            "identity_ledger_rebuild",
            "identity_ledger_verify",
        )
    ),
    "DROP INDEX IF EXISTS public.idx_catalog_item_supersessions_superseded_all",
    "DROP TABLE IF EXISTS " + ", ".join(f"public.{table}" for table in (*IDENTITY_LEDGER_VIEWS, *IDENTITY_LEDGER_STORES)),
    "DELETE FROM public.identity_ledger_refresh_state",
)


def _entity_schema_statements() -> Iterator[tuple[str, str]]:
    """Yield each Discogs entity table followed by its shared indexes.

    Every statement is a plain string, never a `psycopg.sql` composition. The table names are the
    module constant `_ENTITY_TABLES`, not input, and the initializer's no-op probe (`_noop_probe`)
    reads only strings: a composed `CREATE INDEX IF NOT EXISTS` or `ADD COLUMN IF NOT EXISTS` is
    sent on every run, and takes SHARE or ACCESS EXCLUSIVE on its table even when the index or
    column already exists, so a re-run against a finished schema stopped behind any open reader or
    writer of these four tables (gm-database-schema-3o3j).
    """
    for table_name in _ENTITY_TABLES:
        yield (
            f"{table_name} table",
            f"""
                CREATE TABLE IF NOT EXISTS {table_name} (
                    data_id    VARCHAR PRIMARY KEY,
                    hash       VARCHAR NOT NULL,
                    data       JSONB   NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """,
        )
        # The `hash` index is retired, not created: see `_UNREAD_INDEX_DROPS`. Its statement keeps its
        # name and its place, which `tests/test_identity_schema.py` pins, and drops the index where
        # an earlier release built it.
        yield (f"idx_{table_name}_hash", _drop_unread_index(f"public.idx_{table_name}_hash"))
        index_name = f"idx_{table_name}_updated_at"
        yield (index_name, f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name} (updated_at)")
        yield (f"{table_name} add gm_item_id column", f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS gm_item_id UUID")
        gm_index_name = f"idx_{table_name}_gm_item_id"
        yield (gm_index_name, f"CREATE INDEX IF NOT EXISTS {gm_index_name} ON {table_name} (gm_item_id)")
        # The producer stamps every record with the version of the dump it came from.
        # `discogs-sql-loader` guards its upserts with it, so a late event from an older dump cannot
        # overwrite a newer row. Expand only: nullable, no default and no backfill, so a row written
        # before reads NULL (version unknown) and a writer that does not name the column is unaffected.
        yield (f"{table_name} add dump_version column", f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS dump_version TEXT")


# A btree entry cannot exceed 2704 bytes after compression, so a btree over a name or a
# title refuses the whole document the first time an unbounded one arrives. These six
# indexes exist for `=` and nothing reads them in order, so they are hash indexes now,
# which store a 32-bit hash per entry whatever the value's length. `IF NOT EXISTS` alone
# would keep the btree of the same name on a database that has one, so each is dropped
# first, only while it is still something other than a hash index. The drop loses nothing
# a reader could see: the index of that name comes back in the statement that follows.
_RETIRED_BTREE_INDEXES: tuple[str, ...] = (
    "public.idx_artists_name",
    "public.idx_labels_name",
    "public.idx_masters_title",
    "public.idx_releases_title",
    "musicbrainz.idx_mb_artists_name",
    "musicbrainz.idx_mb_labels_name",
)

_RETIRE_BTREE_INDEX = """
DO $retire_{tag}$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_class AS relation
        JOIN pg_am AS method ON method.oid = relation.relam
        WHERE relation.oid = to_regclass('{index}')
          AND method.amname <> 'hash'
    ) THEN
        DROP INDEX {index};
    END IF;
END
$retire_{tag}$
"""


def _retired_btree_index_statements() -> list[tuple[str, str]]:
    """Return the guarded drops that let a hash index take over a btree's name."""
    return [
        (f"{index} hash index migration", _RETIRE_BTREE_INDEX.format(tag=index.rsplit(".", 1)[-1], index=index).strip())
        for index in _RETIRED_BTREE_INDEXES
    ]


# idx_mb_rels_source (source_mbid) is retired and stays retired. It was first dropped because
# relationships_natural_key led with source_mbid; that constraint is gone too, so no index leads with
# source_mbid. A source_mbid lookup is answered by idx_mb_rels_endpoint_source (source_entity_type,
# target_entity_type, source_mbid) through PostgreSQL 18's B-tree skip scan, and no reader makes one
# without the endpoint types (see docs/architecture.md, "MusicBrainz relationships: the hash key").
# Dropped where it exists, never recreated.
_MUSICBRAINZ_RETIRED_INDEXES: list[tuple[str, str]] = [
    (
        "idx_mb_rels_source retire",
        """DO $retire_mb_rels_source$
        BEGIN
            IF to_regclass('musicbrainz.idx_mb_rels_source') IS NOT NULL THEN
                DROP INDEX IF EXISTS musicbrainz.idx_mb_rels_source;
            END IF;
        END
        $retire_mb_rels_source$""",
    ),
]


# ── Title search side tables (gm-database-schema-fi4a, gm-database-schema-nu0c) ──
# Ranking a common title term ("love": 497k of 19.6M releases on lux) had to compute
# `to_tsvector` for every match, which detoasts the whole `releases.data` document per match
# (about 4.7 buffers each, 54 GB of toast). `public.release_search` stores that vector, one
# narrow row per release, so a ranking reads the side table and touches `releases` only for
# the rows that survive its LIMIT. A side table rather than a column on `releases`: adding
# and filling a column rewrites every release row (19.6M new tuples, each inserted into every
# index on `releases`), while the side table is created empty and filled without writing to
# `releases` at all. See docs/architecture.md, "Release title search vector".
# `public.master_search` is the same design for `masters` (gm-database-schema-nu0c), carrying
# the master's year for the decade facet as well; see "Master title search vector".
#
# Each side table is declared once, as a `_SearchSideTable`, and every statement below is
# generated from that declaration, so the two tables share one implementation. A carried
# column is always its expression over the entity row (its `data`, or for release_search's
# media columns its `media`). Triggers on the entity table keep it current, so no loader changes:
#
# - insert: one set-based upsert per statement over its transition table;
# - update: per row, and only when the statement sets one of `watched` (`data_id` or `data`).
#   The loader's `updated_at` refresh of every unchanged record and its media and identity
#   backfills set neither, so they pay nothing here. A statement trigger cannot name columns
#   and would recompute, and detoast, every one of those rows;
# - delete: one set-based delete per statement (the loader's stale-row purge);
# - truncate: empties the side table;
# - a `partial` update: per row, when a statement changes one other entity column (the
#   loader's `media` backfill), rewriting only the carried columns computed from it, so it
#   never detoasts `data`.
#
# The capture functions are SECURITY DEFINER, so a role that may write the entity table needs
# no grant on its side table. Existing rows are filled by `CALL public.<side>_backfill()`, which
# the operator runs once; the initializer does not, because on lux it reads every document
# once, about a quarter of an hour for releases (see the architecture notes).


@dataclass(frozen=True)
class _SearchSideTable:
    """One title search side table: `public.<name>`, one row per row of `public.<source>`.

    `columns` are (name, declaration, expression) for every column after the key. The first
    is the TSVECTOR the GIN index covers. Each expression maps the alias of an entity row to
    that column's value computed from the row, and is the only definition of the value: the
    triggers, the backfill and the drift check all use it.

    `reads` names the entity columns other than `data_id` and `data` the expressions read.

    `added` names the carried columns a deployed table may predate. Each gets an `ALTER TABLE
    ... ADD COLUMN IF NOT EXISTS`, which the initializer skips, taking no lock, once the column
    exists, and which must therefore declare a nullable column. The backfill fills them.

    `partial` is (entity column, carried columns): a fifth row trigger, fired only when an
    UPDATE changes that entity column, rewrites just those carried columns, which must be
    computed from that entity column alone. The update trigger on `watched` still rewrites
    every carried column.
    """

    source: str
    name: str
    key: str
    index: str
    columns: tuple[tuple[str, str, Callable[[str], str]], ...]
    watched: str = "data_id, data"
    reads: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    partial: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def triggers(self) -> tuple[str, ...]:
        """Return every capture trigger's operation: the four, then one `update_<column>` per partial."""
        return (*_SEARCH_TRIGGERS, *(f"update_{column}" for column, _carried in self.partial))

    @property
    def column_names(self) -> str:
        return ", ".join(column for column, _declaration, _expression in self.columns)

    def rows(self, select: str, *, alias: str) -> str:
        """Return a FROM item, ALIAS, of the rows SELECT reads, each row's `data` detoasted once.

        SELECT is the FROM and WHERE of a query over entity rows, or `NULL` to read a trigger's
        `NEW`. Every `->` or `->>` over a toasted `data` detoasts the whole document again, so
        carried columns that read several of its keys would read each document once per key
        (four times for release_search, a quarter of its backfill). `data #> '{}'` hands back
        the detoasted document unchanged, and OFFSET 0 keeps the planner from inlining it into
        every reference.
        """
        if select == "NULL":
            columns = ", ".join(("NEW.data_id AS data_id", "NEW.data #> '{}' AS data", *(f"NEW.{column} AS {column}" for column in self.reads)))
            return f"(SELECT {columns} OFFSET 0) AS {alias}"
        columns = ", ".join(("data_id", "data #> '{}' AS data", *self.reads))
        return f"(SELECT {columns} {select} OFFSET 0) AS {alias}"

    def values(self, row: str) -> str:
        """Return every carried column's expression over the entity row or alias ROW."""
        return ", ".join(expression(row) for _column, _declaration, expression in self.columns)

    def differs(self, stored: str, computed: str) -> str:
        """Return the condition that the side row STORED differs from COMPUTED, a row or the values."""
        if len(self.columns) == 1:
            return f"{stored}.{self.columns[0][0]} IS DISTINCT FROM {computed}"
        return f"({', '.join(f'{stored}.{column}' for column, _declaration, _expression in self.columns)}) IS DISTINCT FROM ({computed})"


_SEARCH_TRIGGERS = ("insert", "update", "delete", "truncate")

# The backfill's lock wait, and its pause before trying again. A batch waits at most this long
# for a writer of the side table to commit, so a long transaction that wrote an entity row
# never queues every later loader statement behind the backfill.
SEARCH_BACKFILL_LOCK_TIMEOUT = "500ms"
_SEARCH_BACKFILL_LOCK_PAUSE_S = 0.5


def _title_tsvector(row: str) -> str:
    """Return the title vector over the `data` of the row or alias ROW."""
    return f"to_tsvector('english', COALESCE({row}.data->>'title', ''))"


def _search_upsert(table: _SearchSideTable) -> str:
    """Return the ON CONFLICT clause of a capture upsert, which rewrites a row only when it changed."""
    names = [column for column, _declaration, _expression in table.columns]
    if len(names) == 1:
        changed = f"{table.name}.{names[0]} IS DISTINCT FROM EXCLUDED.{names[0]}"
    else:
        changed = f"({', '.join(f'{table.name}.{name}' for name in names)}) IS DISTINCT FROM ({', '.join(f'EXCLUDED.{name}' for name in names)})"
    assignments = ", ".join(f"{name} = EXCLUDED.{name}" for name in names)
    return f"ON CONFLICT ({table.key}) DO UPDATE SET {assignments} WHERE {changed}"


def _search_capture_function(table: _SearchSideTable, event: str, body: str) -> tuple[str, str]:
    """Return a SECURITY DEFINER capture function that acts only as a trigger on the entity table.

    A trigger function cannot be called, but any role that may create a table could attach it
    to one and have it write, or truncate, the side table as its owner. So it refuses to run
    on any other table, and PUBLIC loses EXECUTE: creating a trigger needs EXECUTE, firing one
    does not, so the loaders' writes to the entity table are unaffected.
    """
    name = f"{table.name}_capture_{event}"
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS ${name}$
BEGIN
    IF TG_TABLE_SCHEMA <> 'public' OR TG_TABLE_NAME <> '{table.source}' THEN
        RAISE EXCEPTION '{name} fires only on public.{table.source}, not on %.%', TG_TABLE_SCHEMA, TG_TABLE_NAME;
    END IF;
{body}
    RETURN NULL;
END
${name}$;
REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC
""",
    )


def _search_capture_functions(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return the four capture functions, inserted, updated, deleted and truncated."""
    upsert = _search_upsert(table)
    return [
        _search_capture_function(
            table,
            "inserted",
            f"""    INSERT INTO public.{table.name} ({table.key}, {table.column_names})
    SELECT n.data_id, {table.values("n")} FROM {table.rows("FROM new_rows", alias="n")}
    {upsert};""",  # noqa: S608 -- composed of module constants only
        ),
        _search_capture_function(
            table,
            "updated",
            f"""    IF NEW.data_id IS DISTINCT FROM OLD.data_id THEN
        DELETE FROM public.{table.name} WHERE {table.key} = OLD.data_id;
    END IF;
    INSERT INTO public.{table.name} ({table.key}, {table.column_names})
    SELECT n.data_id, {table.values("n")} FROM {table.rows("NULL", alias="n")}
    {upsert};""",  # noqa: S608 -- composed of module constants only
        ),
        _search_capture_function(table, "deleted", f"    DELETE FROM public.{table.name} AS s USING old_rows AS o WHERE s.{table.key} = o.data_id;"),  # noqa: S608 -- module constants only
        _search_capture_function(table, "truncated", f"    TRUNCATE public.{table.name};"),
        *(_search_partial_capture_function(table, column, carried) for column, carried in table.partial),
    ]


def _search_partial_capture_function(table: _SearchSideTable, column: str, carried: tuple[str, ...]) -> tuple[str, str]:
    """Return the capture function rewriting only CARRIED, the columns computed from entity COLUMN.

    It reads NEW's COLUMN and nothing else of the row, so an UPDATE that changes only that
    column never detoasts `data`. A release with no side row yet (before the backfill reaches
    it) is left for the backfill; the update trigger on `watched` rewrites these columns too.
    """
    expressions = {name: expression for name, _declaration, expression in table.columns}
    assignments = ", ".join(f"{name} = {expressions[name]('NEW')}" for name in carried)
    stored = ", ".join(f"s.{name}" for name in carried)
    computed = ", ".join(expressions[name]("NEW") for name in carried)
    changed = f"s.{carried[0]} IS DISTINCT FROM {computed}" if len(carried) == 1 else f"({stored}) IS DISTINCT FROM ({computed})"
    return _search_capture_function(
        table,
        f"{column}_updated",
        f"""    UPDATE public.{table.name} AS s SET {assignments}
    WHERE s.{table.key} = NEW.data_id AND {changed};""",  # noqa: S608 -- composed of module constants only
    )


def _search_backfill_lock_function(table: _SearchSideTable) -> tuple[str, str]:
    """Return the function a backfill batch takes its lock with, waiting in bounded tries.

    SHARE on the side table conflicts with the ROW EXCLUSIVE every capture trigger takes to
    write it, and with nothing a reader takes. Holding it, a batch never waits on a trigger's
    uncommitted row, which is what deadlocked an unlocked backfill against a concurrent load,
    and no trigger can change a row's values between the batch's read and its commit, so the
    batch writes exactly what the triggers would. A trigger waits at most one batch.
    The lock is held to the end of the caller's transaction.
    """
    name = f"{table.name}_backfill_lock"
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}()
RETURNS void
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
SET lock_timeout = {_sql_literal(SEARCH_BACKFILL_LOCK_TIMEOUT)}
AS ${name}$
BEGIN
    LOOP
        BEGIN
            LOCK TABLE public.{table.name} IN SHARE MODE;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            PERFORM pg_catalog.pg_sleep({_SEARCH_BACKFILL_LOCK_PAUSE_S});
        END;
    END LOOP;
END
${name}$;
REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC
""",
    )


def _search_backfill_step(name: str, signature: str, returns: str, body: str) -> tuple[str, str]:
    """Return one backfill step: a function holding all of a batch's SQL, with a pinned search_path.

    The procedure cannot pin its own search_path (a procedure with a SET clause cannot COMMIT),
    so it runs no SQL of its own beyond calling these. SECURITY INVOKER: the caller writes as
    themselves. PUBLIC loses EXECUTE; only the schema owner runs a backfill.
    """
    return (
        f"{name} function",
        f"""
CREATE OR REPLACE FUNCTION public.{name}({signature})
RETURNS {returns}
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS ${name}$
{body}
${name}$;
REVOKE ALL ON FUNCTION public.{name}({", ".join(argument.split()[1] for argument in signature.split(", ")) if signature else ""}) FROM PUBLIC
""",
    )


def _search_backfill_statements(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return the procedure that fills the side table for the entity rows already there, and its steps.

    Two passes of short transactions, each holding `<side>_backfill_lock()`, so no snapshot is
    held for hours, the only lock on the entity table is the ACCESS SHARE of a read, and a
    concurrent load is never lost or overwritten:

    1. Physical batches of `batch_pages` heap pages (a TID range scan), committed one by one.
       Reading in heap order reads the toast in the order it was written, which is what makes
       the pass fast. `first_page` resumes an interrupted run from its last progress notice.
       It upserts, rewriting a side row only when one of its values differs from the entity
       row's, so it also fills columns added to a populated table (`added`) and repairs stale
       rows. That cannot overwrite a newer trigger write: the batch reads after taking its
       lock, so it sees every committed trigger write's entity row, and a trigger still to run
       waits for the batch and writes after it.
    2. The rows still missing, found by one read-only anti-join and added in batches. A row
       moved by an update that sets neither `data_id` nor `data` (the loader's `updated_at`
       refresh) fires no trigger and may have moved behind pass 1; one statement's snapshot
       sees every row exactly once, wherever it is.

    The procedure is SECURITY INVOKER with no SET clause, which it needs to COMMIT. Every
    statement that names a function or an operator runs in a step function with a pinned
    search_path, so a schema on the caller's search_path cannot substitute its own `to_tsvector`
    or `->>`. Run it with CALL outside a transaction block.
    """
    side, source, key = table.name, table.source, table.key
    missing = f"{side}_missing"
    pages = _search_backfill_step(
        f"{side}_backfill_pages",
        "first_page bigint, page_count integer",
        "void",
        f"""BEGIN
    PERFORM public.{side}_backfill_lock();
    INSERT INTO public.{side} ({key}, {table.column_names})
    SELECT r.data_id, {table.values("r")}
    FROM {table.rows(f"FROM public.{source} WHERE ctid >= format('(%s,0)', first_page)::tid AND ctid < format('(%s,0)', first_page + page_count)::tid", alias="r")}
    {_search_upsert(table)};
END""",  # noqa: S608 -- composed of module constants only
    )
    find_missing = _search_backfill_step(
        f"{side}_backfill_find_missing",
        "",
        "bigint",
        f"""BEGIN
    IF to_regclass('pg_temp.{missing}') IS NOT NULL THEN
        DROP TABLE IF EXISTS pg_temp.{missing};
    END IF;
    CREATE TEMPORARY TABLE {missing} AS
    SELECT r.data_id FROM public.{source} AS r
    WHERE NOT EXISTS (SELECT 1 FROM public.{side} AS s WHERE s.{key} = r.data_id);
    RETURN (SELECT count(*) FROM pg_temp.{missing});
END""",  # noqa: S608 -- composed of module constants only
    )
    add_missing = _search_backfill_step(
        f"{side}_backfill_add_missing",
        "batch_rows integer",
        "boolean",
        f"""BEGIN
    PERFORM public.{side}_backfill_lock();
    WITH batch AS (
        DELETE FROM pg_temp.{missing}
        WHERE ctid IN (SELECT ctid FROM pg_temp.{missing} LIMIT batch_rows)
        RETURNING data_id
    )
    INSERT INTO public.{side} ({key}, {table.column_names})
    SELECT r.data_id, {table.values("r")}
    FROM {table.rows(f"FROM public.{source} WHERE data_id IN (SELECT data_id FROM batch)", alias="r")}
    ON CONFLICT ({key}) DO NOTHING;
    IF EXISTS (SELECT 1 FROM pg_temp.{missing}) THEN
        RETURN true;
    END IF;
    DROP TABLE IF EXISTS pg_temp.{missing};
    RETURN false;
END""",  # noqa: S608 -- composed of module constants only
    )
    procedure = f"""
CREATE OR REPLACE PROCEDURE public.{side}_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)
LANGUAGE plpgsql
AS ${side}_backfill$
DECLARE
    pages bigint := pg_catalog.pg_relation_size('public.{source}'::pg_catalog.regclass) / pg_catalog.current_setting('block_size')::bigint;
    page bigint := first_page;
    batches bigint := 0;
    missing bigint;
    more boolean := true;
BEGIN
    IF batch_pages IS NULL OR batch_pages < 1 THEN
        RAISE EXCEPTION 'batch_pages must be positive, not %', batch_pages;
    END IF;
    WHILE page < pages LOOP
        PERFORM public.{side}_backfill_pages(page, batch_pages);
        page := page + batch_pages;
        COMMIT;
        batches := batches + 1;
        IF pg_catalog.mod(batches, 100) = 0 THEN
            RAISE NOTICE '{side} backfill: % of % heap pages read', page, pages;
        END IF;
    END LOOP;
    missing := public.{side}_backfill_find_missing();
    COMMIT;
    WHILE more LOOP
        more := public.{side}_backfill_add_missing(10000);
        COMMIT;
    END LOOP;
    RAISE NOTICE '{side} backfill: % heap pages read, % {source} added after them', pages, missing;
END
${side}_backfill$;
REVOKE ALL ON PROCEDURE public.{side}_backfill(integer, bigint) FROM PUBLIC
"""
    return [pages, find_missing, add_missing, (f"{side}_backfill procedure", procedure)]


def _search_drift_function(table: _SearchSideTable) -> tuple[str, str]:
    """Return the function counting how far the side table is from its entity table.

    `missing` and `orphaned` read only keys. `stale` recomputes every row's values, so it reads
    every document: as long as the backfill's first pass, and run on purpose, after a backfill.
    """
    side, source, key = table.name, table.source, table.key
    return (
        f"{side}_drift function",
        f"""
CREATE OR REPLACE FUNCTION public.{side}_drift()
RETURNS TABLE (missing bigint, orphaned bigint, stale bigint)
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS ${side}_drift$
SELECT (SELECT count(*) FROM public.{source} AS r
        WHERE NOT EXISTS (SELECT 1 FROM public.{side} AS s WHERE s.{key} = r.data_id)),
       (SELECT count(*) FROM public.{side} AS s
        WHERE NOT EXISTS (SELECT 1 FROM public.{source} AS r WHERE r.data_id = s.{key})),
       (SELECT count(*) FROM {table.rows(f"FROM public.{source}", alias="r")} JOIN public.{side} AS s ON s.{key} = r.data_id
        WHERE {table.differs("s", table.values("r"))})
${side}_drift$
""",  # noqa: S608 -- composed of module constants only
    )


def _search_triggers(table: _SearchSideTable) -> tuple[str, str]:
    """Return the guarded statement creating the capture triggers on the entity table.

    Guarded, as the identity ledger's are, so a reapply takes no lock on the entity table. The
    first apply, and the first after a trigger's definition changes, drops and recreates just
    the triggers that differ (`_guarded_triggers`) under SHARE ROW EXCLUSIVE on it, for the
    milliseconds the CREATEs take:
    readers are not blocked, writers wait. It runs under the initializer's lock timeout and
    retries rather than queueing every writer behind a long transaction.
    """
    side, source = table.name, table.source
    relation = f"public.{source}"
    # Named update_<column>, so it sorts, and fires, after the update trigger: when one statement
    # sets both, the update trigger has already written these columns and this one writes nothing.
    partials = [
        (
            f"{side}_capture_update_{column}",
            f"CREATE TRIGGER {side}_capture_update_{column} AFTER UPDATE OF {column} ON {relation} "
            f"FOR EACH ROW WHEN (OLD.{column} IS DISTINCT FROM NEW.{column}) EXECUTE FUNCTION public.{side}_capture_{column}_updated();",
        )
        for column, _carried in table.partial
    ]
    return (
        f"{source} {side} capture triggers",
        _guarded_triggers(
            relation,
            [
                (
                    f"{side}_capture_insert",
                    f"CREATE TRIGGER {side}_capture_insert AFTER INSERT ON {relation} "
                    f"REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_inserted();",
                ),
                (
                    f"{side}_capture_update",
                    f"CREATE TRIGGER {side}_capture_update AFTER UPDATE OF {table.watched} ON {relation} "
                    f"FOR EACH ROW EXECUTE FUNCTION public.{side}_capture_updated();",
                ),
                (
                    f"{side}_capture_delete",
                    f"CREATE TRIGGER {side}_capture_delete AFTER DELETE ON {relation} "
                    f"REFERENCING OLD TABLE AS old_rows FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_deleted();",
                ),
                (
                    f"{side}_capture_truncate",
                    f"CREATE TRIGGER {side}_capture_truncate AFTER TRUNCATE ON {relation} "
                    f"FOR EACH STATEMENT EXECUTE FUNCTION public.{side}_capture_truncated();",
                ),
                *partials,
            ],
            tag=f"{side}_triggers",
        ),
    )


def _search_statements(table: _SearchSideTable) -> list[tuple[str, str]]:
    """Return every statement of one side table, in the order they must run.

    The table and its index first, then the functions, and the triggers that call them last.
    """
    width = max(len(name) for name in (table.key, *(column for column, _declaration, _expression in table.columns)))
    columns = ",\n".join(
        f"            {name:<{width}} {declaration}"
        for name, declaration in ((table.key, "VARCHAR  PRIMARY KEY"), *((column, declaration) for column, declaration, _expression in table.columns))
    )
    vector = table.columns[0][0]
    declarations = {name: declaration for name, declaration, _expression in table.columns}
    return [
        (f"{table.name} table", f"CREATE TABLE IF NOT EXISTS public.{table.name} (\n{columns}\n        )"),
        *(
            (f"{table.name}.{column} column", f"ALTER TABLE public.{table.name} ADD COLUMN IF NOT EXISTS {column} {declarations[column]}")
            for column in table.added
        ),
        (table.index, f"CREATE INDEX IF NOT EXISTS {table.index} ON public.{table.name} USING GIN ({vector})"),
        *_search_capture_functions(table),
        _search_backfill_lock_function(table),
        *_search_backfill_statements(table),
        _search_drift_function(table),
        _search_triggers(table),
    ]


def _search_rollback_statements(table: _SearchSideTable) -> tuple[str, ...]:
    """Return the statements removing everything `_search_statements` creates, in order.

    Nothing here touches an entity row; dropping the triggers takes the same brief lock
    creating them did.
    """
    side, source = table.name, table.source
    events = ("inserted", "updated", "deleted", "truncated", *(f"{column}_updated" for column, _carried in table.partial))
    return (
        *(f"DROP TRIGGER IF EXISTS {side}_capture_{operation} ON public.{source}" for operation in table.triggers),
        *(f"DROP FUNCTION IF EXISTS public.{side}_capture_{event}()" for event in events),
        f"DROP FUNCTION IF EXISTS public.{side}_drift()",
        f"DROP PROCEDURE IF EXISTS public.{side}_backfill(integer, bigint)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_pages(bigint, integer)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_find_missing()",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_add_missing(integer)",
        f"DROP FUNCTION IF EXISTS public.{side}_backfill_lock()",
        f"DROP TABLE IF EXISTS public.{side}",
    )


# ── Release title search vector (gm-database-schema-fi4a) ──
# The vector is `RELEASE_TITLE_TSVECTOR` of the release's `data`, always: the expression
# `idx_releases_fts` indexes, so ranks and their order are unchanged.
RELEASE_SEARCH_TABLE = "public.release_search"
RELEASE_SEARCH_INDEX = "idx_release_search_title_tsv"
RELEASE_TITLE_TSVECTOR = "to_tsvector('english', COALESCE(data->>'title', ''))"
_RELEASE_SEARCH_TRIGGERS = _SEARCH_TRIGGERS
RELEASE_SEARCH_BACKFILL_LOCK_TIMEOUT = SEARCH_BACKFILL_LOCK_TIMEOUT
_release_title_tsvector = _title_tsvector


# ── Release search facet and filter attributes (gm-database-schema-1sle) ──
# catalog-api's genre, decade and media facets, and every filtered release branch (year, genre,
# media, country), read these from `releases` for every title match, detoasting `data` each
# time. release_search carries each one as exactly the expression catalog-api evaluates, not a
# typed or cleaned version of it: so a filter or facet moved onto release_search returns what it
# returns today for every row, odd values included, and no value can make a capture trigger, and
# with it a loader write, fail. catalog-api's clauses map one to one:
#
# | today, over releases                                   | over release_search          |
# | ------------------------------------------------------ | ---------------------------- |
# | data->'genres'  (?|, jsonb_array_elements_text)        | genres                       |
# | data->>'year'   (::int, ~ '^[0-9]{4}$')                | year                         |
# | data->>'country' (= ANY)                               | country                      |
# | media->'families' (?|, jsonb_array_elements_text)      | media_families               |
# | media IS NULL                                          | media_mediums IS NULL        |
# | jsonb_path_exists(media, '$.items[*] ? (@.medium == $m)') | media_mediums ? m         |
#
# `media_mediums` lists every value an item's `medium` is compared as, in the same lax jsonpath
# (one level of array unwrapped), so `?` on it matches exactly the releases the path filter
# matches; it is NULL exactly when `media` is, and `[]` for a block with no items.
RELEASE_SEARCH_ATTRIBUTES: tuple[tuple[str, str, Callable[[str], str]], ...] = (
    ("genres", "JSONB", lambda row: f"{row}.data->'genres'"),
    ("year", "TEXT", lambda row: f"{row}.data->>'year'"),
    ("country", "TEXT", lambda row: f"{row}.data->>'country'"),
    ("media_families", "JSONB", lambda row: f"{row}.media->'families'"),
    ("media_mediums", "JSONB", lambda row: f"jsonb_path_query_array({row}.media, '$.items[*].medium[*]')"),
)
_RELEASE_MEDIA_ATTRIBUTES = ("media_families", "media_mediums")

_RELEASE_SEARCH = _SearchSideTable(
    source="releases",
    name="release_search",
    key="release_id",
    index=RELEASE_SEARCH_INDEX,
    columns=(("title_tsv", "TSVECTOR NOT NULL", _title_tsvector), *RELEASE_SEARCH_ATTRIBUTES),
    reads=("media",),
    # v0.11.0 created release_search with title_tsv alone.
    added=tuple(column for column, _declaration, _expression in RELEASE_SEARCH_ATTRIBUTES),
    # discogs-sql-loader backfills `media` on unchanged rows with an UPDATE that sets nothing else.
    partial=(("media", _RELEASE_MEDIA_ATTRIBUTES),),
)
_RELEASE_SEARCH_STATEMENTS: list[tuple[str, str]] = _search_statements(_RELEASE_SEARCH)

# Removes everything above, for the rollback in `docs/architecture.md`.
RELEASE_SEARCH_ROLLBACK_STATEMENTS: tuple[str, ...] = _search_rollback_statements(_RELEASE_SEARCH)


# ── Master title search vector (gm-database-schema-nu0c) ──
# catalog-api's master search branch and the masters half of its decade facet match with
# `MASTER_TITLE_TSVECTOR` over `masters.data` (2.6M rows on lux, 2.4 GB of heap at about nine
# documents a page), so each match reads a heap page of whole documents. `public.master_search`
# stores the vector and the master's year, so a ranking or a facet reads one narrow row per
# match and `masters` only for the rows that survive its LIMIT. `year` is `MASTER_YEAR`
# verbatim, text as catalog-api reads it today: its `year::int` filter and `~ '^[0-9]{4}$'`
# decade test apply to the stored value unchanged, and no document value can make a trigger
# fail. See docs/architecture.md, "Master title search vector".
MASTER_SEARCH_TABLE = "public.master_search"
MASTER_SEARCH_INDEX = "idx_master_search_title_tsv"
MASTER_TITLE_TSVECTOR = "to_tsvector('english', COALESCE(data->>'title', ''))"
MASTER_YEAR = "data->>'year'"


def _master_year(row: str) -> str:
    """Return `MASTER_YEAR` over the `data` of the row or alias ROW."""
    return f"{row}.data->>'year'"


_MASTER_SEARCH = _SearchSideTable(
    source="masters",
    name="master_search",
    key="master_id",
    index=MASTER_SEARCH_INDEX,
    columns=(("title_tsv", "TSVECTOR NOT NULL", _title_tsvector), ("year", "TEXT", _master_year)),
)
_MASTER_SEARCH_STATEMENTS: list[tuple[str, str]] = _search_statements(_MASTER_SEARCH)

# Removes everything above, for the rollback in `docs/architecture.md`.
MASTER_SEARCH_ROLLBACK_STATEMENTS: tuple[str, ...] = _search_rollback_statements(_MASTER_SEARCH)


# ── Reload seen lists (gm-database-schema-uw6d) ──
# A reload used to prove a row was still upstream by rewriting it: discogs-sql-loader's hash gate
# found the row unchanged and still ran `UPDATE ... SET updated_at = NOW()`, and
# musicbrainz-sql-loader's upserts rewrite every conflict, because the stale-row purge deletes
# what `updated_at` says the extraction did not reach. A seen list records the same fact without
# the rewrite: the loader appends the row's key to a narrow, unlogged, index-free table in the
# transaction that would have touched the row, and the purge deletes a row only when it is older
# than the extraction AND absent from the list. One list per reconciled table and loader, so a
# purge and the TRUNCATE that restarts its list reach that table alone.
#
# An unlogged table is emptied by crash recovery, and an emptied list would read as "nothing was
# seen". `loader_seen.lists` is the guard: it is unlogged too, so the same recovery empties it,
# and a list is intact for an extraction only while its row there says the list was started
# before the extraction (less `SEEN_LIST_CLOCK_MARGIN`). `loader_seen.start` is the one way to
# empty a list, and it stamps the row in the same transaction. See docs/architecture.md, "Reload
# seen lists".
SEEN_LIST_SCHEMA = "loader_seen"
SEEN_LIST_REGISTRY = "loader_seen.lists"

# How far before an extraction's `started_at` a list must have been started to count as intact.
# `started_at` is the extractor's clock and `opened_at` the database's; a list started just after
# an extraction began, by a clock that runs behind the extractor's, would otherwise pass while
# missing that extraction's first batches. Lists restart when the previous extraction settles,
# weeks before the next, so the margin costs nothing.
SEEN_LIST_CLOCK_MARGIN = "15 minutes"

# The sqlstate `loader_seen.*_stale` raises for a list that is not intact: object not in
# prerequisite state. A loader that reaches it has skipped its own guard; the purge must not run.
SEEN_LIST_NOT_INTACT_SQLSTATE = "55000"


@dataclass(frozen=True)
class _SeenList:
    """One seen list: the reconciled table, its key, and what the purge returns."""

    loader: str
    data_type: str
    entity: str
    key_type: str
    # The key of entity row `e`, exactly as the loader computes it for the list.
    key: str
    # The column of `e` the stale set returns, so the purge can delete by it.
    row_id: str
    row_id_type: str

    @property
    def name(self) -> str:
        return f"{self.loader}_{self.data_type}"

    @property
    def relation(self) -> str:
        return f"{SEEN_LIST_SCHEMA}.{self.name}"


# A MusicBrainz list keeps 8 bytes of the row's 32-byte key: the purge's anti-join over 30M
# relationships then hashes and spills a quarter of the bytes. Two keys can share 8 bytes (about
# 2.4e-5 per 30M-row extraction), and that only ever makes an unseen row look seen: it survives
# one more month, and no live row can be deleted by it.
SEEN_LIST_HASH_KEY = f"{SEEN_LIST_SCHEMA}.hash_key"
_MB_RELATIONSHIP_KEY = (
    f"{SEEN_LIST_HASH_KEY}(musicbrainz.relationship_key(e.source_mbid, e.target_mbid, e.source_entity_type, e.target_entity_type, "
    "e.relationship_type, e.begin_date, e.end_date, e.attributes))"
)
_MB_EXTERNAL_LINK_KEY = f"{SEEN_LIST_HASH_KEY}(musicbrainz.external_link_key(e.mbid, e.entity_type, e.service_name, e.url))"

SEEN_LISTS: tuple[_SeenList, ...] = (
    *(_SeenList("discogs", table, f"public.{table}", "TEXT", "e.data_id", "data_id", "text") for table in _ENTITY_TABLES),
    _SeenList("musicbrainz", "relationships", "musicbrainz.relationships", "BIGINT", _MB_RELATIONSHIP_KEY, "id", "bigint"),
    _SeenList("musicbrainz", "external_links", "musicbrainz.external_links", "BIGINT", _MB_EXTERNAL_LINK_KEY, "id", "bigint"),
)


def _external_link_key_function() -> str:
    """Return the IMMUTABLE function keying one MusicBrainz external link on a single hash.

    The relationship key's encoding, over the link's unique key: each part length-prefixed, so
    no two different links can concatenate to the same text.
    """
    parts = ["mbid::text", "entity_type", "service_name", "url"]
    prefixed = " ||\n            ".join(f"COALESCE(pg_catalog.length({part})::text || ':' || {part}, '-')" for part in parts)
    return f"""
        CREATE OR REPLACE FUNCTION musicbrainz.external_link_key(mbid uuid, entity_type text, service_name text, url text)
        RETURNS bytea
        LANGUAGE sql
        IMMUTABLE
        PARALLEL SAFE
        AS $external_link_key$
        SELECT pg_catalog.sha256(pg_catalog.convert_to(
            {prefixed}, 'UTF8'))
        $external_link_key$
        """


_SEEN_LIST_HASH_KEY_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_HASH_KEY}(key bytea)
RETURNS bigint
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
STRICT
AS $hash_key$
SELECT ('x' || pg_catalog.encode(pg_catalog.substr(key, 1, 8), 'hex'))::bit(64)::bigint
$hash_key$"""


def _seen_list_table(seen: _SeenList) -> tuple[str, str]:
    """Return the statement creating one list, started, if it does not exist.

    Created and registered together, and only when missing: a reapply must neither empty a list
    a load is filling nor restamp one a crash has emptied. Insert-triggered autovacuum is off,
    because the list is append-only and emptied by TRUNCATE; it would only reread it. Analyze
    stays on, for the purge's plan.
    """
    return (
        f"{seen.relation} table",
        f"""DO $seen_list$
BEGIN
    IF pg_catalog.to_regclass('{seen.relation}') IS NULL THEN
        CREATE UNLOGGED TABLE {seen.relation} (
            seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            seen_key {seen.key_type} NOT NULL
        ) WITH (autovacuum_vacuum_insert_threshold = -1);
        INSERT INTO {SEEN_LIST_REGISTRY} (loader, data_type) VALUES ('{seen.loader}', '{seen.data_type}')
        ON CONFLICT (loader, data_type) DO UPDATE SET opened_at = EXCLUDED.opened_at;
    END IF;
END
$seen_list$""",  # noqa: S608 -- composed of module constants only
    )


def _seen_list_branches(statement: Callable[[_SeenList], str], indent: str = "        ") -> str:
    """Return one CASE branch per list, keyed 'loader.data_type', running STATEMENT for it."""
    return "\n".join(f"{indent}WHEN '{seen.loader}.{seen.data_type}' THEN\n{indent}    {statement(seen)}" for seen in SEEN_LISTS)


_UNKNOWN_SEEN_LIST = (
    "ELSE RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = pg_catalog.format('no seen list for loader %L, data type %L', p_loader, p_data_type);"
)


def _seen_list_start_function() -> str:
    """Return `loader_seen.start`, which empties one list and stamps when it started."""
    branches = _seen_list_branches(lambda seen: f"TRUNCATE {seen.relation};")
    return f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.start(p_loader text, p_data_type text)
RETURNS timestamptz
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $start$
BEGIN
    CASE p_loader || '.' || p_data_type
{branches}
        {_UNKNOWN_SEEN_LIST}
    END CASE;
    INSERT INTO {SEEN_LIST_REGISTRY} (loader, data_type, opened_at) VALUES (p_loader, p_data_type, now())
    ON CONFLICT (loader, data_type) DO UPDATE SET opened_at = EXCLUDED.opened_at;
    RETURN now();
END
$start$"""  # noqa: S608 -- composed of module constants only


def _seen_list_intact_function() -> str:
    """Return `loader_seen.intact`: whether a list holds every key appended since STARTED_AT.

    One primary-key read: no scan of the list.
    """
    return f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.intact(p_loader text, p_data_type text, p_started_at timestamptz)
RETURNS boolean
LANGUAGE sql
STABLE
SET search_path = pg_catalog, pg_temp
AS $intact$
SELECT COALESCE(
    (SELECT l.opened_at <= p_started_at - interval '{SEEN_LIST_CLOCK_MARGIN}'
     FROM {SEEN_LIST_REGISTRY} AS l WHERE l.loader = p_loader AND l.data_type = p_data_type),
    false)
$intact$"""  # noqa: S608 -- composed of module constants only


def _seen_keys_count(seen: _SeenList) -> str:
    """Return the statement counting SEEN's distinct keys since `p_started_at` into `seen_keys`."""
    since = f"SELECT DISTINCT s.seen_key FROM {seen.relation} AS s WHERE s.seen_at >= p_started_at"  # noqa: S608 -- module constants only
    return f"SELECT count(*) INTO seen_keys FROM ({since}) AS d;"  # noqa: S608 -- module constants only


def _seen_list_status_function() -> str:
    """Return `loader_seen.status`: when a list started, whether it is intact, and its distinct keys.

    The count is of distinct keys appended at or after STARTED_AT, so a redelivered batch, or a
    relationship seen from both of its endpoints, counts once.
    """
    branches = _seen_list_branches(_seen_keys_count)
    return f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.status(p_loader text, p_data_type text, p_started_at timestamptz)
RETURNS TABLE (opened_at timestamptz, intact boolean, seen_keys bigint)
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS $status$
BEGIN
    CASE p_loader || '.' || p_data_type
{branches}
        {_UNKNOWN_SEEN_LIST}
    END CASE;
    opened_at := (SELECT l.opened_at FROM {SEEN_LIST_REGISTRY} AS l WHERE l.loader = p_loader AND l.data_type = p_data_type);
    intact := {SEEN_LIST_SCHEMA}.intact(p_loader, p_data_type, p_started_at);
    RETURN NEXT;
END
$status$"""  # noqa: S608 -- composed of module constants only


def _seen(seen: _SeenList) -> str:
    """Return the predicate: entity row `e` has a key in SEEN's list since `p_started_at`."""
    return f"EXISTS (SELECT 1 FROM {seen.relation} AS s WHERE s.seen_key = {seen.key} AND s.seen_at >= p_started_at)"  # noqa: S608 -- module constants only


def _seen_list_stale_function(seen: _SeenList) -> tuple[str, str]:
    """Return `loader_seen.<list>_stale`: the rows the purge deletes once the touch is gone.

    Older than the extraction AND not seen by it. The age test keeps the old purge's meaning for
    rows the extraction wrote (inserted or changed, so `updated_at` moved): they survive even if
    a path forgot to append them. Refuses a list that is not intact, so a loader that skipped
    `loader_seen.intact` still cannot purge from an emptied list.

    The anti-join reads only the row id, so for Discogs it can run as an index-only scan of the
    primary key (864 MB for lux's releases, not its 16 GB heap: a reload that no longer touches
    unchanged rows leaves their pages all-visible). Only the few candidates it leaves are read
    from the heap for the age test.
    """
    name = f"{seen.name}_stale"
    unseen = f"SELECT e.{seen.row_id} FROM {seen.entity} AS e WHERE NOT {_seen(seen)}"  # noqa: S608 -- module constants only
    return (
        f"{SEEN_LIST_SCHEMA}.{name} function",
        f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.{name}(p_started_at timestamptz)
RETURNS TABLE ({seen.row_id} {seen.row_id_type})
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS ${name}$
BEGIN
    IF NOT {SEEN_LIST_SCHEMA}.intact('{seen.loader}', '{seen.data_type}', p_started_at) THEN
        RAISE EXCEPTION USING ERRCODE = '{SEEN_LIST_NOT_INTACT_SQLSTATE}',
            MESSAGE = pg_catalog.format('{seen.relation} is not intact for an extraction started at %s: purge nothing', p_started_at);
    END IF;
    RETURN QUERY
    SELECT stale.{seen.row_id}::{seen.row_id_type} FROM {seen.entity} AS stale
    WHERE stale.{seen.row_id} IN ({unseen}) AND stale.updated_at < p_started_at;
END
${name}$""",  # noqa: S608 -- composed of module constants only
    )


def _seen_list_shadow_function(seen: _SeenList) -> tuple[str, str]:
    """Return `loader_seen.<list>_shadow`: the two purge sets of a shadow reload, compared.

    During shadow mode the loader still touches every unchanged row, so `updated_at` says what the
    old purge deletes. What the seen purge would delete once the touch is gone is every row not in
    the list: an unchanged row's `updated_at` then predates the extraction. The two must be equal.
    `refreshed_not_seen` counts rows the extraction refreshed that the list lacks: after the
    switch they would be deleted while live, so any one of them blocks the switch.
    `seen_not_refreshed` counts rows in the list that were not refreshed, which the old purge
    deletes and the new one keeps. Samples are of at most P_SAMPLE ids each.
    """
    name = f"{seen.name}_shadow"
    seen_since = f"SELECT DISTINCT s.seen_key FROM {seen.relation} AS s WHERE s.seen_at >= p_started_at"  # noqa: S608
    return (
        f"{SEEN_LIST_SCHEMA}.{name} function",
        f"""
CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.{name}(p_started_at timestamptz, p_sample integer DEFAULT 20)
RETURNS TABLE (
    intact boolean, total_rows bigint, touch_purge bigint, seen_purge bigint,
    refreshed_not_seen bigint, seen_not_refreshed bigint,
    refreshed_not_seen_sample {seen.row_id_type}[], seen_not_refreshed_sample {seen.row_id_type}[]
)
LANGUAGE plpgsql
STABLE
SET search_path = pg_catalog, pg_temp
AS ${name}$
BEGIN
    intact := {SEEN_LIST_SCHEMA}.intact('{seen.loader}', '{seen.data_type}', p_started_at);
    SELECT count(*),
           count(*) FILTER (WHERE e.updated_at < p_started_at),
           count(*) FILTER (WHERE d.seen_key IS NULL),
           count(*) FILTER (WHERE e.updated_at >= p_started_at AND d.seen_key IS NULL),
           count(*) FILTER (WHERE e.updated_at < p_started_at AND d.seen_key IS NOT NULL)
    INTO total_rows, touch_purge, seen_purge, refreshed_not_seen, seen_not_refreshed
    FROM {seen.entity} AS e LEFT JOIN ({seen_since}) AS d ON d.seen_key = {seen.key};
    refreshed_not_seen_sample := ARRAY(
        SELECT e.{seen.row_id}::{seen.row_id_type} FROM {seen.entity} AS e
        WHERE refreshed_not_seen > 0 AND e.updated_at >= p_started_at AND NOT {_seen(seen)}
        ORDER BY e.{seen.row_id} LIMIT p_sample);
    seen_not_refreshed_sample := ARRAY(
        SELECT e.{seen.row_id}::{seen.row_id_type} FROM {seen.entity} AS e
        WHERE seen_not_refreshed > 0 AND e.updated_at < p_started_at AND {_seen(seen)}
        ORDER BY e.{seen.row_id} LIMIT p_sample);
    RETURN NEXT;
END
${name}$""",  # noqa: S608 -- composed of module constants only
    )


_SEEN_LIST_STATEMENTS: list[tuple[str, str]] = [
    (f"{SEEN_LIST_SCHEMA} schema", f"CREATE SCHEMA IF NOT EXISTS {SEEN_LIST_SCHEMA}"),
    # Unlogged, so crash recovery empties it with the lists it vouches for. A row per list.
    (
        f"{SEEN_LIST_REGISTRY} table",
        f"""CREATE UNLOGGED TABLE IF NOT EXISTS {SEEN_LIST_REGISTRY} (
            loader    TEXT NOT NULL,
            data_type TEXT NOT NULL,
            opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT lists_pkey PRIMARY KEY (loader, data_type)
        )""",
    ),
    ("musicbrainz.external_link_key function", _external_link_key_function()),
    (f"{SEEN_LIST_HASH_KEY} function", _SEEN_LIST_HASH_KEY_FUNCTION),
    *(_seen_list_table(seen) for seen in SEEN_LISTS),
    (f"{SEEN_LIST_SCHEMA}.start function", _seen_list_start_function()),
    (f"{SEEN_LIST_SCHEMA}.intact function", _seen_list_intact_function()),
    (f"{SEEN_LIST_SCHEMA}.status function", _seen_list_status_function()),
    *(_seen_list_stale_function(seen) for seen in SEEN_LISTS),
    *(_seen_list_shadow_function(seen) for seen in SEEN_LISTS),
]

# Removes everything above. Nothing else reads the lists, so dropping them loses only the current
# reload's evidence: the loaders' next purge is then skipped, as after a crash.
SEEN_LIST_ROLLBACK_STATEMENTS: tuple[str, ...] = (
    f"DROP SCHEMA IF EXISTS {SEEN_LIST_SCHEMA} CASCADE",
    "DROP FUNCTION IF EXISTS musicbrainz.external_link_key(uuid, text, text, text)",
)


# A SECURITY DEFINER routine runs with its owner's rights, and PostgreSQL's default
# grants EXECUTE on every new function to PUBLIC. Once `public` is usable by a role
# (see `_PIPELINE_ROLE_STATEMENTS`), that default would let it call the ledger and
# capture functions as the owner. The owner keeps EXECUTE without a grant, and
# trigger functions are not EXECUTE-checked when a trigger fires, so revoking
# PUBLIC's EXECUTE leaves the owner's callers and the triggers working.
#
# This is a catalog sweep, not a list of names, so a SECURITY DEFINER routine added
# later is covered without this module changing. It is limited to routines the
# connecting role owns (the ones this initializer created), so it never tries to
# alter another owner's objects, and it is idempotent: REVOKE of a privilege that is
# already gone is a no-op. It runs on every init, which closes existing databases too.
_REVOKE_DEFINER_EXECUTE_STATEMENT = (
    "SECURITY DEFINER routines: revoke EXECUTE from PUBLIC",
    """
DO $revoke_definer_execute$
DECLARE
    routine record;
BEGIN
    FOR routine IN
        SELECT p.oid::regprocedure AS signature, p.proacl
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.prosecdef
          AND pg_get_userbyid(p.proowner) = current_user
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
    LOOP
        -- A NULL ACL is the default, which grants EXECUTE to PUBLIC. Act only while
        -- PUBLIC still holds it, so a rerun finds nothing to change.
        IF routine.proacl IS NULL OR EXISTS (
            SELECT 1 FROM aclexplode(routine.proacl) a WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'
        ) THEN
            EXECUTE format('REVOKE EXECUTE ON ROUTINE %s FROM PUBLIC', routine.signature);
        END IF;
    END LOOP;
END
$revoke_definer_execute$
""",
)


# ── Which package version applied this schema (gm-database-schema-b7rw) ──
# One row, written after an apply that succeeded and matched the declared columns. A database
# carried no record of the package that last applied it, so drift could not be dated and an
# operator could not tell a database from an older release from one this release had finished.
# `package_version` is the last package to complete an apply; `newest_package_version` is the
# newest one ever to have, which is how an older initializer recognises a rollback (see
# `_apply_schema_under_lock`). A deliberate schema rollback that undoes a newer version's changes
# also deletes this row, or sets `newest_package_version` back to the version it restored.
SCHEMA_VERSION_TABLE = "public.database_schema_version"
_SCHEMA_VERSION_STATEMENT = (
    "public.database_schema_version table",
    """
    CREATE TABLE IF NOT EXISTS public.database_schema_version (
        singleton              BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
        package_version        TEXT NOT NULL,
        newest_package_version TEXT NOT NULL,
        applied_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
)
_SCHEMA_VERSION_QUERY = "SELECT newest_package_version FROM public.database_schema_version WHERE singleton"
_RECORD_SCHEMA_VERSION_SQL = """
    INSERT INTO public.database_schema_version (singleton, package_version, newest_package_version, applied_at)
    VALUES (TRUE, %s, %s, pg_catalog.now())
    ON CONFLICT (singleton) DO UPDATE SET
        package_version = EXCLUDED.package_version,
        newest_package_version = EXCLUDED.newest_package_version,
        applied_at = EXCLUDED.applied_at
"""


def _package_version() -> str:
    """This package's version; imported late because the package imports this module first."""
    from groovemap_schema import __version__  # noqa: PLC0415

    return __version__


async def _read_newest_applied_version(cursor: Any) -> str | None:
    """The newest package version recorded as having applied this database, or None."""
    try:
        await cursor.execute(_SCHEMA_VERSION_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.warning("Schema: could not read %s (%s); treating the database as never versioned", SCHEMA_VERSION_TABLE, error)
        return None
    return str(row[0]) if row and row[0] is not None else None


async def _record_applied_version(cursor: Any, version: str, newest: str) -> int:
    """Record `version` as the last package to apply this database; return 1 if that failed."""
    try:
        await cursor.execute(_RECORD_SCHEMA_VERSION_SQL, (version, newest))
    except Exception as error:
        logger.error("❌ Schema: could not record the applied package version in %s: %s", SCHEMA_VERSION_TABLE, error)
        return 1
    logger.info("✅ Schema: recorded package version %s in %s", version, SCHEMA_VERSION_TABLE)
    return 0


async def _verify_and_record(cursor: Any, failure_count: int, counts: SchemaRunCounts | None = None) -> int:
    """After the statements: compare the declared columns with the catalog, then record the version.

    Returns the failures this step adds. The version is recorded only when nothing failed, so the
    row always names a package whose schema the database fully carries. When a newer package has
    already applied this database (a rollback to an older image), drift is reported as warnings and
    the newer version stays recorded as the newest.
    """
    version = _package_version()
    newest = await _read_newest_applied_version(cursor)
    rolled_back_from = newest if newest is not None and is_newer(newest, version) else None
    if rolled_back_from is not None:
        logger.warning(
            "⚠️ Schema: this database was applied by newer package version %s; this is %s, so column drift is reported, not failed",
            rolled_back_from,
            version,
        )
    added = await verify_declared_columns(cursor, rolled_back_from=rolled_back_from)
    if counts is not None:
        # The drift check is one step: it either matches (a ✅ line) or fails once per difference.
        if added:
            counts.failed += added
        else:
            counts.succeeded += 1
    if failure_count + added == 0:
        recorded_failed = await _record_applied_version(cursor, version, rolled_back_from or version)
        added += recorded_failed
        if counts is not None:
            counts.failed += recorded_failed
            counts.succeeded += 1 - recorded_failed
    return added


def _schema_statements() -> Iterator[tuple[str, str]]:
    """Yield the complete PostgreSQL schema in compatibility-sensitive order."""
    yield from _entity_schema_statements()
    yield from _retired_btree_index_statements()
    yield from _SPECIFIC_INDEXES
    yield from _RELEASE_SEARCH_STATEMENTS
    yield from _MASTER_SEARCH_STATEMENTS
    yield from _USER_TABLES
    yield from _INSIGHTS_TABLES
    yield from _ACTIVITY_STATEMENTS
    yield from _MUSICBRAINZ_TABLES
    yield from _MUSICBRAINZ_INDEXES
    yield from _MUSICBRAINZ_RETIRED_INDEXES
    yield from _SEEN_LIST_STATEMENTS
    yield from _ARTIST_SIMILARITY_STATEMENTS
    yield from _GRAPH_STATEMENTS
    yield from _IDENTITY_LEDGER_STATEMENTS
    yield _SCHEMA_VERSION_STATEMENT
    # Last, so every function and trigger above exists before the sweep runs.
    yield _REVOKE_DEFINER_EXECUTE_STATEMENT


@dataclass
class SchemaRunCounts:
    """The one tally of a schema run: every step it reports lands in exactly one of three buckets.

    `succeeded` steps logged a `✅ Schema:` line, `failed` steps were attempted and did not work
    (or were refused), and `not_attempted` steps were never sent because the run stopped first (the
    schema-init lock could not be taken, or a statement could not get its lock). `total` is the sum,
    so `succeeded + failed + not_attempted == total` always holds. The vector, role, grant and
    extension steps are counted here too, because they log the same lines as the main statements.
    """

    succeeded: int = 0
    failed: int = 0
    not_attempted: int = 0

    @property
    def total(self) -> int:
        """Every step the run reports."""
        return self.succeeded + self.failed + self.not_attempted

    @property
    def unfinished(self) -> int:
        """Steps that did not complete (failed or never attempted); nonzero means the run exits nonzero."""
        return self.failed + self.not_attempted

    def summary(self) -> str:
        """The one summary line's counts."""
        return f"{self.succeeded} succeeded, {self.failed} failed, {self.not_attempted} not attempted (total: {self.total})"


async def _execute_schema_statements(cursor: Any, statements: Iterable[tuple[str, Any]], counts: SchemaRunCounts | None = None) -> tuple[int, int]:
    """Execute every statement, returning success and failure counts (also added to `counts` when given)."""
    success_count = 0
    failure_count = 0
    for name, statement in statements:
        try:
            await cursor.execute(statement)
            logger.info("✅ Schema: %s", name)
            success_count += 1
        except Exception as error:
            logger.error("❌ Failed to create schema object '%s': %s", name, error)
            failure_count += 1
    if counts is not None:
        counts.succeeded += success_count
        counts.failed += failure_count
    return success_count, failure_count


# ── Schema init under a long transaction (gm-database-schema-anui) ──
# `CREATE INDEX IF NOT EXISTS` takes SHARE on the table before it finds the index exists, and
# `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes ACCESS EXCLUSIVE before it finds the column, so
# a no-op init waited behind the rarity writer's one transaction (1.4-1.8 h on lux), and the queued
# ALTER stalled every later reader of the table for the whole wait (measured 2.96 / 9.96 / 30.02 s
# for 3 / 10 / 30 s waits). Two controls, neither of which changes what the schema is:
#
# 1. A statement whose object already exists is not sent. One catalog read of the existing
#    indexes and columns (no relation lock) lets the init skip the two statement shapes above when
#    they would be no-ops, so a re-run against a finished schema takes no lock on any table.
# 2. The statements that remain run under a session `lock_timeout`. A statement that cannot get its
#    lock in that time is retried after a pause, a bounded number of times, and then the init stops
#    and reports it. A queued lock request blocks later readers only until it times out, so a
#    reader stalls at most `lock_timeout` per attempt rather than for the other transaction's life.
SCHEMA_INIT_LOCK_TIMEOUT_MS = 2000
SCHEMA_INIT_LOCK_ATTEMPTS = 3
SCHEMA_INIT_LOCK_RETRY_PAUSE_S = 1.0
_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

_NOOP_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(?P<index>\w+)\s+ON\s+(?:ONLY\s+)?(?P<table>[\w.]+)",
    re.IGNORECASE,
)
_NOOP_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>[\w.]+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(?P<column>\w+)\b",
    re.IGNORECASE,
)
# Anything after the column name that is not a plain column definition: a second clause, or any
# other ALTER TABLE action. Such a statement is always sent, never skipped.
_OTHER_ALTER_ACTION_RE = re.compile(
    r"\b(?:ADD|DROP|ALTER|RENAME|SET|ENABLE|DISABLE|VALIDATE|OWNER|INHERIT|CLUSTER|ATTACH|DETACH|REPLICA)\b", re.IGNORECASE
)
_INDEX_EXISTS_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = pg_catalog.to_regclass(%s) AND relkind IN ('i', 'I'))"
_COLUMN_EXISTS_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = pg_catalog.to_regclass(%s) "
    "AND attname = %s AND attnum > 0 AND NOT attisdropped)"
)


def _qualified(table: str) -> tuple[str, str]:
    schema, _, name = table.rpartition(".")
    return (schema or "public").lower(), name.lower()


def _noop_probe(statement: Any) -> tuple[str, tuple[str, ...]] | None:
    """Return the catalog probe that says whether a statement would be a no-op, or None.

    Only a statement that does nothing but declare one index (CREATE INDEX IF NOT EXISTS) or add
    one column (ADD COLUMN IF NOT EXISTS) has a probe. Anything else, including an ALTER TABLE with
    a second clause, has none and is always sent.
    """
    if not isinstance(statement, str):
        return None
    if match := _NOOP_INDEX_RE.match(statement):
        schema, _ = _qualified(match["table"])
        return _INDEX_EXISTS_QUERY, (f"{schema}.{match['index'].lower()}",)
    if (match := _NOOP_COLUMN_RE.match(statement)) and not _OTHER_ALTER_ACTION_RE.search(statement[match.end() :]):
        schema, table = _qualified(match["table"])
        return _COLUMN_EXISTS_QUERY, (f"{schema}.{table}", match["column"].lower())
    return None


async def _is_noop_statement(cursor: Any, statement: Any) -> bool:
    """Return whether the statement would only re-declare an object that exists right now.

    The probe runs immediately before the statement it guards, so a DROP earlier in the same init
    (a hash-index or key migration that retires an index a later CREATE INDEX recreates) is seen.
    It reads the catalog and takes no lock on any table. A probe that fails means "send it".
    """
    probe = _noop_probe(statement)
    if probe is None:
        return False
    query, params = probe
    try:
        await cursor.execute(query, params)
        row = await cursor.fetchone()
    except Exception:
        return False
    return bool(row and row[0] is True)


async def _execute_schema_statements_bounded(
    cursor: Any,
    statements: Iterable[tuple[str, Any]],
    *,
    lock_timeout_ms: int,
    attempts: int,
    retry_pause_s: float,
    counts: SchemaRunCounts | None = None,
) -> tuple[int, int]:
    """Execute the statements under a lock timeout, skipping no-ops and stopping when blocked.

    Returns success and failure counts. A statement that times out waiting for a lock is retried up
    to `attempts` times; if it still cannot run, the init stops because the rest would wait on the
    same transaction. The returned failure count includes the statements never attempted (callers
    that only need "did it all apply" read it that way); `counts`, when given, records them apart as
    `not_attempted`, and the statement that hit the lock as failed. Any other error is logged and
    counted, and the init carries on, exactly as `_execute_schema_statements` does.
    """
    pending = list(statements)
    success_count = 0
    failure_count = 0
    if counts is None:
        counts = SchemaRunCounts()
    for position, (name, statement) in enumerate(pending):
        if await _is_noop_statement(cursor, statement):
            logger.info("✅ Schema: %s (already present, not re-sent)", name)
            success_count += 1
            counts.succeeded += 1
            continue
        for attempt in range(1, attempts + 1):
            try:
                await cursor.execute(statement)
            except Exception as error:
                if getattr(error, "sqlstate", None) != _LOCK_NOT_AVAILABLE_SQLSTATE:
                    logger.error("❌ Failed to create schema object '%s': %s", name, error)
                    failure_count += 1
                    counts.failed += 1
                    break
                if attempt < attempts:
                    logger.warning(
                        "⏳ Schema: %s could not get its lock within %d ms (attempt %d of %d); retrying",
                        name,
                        lock_timeout_ms,
                        attempt,
                        attempts,
                    )
                    await asyncio.sleep(retry_pause_s)
                    continue
                skipped = len(pending) - position - 1
                logger.error(
                    "❌ Schema init stopped at '%s': it waited %d x %d ms for a lock held by another transaction "
                    "(typically the rarity job); %d later statement(s) were not attempted. Re-run the init when "
                    "that transaction has ended; see docs/architecture.md, 'Schema init and a running rarity job'.",
                    name,
                    attempts,
                    lock_timeout_ms,
                    skipped,
                )
                counts.failed += 1
                counts.not_attempted += skipped
                return success_count, failure_count + 1 + skipped
            else:
                logger.info("✅ Schema: %s", name)
                success_count += 1
                counts.succeeded += 1
                break
    return success_count, failure_count


# ── Precomputed similar-artist lists and the embedding-release pointer (ADR 0013, D serving mode) ──
# gm-analytics-engine-8ts measured serving similar artists straight off the live HNSW index
# against the maintainer's three thresholds and it failed all three: ANN churn 0.7243 (needs
# >= 0.85), a 0.23 gap to exact churn (needs <= 0.05), and strict recall@10 0.8335 at
# ef_search=1000 -- pgvector's own maximum. Exact top-K lists, by contrast, are stable month to
# month (0.9519). The maintainer's 2026-09-29 decision ("D") is therefore to serve precomputed
# monthly exact top-K lists instead of live ANN search; these two tables are that storage.
#
# Both tables are declared here, in the unconditional schema, rather than beside
# `artist_embeddings` in `_VECTOR_SCHEMA_STATEMENTS` below: the batch job that fills them runs
# exact nearest-neighbor search once a month over `artist_embeddings` and writes the result, but
# neither table's own shape touches `vector`/`halfvec` at all, so neither one may require the
# extension -- a server without pgvector still gets a fully working similar-artists feature, it
# just never gets fresh rows without the extension the batch job itself needs to compute them.
#
# A surrogate release id avoids repeating the long model-version label in every artist row.
# These replace the unreleased rank-row contract; existing scratch databases must reset the
# two tables explicitly (see docs/architecture.md), never silently from the initializer.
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
#   privilege, the same as any other `IF NOT EXISTS` object in this module);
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
# in this module, so idempotence is a manual existence check inside a DO block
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
# (lux's shared server). USAGE is a schema-level gate, not a privilege on any
# relation, so it grants the role no object access by itself. The role gets
# nothing on `insights`, `musicbrainz`, or any other schema. Outside the
# pipeline's own tables (the embedding and similarity tables, granted separately
# below), `loader_extraction_latch` is the one read-only grant on `public`:
# analytics-engine's nightly similar-artists job reads it to skip while a
# Discogs or MusicBrainz load runs, and it fails outright without that read.
# docs/architecture.md records it as that exception to ADR 0013's "It holds no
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
# (see the "Precomputed similar-artist lists" section above) is the same pipeline this role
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

# ── The artist embeddings HNSW index, and its build procedure (ADR 0013) ──
# ADR 0013 selects HNSW over `halfvec_cosine_ops` with pgvector's own defaults
# (m = 16, ef_construction = 64). The index is guarded on the vector extension
# exactly like `_ARTIST_EMBEDDINGS_STATEMENT` above -- a server without
# pgvector still gets a working, index-less (exact-search) schema.
#
# Unlike every other statement this module declares, the index's DDL is *not*
# in `_VECTOR_SCHEMA_STATEMENTS` and `create_postgres_schema` never runs it.
# The footprint spike (docs/spikes/gm-design-chw.1-pgvector-shared-footprint.md)
# measured the production default `maintenance_work_mem` (512 MB) overflowing
# an HNSW build at 657,596 rows: past that point the build does not fail, it
# degrades to a disk-spilling crawl that can run for hours. An initializer
# that runs unattended on every deploy must never risk triggering that on an
# empty-to-full transition -- a table that was empty on the last deploy and is
# now fully populated by the embedding pipeline. ADR 0013's build-memory
# precondition is exactly the fix: "Initial builds and rebuilds raise
# [maintenance_work_mem] to about 2 GB for that session only and revert it. No
# standing memory setting changes." `build_artist_embeddings_index` below is
# that procedure -- an explicit, operator-invoked build/rebuild, never
# something the initializer decides to do on its own. See
# docs/architecture.md, "Building the artist HNSW index", for how an operator
# runs it.
ARTIST_EMBEDDINGS_HNSW_INDEX_NAME = "idx_artist_embeddings_embedding_hnsw"

_ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT = (
    ARTIST_EMBEDDINGS_HNSW_INDEX_NAME,
    f"""
    CREATE INDEX IF NOT EXISTS {ARTIST_EMBEDDINGS_HNSW_INDEX_NAME}
    ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64)
    """,
)

# `CREATE INDEX IF NOT EXISTS` above is a no-op once the index exists, so it
# can build but never rebuild. `build_artist_embeddings_index(..., rebuild=True)`
# uses this instead. Plain `REINDEX INDEX`, not `REINDEX INDEX CONCURRENTLY`,
# is the deliberate choice: it takes an ACCESS EXCLUSIVE lock on the table for
# its duration, blocking reads and writes through the index, but it is atomic
# -- a failed or cancelled REINDEX leaves the existing index exactly as it
# was, never a half-built or `INVALID` one. `CONCURRENTLY` avoids that lock,
# but cannot run inside a transaction block, needs two full table scans
# instead of one, and can abandon an `INVALID` index needing a manual `DROP
# INDEX` if it is interrupted -- fragility this operator-invoked,
# maintenance-window procedure (see the module comment above) does not need
# to accept. Calling with `rebuild=True` before the index exists is a caller
# error: PostgreSQL's own "does not exist" failure surfaces and is counted
# like any other failed statement, the same as every other guarded statement
# in this module.
_ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT = (
    f"{ARTIST_EMBEDDINGS_HNSW_INDEX_NAME} (reindex)",
    f"REINDEX INDEX public.{ARTIST_EMBEDDINGS_HNSW_INDEX_NAME}",
)

# The temporary, build-only memory bump ADR 0013's precondition requires,
# raised for the build and always reverted afterward. `CREATE INDEX` (unlike
# `CREATE INDEX CONCURRENTLY`) runs inside an ordinary transaction, but the
# bump is still set and reverted as two separate statements rather than `SET
# LOCAL`: this function's cursor comes from a pooled or otherwise reused
# connection, and an explicit `RESET` is what keeps a raised setting from ever
# being a standing one on a connection that outlives this call, whatever
# transaction boundary the caller draws around a single `execute`.
#
# `about 2 GB` (ADR 0013) is the default and the value every production and
# operator call uses; `maintenance_work_mem` below exists so a resource-bound
# test host can exercise this exact function -- the real `SET`/`CREATE
# INDEX`/`RESET` sequence, not a stand-in -- against a small synthetic fixture
# without actually requesting a 2 GB ceiling from a shared CI container.
_HNSW_BUILD_MAINTENANCE_WORK_MEM = "2GB"

_RESET_MAINTENANCE_WORK_MEM = "RESET maintenance_work_mem"

# `SET`'s value position does not accept a bind parameter the way an ordinary
# statement does (there is no `SET maintenance_work_mem = $1` in PostgreSQL's
# grammar), so this module builds the `SET` statement's text itself rather
# than parameterizing it -- which makes `maintenance_work_mem` the one piece
# of this function's own caller-supplied data that ends up interpolated into
# SQL text rather than bound. `_valid_maintenance_work_mem` is what keeps that
# safe: it is checked, and rejected on a mismatch, before this ever runs,
# so nothing but a bare positive integer and one of PostgreSQL's own memory
# unit suffixes can reach the interpolation.
_MAINTENANCE_WORK_MEM_PATTERN = re.compile(r"^[1-9][0-9]*(kB|MB|GB|TB)$")


def _valid_maintenance_work_mem(value: str) -> bool:
    """Return whether `value` is a safe, well-formed PostgreSQL memory quantity.

    Deliberately strict rather than merely functional: PostgreSQL itself
    accepts a bare integer (implicitly kB), decimal quantities, and a `B`
    suffix, but none of those are the shape ADR 0013's own documented value
    (`2GB`) or this module's test overrides (`64MB`) take, so this validator
    only has to admit that one shape -- a positive integer immediately
    followed by `kB`, `MB`, `GB`, or `TB` -- and can refuse everything else,
    including anything that could otherwise smuggle a second statement past
    the single-quoted string this value is interpolated into.
    """
    return bool(_MAINTENANCE_WORK_MEM_PATTERN.fullmatch(value))


def _set_maintenance_work_mem_statement(value: str) -> str:
    return f"SET maintenance_work_mem = '{value}'"


async def build_artist_embeddings_index(cursor: Any, *, maintenance_work_mem: str = _HNSW_BUILD_MAINTENANCE_WORK_MEM, rebuild: bool = False) -> int:
    """Build, or rebuild, the artist embeddings HNSW index -- the ADR 0013 way.

    This is the operator procedure ADR 0013's build-memory precondition
    requires, not a step `create_postgres_schema` ever takes on its own; see
    the module comment above `_ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT`. Guarded
    on the vector extension being installed, exactly like the table it
    indexes.

    `maintenance_work_mem` is raised to `maintenance_work_mem` (ADR 0013's
    documented ~2 GB by default) only for the statement this function runs,
    and is always reverted before returning, whether or not the build
    succeeded; no standing server setting changes. Rejected outright, before
    anything else runs, if it is not a bare PostgreSQL memory quantity like
    `2GB` -- see `_valid_maintenance_work_mem`.

    `rebuild=False` (the default) is `CREATE INDEX IF NOT EXISTS`: a no-op
    once the index exists, so it never rebuilds one that is already there.
    `rebuild=True` runs `REINDEX INDEX` instead, which does -- see the module
    comment above `_ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT` for why
    plain `REINDEX` and not `CONCURRENTLY`. Use `rebuild=True` after a bulk
    embedding recompute has changed the indexed rows; see docs/architecture.md,
    "The bulk-recompute load order", for when that index should exist at all
    during such a load.

    Returns the number of failed statements (0 means the index was built or
    rebuilt, was already present in the `rebuild=False` case, or was
    correctly skipped because the extension is not installed).
    """
    if not await _vector_extension_installed(cursor):
        logger.info(
            "⏭️  Skipped %s: %s extension is not installed",
            ARTIST_EMBEDDINGS_HNSW_INDEX_NAME,
            VECTOR_EXTENSION,
        )
        return 0

    if not _valid_maintenance_work_mem(maintenance_work_mem):
        logger.error(
            "❌ Refusing to build %s: %r is not a PostgreSQL memory quantity like '2GB'",
            ARTIST_EMBEDDINGS_HNSW_INDEX_NAME,
            maintenance_work_mem,
        )
        return 1

    try:
        await cursor.execute(_set_maintenance_work_mem_statement(maintenance_work_mem))
    except Exception as error:
        logger.error("❌ Could not raise maintenance_work_mem for %s: %s", ARTIST_EMBEDDINGS_HNSW_INDEX_NAME, error)
        return 1

    statement = _ARTIST_EMBEDDINGS_HNSW_INDEX_REINDEX_STATEMENT if rebuild else _ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT
    try:
        _success, failures = await _execute_schema_statements(cursor, [statement])
        return failures
    finally:
        try:
            await cursor.execute(_RESET_MAINTENANCE_WORK_MEM)
        except Exception as error:
            logger.error("❌ Could not reset maintenance_work_mem after building %s: %s", ARTIST_EMBEDDINGS_HNSW_INDEX_NAME, error)


# ── Per-model_version partial HNSW indexes (ADR 0013 follow-on, gm-database-schema-19g5) ──
# `build_artist_embeddings_index` above proves out one whole-table index and the
# "bulk-recompute load order" (docs/architecture.md) it is documented against: drop the
# index, bulk-load the new model_version, rebuild. That order works, but it leaves
# `catalog-api`'s kNN retrieval (gm-catalog-api-2zsq) without a usable index for the
# entire load -- a full sequential scan of 1M+ halfvec rows, or reads blocked behind
# whichever the operator chose not to do. The monthly refresh this repository actually
# has (`analytics-engine`'s FastRP pipeline, gm-analytics-engine-ieu) never overwrites a
# `model_version` in place -- see `stored_model_version` there -- so nothing requires the
# *old* version's index to ever go away before the *new* one exists: one partial HNSW
# index per `model_version` (`... WHERE model_version = '<v>'`) lets both live side by
# side, and `catalog-api` never sees a gap.
#
# The functions below are the maintainer's 2026-09-25 decision replacing the whole-table
# flow as the one the monthly refresh actually runs -- see docs/architecture.md, "Serving
# kNN through the monthly refresh: per-version partial indexes", for the full operator
# sequence. `build_artist_embeddings_index`/`ARTIST_EMBEDDINGS_HNSW_INDEX_NAME` are kept,
# unchanged, as a documented alternative for an operator who wants a single index over
# every `model_version` at once (for example, a full `REINDEX` after restoring from a
# backup) -- nothing here removes that path or requires a migration off it, since it was
# never itself created automatically and coexists with the partial indexes below without
# conflict (PostgreSQL allows any number of indexes, partial or not, over the same column).
#
# **Index naming is a parameter, not something this module derives.** `analytics-engine`'s
# `insights.embedding_pipeline._index_name(stored_version)` already computes the name this
# repository's `CREATE INDEX CONCURRENTLY` must reuse -- `idx_artist_embeddings_<dump-id
# slug>_<12-hex blake2b digest of the full stored model_version>_hnsw`, always <= 63 bytes
# -- and logs it as part of the exact operator statement to run
# (`_log_operator_step`). Reimplementing that slug-and-digest scheme a second time here
# would create two independently-maintained copies of the same algorithm that could silently
# drift apart (a changed digest length or slug budget on one side would produce a name the
# other side does not recognize, and `CREATE INDEX CONCURRENTLY IF NOT EXISTS` would then
# build a *second*, differently-named index for the same `model_version` instead of
# reusing the first). Taking `index_name` as an explicit argument instead makes agreement
# structural rather than parallel-implemented: whatever name the operator copies out of
# `analytics-engine`'s logged statement is the name used here, verbatim, with no
# independent derivation on this side to drift. `_valid_index_name` is the validator that
# stands between that caller-supplied name and the DDL it is interpolated into -- an index
# name has no bind-parameter spelling, unlike an ordinary value, so (like
# `_valid_maintenance_work_mem` above) this is the only thing protecting the statement text.

_ARTIST_EMBEDDINGS_INDEX_NAME_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _valid_index_name(value: str) -> bool:
    """Return whether `value` is safe to interpolate, unquoted, as an index identifier.

    Deliberately generous rather than hard-coded to `analytics-engine`'s own
    `idx_artist_embeddings_<slug>_<digest>_hnsw` shape: every name that scheme produces
    matches this pattern (lowercase ASCII letters, digits, and underscores, starting with
    a letter or underscore, at most 63 characters -- PostgreSQL's `NAMEDATALEN - 1` on
    every supported build), but so does any other identifier an operator might
    reasonably hand-write.
    """
    return bool(_ARTIST_EMBEDDINGS_INDEX_NAME_PATTERN.fullmatch(value))


def _valid_model_version(value: str) -> bool:
    """Return whether `value` is a usable `model_version` to filter or delete by.

    Unlike `index_name` and `maintenance_work_mem`, `model_version` is never interpolated
    bare -- it is always escaped as a quoted SQL string literal (`_sql_string_literal`) for
    the `WHERE` clause, or bound as an ordinary parameter for the retiring `DELETE` -- so
    this does not need a restrictive grammar. It only has to catch the caller mistake an
    empty or blank string would be: `model_version` is `NOT NULL` and never blank in
    practice (see `stored_model_version` in `analytics-engine`), so one reaching here is a
    sign of a wiring bug upstream, not a version this repository has ever written.
    """
    return value.strip() != ""


def _sql_string_literal(value: str) -> str:
    """A single-quoted SQL string literal, with embedded quotes escaped by doubling.

    Mirrors `analytics-engine`'s own `_sql_string_literal` (`insights/embedding_pipeline.py`)
    byte-for-byte, so the two repositories escape `model_version` into a `WHERE` clause the
    same way -- the same reason `_artist_embeddings_version_index_create_statement` below
    otherwise matches `_log_operator_step`'s logged statement verbatim.
    """
    return "'" + value.replace("'", "''") + "'"


def _artist_embeddings_version_index_create_statement(index_name: str, model_version: str) -> str:
    """The `CREATE INDEX CONCURRENTLY` statement for one stored `model_version`.

    Composed to match, statement-for-statement, what `analytics-engine`'s
    `insights.embedding_pipeline._log_operator_step` logs for the same `model_version` and
    `index_name` -- see the module comment above. `m = 16` and `ef_construction = 64` are
    ADR 0013's fixed HNSW parameters, stated explicitly here (as there) rather than left to
    pgvector's own defaults, so neither repository's statement silently changes if a pgvector
    upgrade ever changes what its defaults are.
    """
    return (
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} "
        f"ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops) "
        f"WITH (m = 16, ef_construction = 64) "
        f"WHERE model_version = {_sql_string_literal(model_version)}"
    )


def _artist_embeddings_version_index_drop_statement(index_name: str) -> str:
    """The `DROP INDEX CONCURRENTLY` statement retiring one `model_version`'s index.

    `CONCURRENTLY` here for the same reason as the create side: this runs against a live,
    already-serving table (the just-switched-away-from `model_version`, per
    `catalog-api`'s active-version switch -- see the module comment above), and an
    `ACCESS EXCLUSIVE` lock (plain `DROP INDEX`) is exactly the kind of read-blocking this
    whole per-version scheme exists to avoid. `IF EXISTS` makes a repeated retire (for
    example, after `build_artist_embeddings_version_index`'s own cleanup already dropped an
    `INVALID` index of this name) a safe no-op rather than a failure.
    """
    return f"DROP INDEX CONCURRENTLY IF EXISTS public.{index_name}"


_ARTIST_EMBEDDINGS_VERSION_DELETE_SQL = "DELETE FROM public.artist_embeddings WHERE model_version = %s"


def _connection_is_autocommit(cursor: Any) -> bool:
    """Return whether `cursor`'s connection is in autocommit mode.

    `CREATE INDEX CONCURRENTLY` and `DROP INDEX CONCURRENTLY` both refuse outright inside
    an explicit transaction block ("cannot run inside a transaction block") -- unlike plain
    `CREATE INDEX`/`REINDEX` above, which run inside an ordinary transaction just fine. This
    is checked, and refused with a clear log line, before either statement ever reaches the
    database, on the same "validate before touching the connection" footing as
    `_valid_maintenance_work_mem`, `_valid_index_name`, and `_valid_model_version` above --
    the alternative is PostgreSQL's own transaction-block error surfacing several statements
    into the procedure, after `maintenance_work_mem` has already been raised.
    """
    connection = getattr(cursor, "connection", None)
    return bool(connection is not None and getattr(connection, "autocommit", False))


async def build_artist_embeddings_version_index(
    cursor: Any,
    model_version: str,
    index_name: str,
    *,
    maintenance_work_mem: str = _HNSW_BUILD_MAINTENANCE_WORK_MEM,
) -> int:
    """Build one stored `model_version`'s partial HNSW index -- the per-version follow-on to
    `build_artist_embeddings_index` above (ADR 0013, gm-database-schema-19g5). See the
    module comment above for why this exists beside, not instead of, the whole-table build.

    An operator runs this explicitly, on a direct, `autocommit=True` admin connection --
    never the connection pool the initializer and application services share, and never a
    step `create_postgres_schema` takes on its own -- after `analytics-engine`'s monthly
    load has written the new `model_version`'s rows (docs/architecture.md, "Serving kNN
    through the monthly refresh: per-version partial indexes"):

    1. Re-checks the same `vector` extension guard as the table and the whole-table index.
    2. Refuses, logging why, unless `index_name` is a safe, unquoted SQL identifier
       (`_valid_index_name`) -- an index name has no bind-parameter spelling, so this is the
       only thing standing between a caller-supplied name and the DDL it is interpolated
       into. Pass the *exact* name `analytics-engine`'s `_log_operator_step` logged for this
       `model_version`; see the module comment above for why this module does not derive it.
    3. Refuses, logging why, unless `model_version` is non-blank (`_valid_model_version`).
    4. Refuses, logging why, unless `maintenance_work_mem` is a bare PostgreSQL memory
       quantity like `2GB` (`_valid_maintenance_work_mem`), exactly like
       `build_artist_embeddings_index`.
    5. Refuses, logging why, unless `cursor`'s connection is already in autocommit mode
       (`_connection_is_autocommit`) -- `CREATE INDEX CONCURRENTLY` cannot run inside a
       transaction block.
    6. `SET maintenance_work_mem = '2GB'` (or the override), for this session only.
    7. `CREATE INDEX CONCURRENTLY IF NOT EXISTS <index_name> ... WHERE model_version =
       '<model_version>'`. Unlike plain `CREATE INDEX`, a `CONCURRENTLY` build that fails or
       is interrupted can leave an `INVALID` index behind under the same name -- one that
       `IF NOT EXISTS` would then treat as "already there" on every future retry, silently
       skipping the rebuild forever. On any failure here, this immediately runs
       `DROP INDEX CONCURRENTLY IF EXISTS <index_name>` to remove that leftover before
       returning, so a retry starts clean.
    8. `RESET maintenance_work_mem`, in a `finally`, whether or not the build (or its
       cleanup) succeeded -- never a standing setting change, exactly like
       `build_artist_embeddings_index`.

    Returns the number of failed steps (0 means the index was built, or was already present
    and this call was a no-op; a skip because `vector` is not installed also counts as 0).
    """
    if not await _vector_extension_installed(cursor):
        logger.info(
            "⏭️  Skipped %s: %s extension is not installed",
            index_name,
            VECTOR_EXTENSION,
        )
        return 0

    if not _valid_index_name(index_name):
        logger.error(
            "❌ Refusing to build a partial artist_embeddings index: %r is not a safe index identifier",
            index_name,
        )
        return 1

    if not _valid_model_version(model_version):
        logger.error(
            "❌ Refusing to build %s: %r is not a usable model_version",
            index_name,
            model_version,
        )
        return 1

    if not _valid_maintenance_work_mem(maintenance_work_mem):
        logger.error(
            "❌ Refusing to build %s: %r is not a PostgreSQL memory quantity like '2GB'",
            index_name,
            maintenance_work_mem,
        )
        return 1

    if not _connection_is_autocommit(cursor):
        logger.error(
            "❌ Refusing to build %s: CREATE INDEX CONCURRENTLY cannot run inside a transaction "
            "block -- connect (or call set_autocommit) with autocommit=True first",
            index_name,
        )
        return 1

    try:
        await cursor.execute(_set_maintenance_work_mem_statement(maintenance_work_mem))
    except Exception as error:
        logger.error("❌ Could not raise maintenance_work_mem for %s: %s", index_name, error)
        return 1

    failures = 0
    try:
        try:
            await cursor.execute(_artist_embeddings_version_index_create_statement(index_name, model_version))
            logger.info("✅ Schema: %s", index_name)
        except Exception as error:
            logger.error(
                "❌ Failed to build %s: %s -- dropping any INVALID index left behind so a retry starts clean",
                index_name,
                error,
            )
            failures = 1
            try:
                await cursor.execute(_artist_embeddings_version_index_drop_statement(index_name))
            except Exception as cleanup_error:
                logger.error("❌ Could not clean up INVALID index %s after a failed build: %s", index_name, cleanup_error)
    finally:
        try:
            await cursor.execute(_RESET_MAINTENANCE_WORK_MEM)
        except Exception as error:
            logger.error("❌ Could not reset maintenance_work_mem after building %s: %s", index_name, error)

    return failures


async def retire_artist_embeddings_version(cursor: Any, model_version: str, index_name: str) -> int:
    """Retire one superseded `model_version`: drop its partial index, then delete its rows.

    An operator runs this on the same direct, `autocommit=True` admin connection as
    `build_artist_embeddings_version_index`, after `catalog-api` has switched its active
    `model_version` away from this one (the module comment above and
    docs/architecture.md, "Serving kNN through the monthly refresh: per-version partial
    indexes", cover the full sequence) -- never before the switch, and never for the
    `model_version` currently being served.

    The index is dropped *before* the rows are deleted, deliberately the reverse of the
    bead's own shorthand ("drop the old version's rows and index"): dropping first means
    the bulk `DELETE` below runs with no partial index left to maintain row-by-row, which
    is exactly the row-by-row maintenance cost the per-version scheme (see the module
    comment above) exists to avoid during a bulk change. Both orders are equally correct --
    nothing still queries this `model_version` once `catalog-api` has switched away from
    it -- so this is a performance choice, not a correctness one.

    1. Refuses, logging why, unless `index_name` is a safe, unquoted SQL identifier
       (`_valid_index_name`), exactly like the build side.
    2. Refuses, logging why, unless `model_version` is non-blank (`_valid_model_version`).
    3. Refuses, logging why, unless `cursor`'s connection is already in autocommit mode
       (`_connection_is_autocommit`) -- `DROP INDEX CONCURRENTLY` cannot run inside a
       transaction block, exactly like `CREATE INDEX CONCURRENTLY`.
    4. `DROP INDEX CONCURRENTLY IF EXISTS <index_name>`.
    5. `DELETE FROM public.artist_embeddings WHERE model_version = <model_version>`, with
       `model_version` bound as an ordinary parameter -- a `DELETE`'s `WHERE` value, unlike
       an index name in DDL position, has a bind-parameter spelling, so it is never
       interpolated into the statement text.

    Returns the number of failed steps (0 means both the index and the rows are gone, or
    were already gone).
    """
    if not _valid_index_name(index_name):
        logger.error(
            "❌ Refusing to retire model_version %r: %r is not a safe index identifier",
            model_version,
            index_name,
        )
        return 1

    if not _valid_model_version(model_version):
        logger.error("❌ Refusing to retire an artist_embeddings version: %r is not a usable model_version", model_version)
        return 1

    if not _connection_is_autocommit(cursor):
        logger.error(
            "❌ Refusing to retire %s: DROP INDEX CONCURRENTLY cannot run inside a transaction "
            "block -- connect (or call set_autocommit) with autocommit=True first",
            index_name,
        )
        return 1

    try:
        await cursor.execute(_artist_embeddings_version_index_drop_statement(index_name))
        logger.info("✅ Schema: %s (dropped)", index_name)
    except Exception as error:
        logger.error("❌ Failed to drop %s while retiring model_version %r: %s", index_name, model_version, error)
        return 1

    try:
        await cursor.execute(_ARTIST_EMBEDDINGS_VERSION_DELETE_SQL, (model_version,))
        logger.info("✅ Schema: retired model_version %r rows from public.artist_embeddings", model_version)
    except Exception as error:
        logger.error("❌ Failed to delete retired model_version %r rows: %s", model_version, error)
        return 1

    return 0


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


_VECTOR_EXTENSION_INSTALLED_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = %s)"


async def _vector_extension_installed(cursor: Any) -> bool:
    """Return whether `vector` is already installed on this database.

    Checked first, and separately from availability: once installed, every
    downstream statement runs regardless of the connecting role's privilege,
    the same as any other `IF NOT EXISTS` object in this module.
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


PG_STAT_STATEMENTS_EXTENSION = "pg_stat_statements"
_PG_STAT_STATEMENTS_STATEMENT = (
    "pg_stat_statements extension",
    f"CREATE EXTENSION IF NOT EXISTS {PG_STAT_STATEMENTS_EXTENSION}",
)
_SHARED_PRELOAD_LIBRARIES_QUERY = "SELECT current_setting('shared_preload_libraries')"


async def _pg_stat_statements_preloaded(cursor: Any) -> bool:
    """Return whether the server preloads pg_stat_statements via shared_preload_libraries.

    Without the preload the extension's views fail at query time, so creating it
    would leave a database that looks ready and then errors on first use.
    """
    try:
        await cursor.execute(_SHARED_PRELOAD_LIBRARIES_QUERY)
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read shared_preload_libraries: %s", error)
        return False
    if row is None or row[0] is None:
        return False
    libraries = [name.strip() for name in str(row[0]).split(",")]
    return PG_STAT_STATEMENTS_EXTENSION in libraries


async def _apply_pg_stat_statements(cursor: Any, counts: SchemaRunCounts | None = None) -> int:
    """Create pg_stat_statements in this database when the server can, skipping with a logged reason otherwise.

    Three states, checked in cost order: already installed (nothing to do, so a rerun is a no-op),
    not preloaded by the server (skipped, since the extension's views would error), or preloaded but
    not installed and the connecting role is not a superuser (skipped, since the extension is not
    trusted). A skip is a notice, never a failed schema statement, so the init still succeeds.
    Returns the number of failed statements, as every other schema step does.
    """
    if await _extension_installed(cursor, PG_STAT_STATEMENTS_EXTENSION):
        logger.info("✅ Schema: %s already installed", PG_STAT_STATEMENTS_EXTENSION)
        if counts is not None:
            counts.succeeded += 1
        return 0
    if not await _pg_stat_statements_preloaded(cursor):
        logger.info(
            "⏭️  Skipped %s: the server does not preload it (add it to shared_preload_libraries to enable the query audit)",
            PG_STAT_STATEMENTS_EXTENSION,
        )
        return 0
    if not await _is_superuser(cursor):
        logger.info(
            "⏭️  Skipped %s: the connecting role is not a superuser and the extension is not trusted "
            "(as a superuser, run: CREATE EXTENSION IF NOT EXISTS %s)",
            PG_STAT_STATEMENTS_EXTENSION,
            PG_STAT_STATEMENTS_EXTENSION,
        )
        return 0
    _success, failures = await _execute_schema_statements(cursor, [_PG_STAT_STATEMENTS_STATEMENT], counts)
    return failures


async def _extension_installed(cursor: Any, name: str) -> bool:
    """Return whether the extension `name` is already installed on this database."""
    try:
        await cursor.execute(_VECTOR_EXTENSION_INSTALLED_QUERY, (name,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.error("❌ Could not read pg_extension: %s", error)
        return False
    return bool(row is not None and row[0])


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


RETIRED_TABLE_STATEMENT_NAMES: dict[str, str] = {
    "queue_metrics": "queue_metrics table retired",
    "service_health_metrics": "service_health_metrics table retired",
}
_RETIRED_TABLE_COUNT_QUERIES: dict[str, str] = {
    "queue_metrics": "SELECT count(*) FROM public.queue_metrics",
    "service_health_metrics": "SELECT count(*) FROM public.service_health_metrics",
}
ALLOW_RETIRED_DROP_ENV = "POSTGRES_ALLOW_RETIRED_DROP"


async def _guard_retired_table_drops(
    cursor: Any, statements: list[tuple[str, Any]], *, allow_retired_drop: bool
) -> tuple[list[tuple[str, Any]], int]:
    """Count the rows a retirement drop would delete; keep a drop of a non-empty table only when allowed.

    Returns the statements to run and the number of refused drops. Each refusal counts as a failure, so the
    initializer exits nonzero and the operator sees it; an empty or absent table drops as before. The count
    runs before the drop and is logged at warning level so the deleted row count is on record.
    """
    refused: set[str] = set()
    for table, statement_name in RETIRED_TABLE_STATEMENT_NAMES.items():
        try:
            await cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
            row = await cursor.fetchone()
            if not (row and row[0] is True):
                continue
            await cursor.execute(_RETIRED_TABLE_COUNT_QUERIES[table])
            count_row = await cursor.fetchone()
            rows = int(count_row[0]) if count_row else 0
        except Exception as error:
            logger.error("❌ Schema: could not count rows in retired table %s (%s); not dropping it", table, error)
            refused.add(statement_name)
            continue
        if rows == 0:
            continue
        if allow_retired_drop:
            logger.warning("⚠️ Schema: dropping retired table %s with %d row(s) (%s is set)", table, rows, ALLOW_RETIRED_DROP_ENV)
        else:
            logger.error(
                "❌ Schema: retired table %s still holds %d row(s); not dropping it. Back it up or confirm "
                "VictoriaMetrics holds the series, then re-run with %s=true to drop it.",
                table,
                rows,
                ALLOW_RETIRED_DROP_ENV,
            )
            refused.add(statement_name)
    kept = [item for item in statements if item[0] not in refused]
    return kept, len(refused)


# ── One initializer at a time ──
# Two initializers started together (a restart loop, two replicas, a manual run during a deploy)
# used to apply the same statements to one catalog at once. `IF NOT EXISTS` is not a guard against
# that: both sessions see the object missing, both create it, and the loser fails on the catalog's
# unique index (`pg_type_typname_nsp_index`, `pg_class_relname_nsp_index`, `tuple concurrently
# updated`). Three initializers against an empty database all exited 1 with 230-254 failures each.
# The apply therefore holds one session advisory lock for its whole run, so a second initializer
# waits for the first and then finds every object present. An advisory lock is scoped to the
# current database and queues only other takers of the same key, never a reader or writer of a
# table, so the wait blocks nothing but the second initializer. It needs a session connection
# (direct or a session-mode pooler), as the init's session `lock_timeout` already does.
SCHEMA_INIT_APPLY_LOCK_KEY = "groovemap:schema-init"
# How long an initializer waits for another to finish before it gives up and exits nonzero. A first
# apply takes seconds; an upgrade that builds an index on a loaded table can take minutes.
SCHEMA_INIT_APPLY_LOCK_WAIT_MS = 15 * 60 * 1000
_APPLY_TRY_LOCK_QUERY = "SELECT pg_catalog.pg_try_advisory_lock(pg_catalog.hashtextextended(%s, 0))"
_APPLY_LOCK_QUERY = "SELECT pg_catalog.pg_advisory_lock(pg_catalog.hashtextextended(%s, 0))"
_APPLY_UNLOCK_QUERY = "SELECT pg_catalog.pg_advisory_unlock(pg_catalog.hashtextextended(%s, 0))"


async def _acquire_apply_lock(cursor: Any, *, wait_ms: int) -> bool:
    """Take the session advisory lock that serializes schema initializers; return whether it is held.

    Tries once without waiting, so the usual lone run logs nothing extra. If another initializer
    holds the lock, waits for it under a `lock_timeout` of `wait_ms` (the server applies
    `lock_timeout` to advisory lock waits too) and logs how long the wait took. A timeout or any
    other error returns False: the caller applies nothing and reports failure.
    """
    try:
        await cursor.execute(_APPLY_TRY_LOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
        row = await cursor.fetchone()
        if row and row[0] is True:
            return True
        logger.warning(
            "⏳ Schema: another initializer is applying the schema to this database; waiting up to %d s for it to finish",
            wait_ms // 1000,
        )
        started = time.perf_counter()
        # A lock_timeout of 0 means "wait forever", so a zero or negative wait is clamped to 1 ms.
        await cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{max(int(wait_ms), 1)}ms",))
        await cursor.execute(_APPLY_LOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
    except Exception as error:
        if getattr(error, "sqlstate", None) == _LOCK_NOT_AVAILABLE_SQLSTATE:
            logger.error(
                "❌ Schema: another initializer was still applying the schema after %d s; nothing was applied. "
                "Check for a stuck initializer (pg_locks, locktype 'advisory') and run the init again.",
                wait_ms // 1000,
            )
        else:
            logger.error("❌ Schema: could not take the schema-init lock (%s); nothing was applied", error)
        return False
    logger.info("✅ Schema: the other initializer finished after %.1f s; applying (expected: every object present)", time.perf_counter() - started)
    return True


async def _release_apply_lock(cursor: Any) -> None:
    """Release the schema-init lock before the connection goes back to the pool."""
    try:
        await cursor.execute(_APPLY_UNLOCK_QUERY, (SCHEMA_INIT_APPLY_LOCK_KEY,))
        row = await cursor.fetchone()
    except Exception as error:
        logger.warning("Schema: could not release the schema-init lock (%s); it ends with the session", error)
        return
    if not (row and row[0] is True):
        logger.warning("Schema: the schema-init lock was not held at release; the connection may not be a single session")


async def create_postgres_schema(
    pool: Any,
    *,
    preprovisioned: bool = False,
    allow_retired_drop: bool = False,
    lock_timeout_ms: int = SCHEMA_INIT_LOCK_TIMEOUT_MS,
    lock_attempts: int = SCHEMA_INIT_LOCK_ATTEMPTS,
    apply_lock_wait_ms: int = SCHEMA_INIT_APPLY_LOCK_WAIT_MS,
) -> int:
    """Create all PostgreSQL tables and indexes; return the number of steps that did not complete.

    The count is `SchemaRunCounts.unfinished` (failed plus never attempted); see `apply_postgres_schema`
    for the full tally.

    With `preprovisioned=True` the operator owns the cluster-level objects: no
    `CREATE EXTENSION` or `CREATE ROLE` is issued (see `_apply_preprovisioned_vector_schema`).

    Safe to call on every startup; all statements use IF NOT EXISTS so
    subsequent calls are no-ops for already-created schema objects. Safe to call from
    several initializers at once: the apply holds a session advisory lock on this database
    (`SCHEMA_INIT_APPLY_LOCK_KEY`), so a second caller waits for the first and then finds
    every object present instead of racing it on the catalog. The vector
    extension, the artist embedding table, and the embedding pipeline role are
    applied last, each skipped with a
    logged reason when its own guard is closed; see `_apply_vector_schema`.
    The artist embeddings HNSW index is deliberately *not* applied here --
    building it needs a temporary `maintenance_work_mem` bump this one-shot,
    unattended initializer must never decide to make on its own; see
    `build_artist_embeddings_index`.

    Args:
        pool: An AsyncPostgreSQLPool instance (from common.postgres_resilient).
        preprovisioned: The operator owns cluster-level objects.
        lock_timeout_ms: How long one statement may wait for a lock before it is retried.
        lock_attempts: Attempts per statement before the init stops and reports it.
        allow_retired_drop: Permit dropping a retired table (`queue_metrics`, `service_health_metrics`)
            that still holds rows. Off by default: such a drop is refused and counted as a failure.
        apply_lock_wait_ms: How long to wait for another initializer that holds the schema-init lock.

    Returns:
        Number of failed schema statements plus declared columns the catalog does not match, plus the
        statements never attempted because the run stopped (0 means
        every statement succeeded and every declared column has its declared type, nullability and
        default; see `groovemap_schema.declared_columns`). Every statement counts as not attempted when
        the schema-init lock could not be taken, and the later statements do when one could not get its lock. Apart from waiting up to `apply_lock_wait_ms`
        for another initializer, the init never waits on another transaction for longer than
        `lock_timeout_ms * lock_attempts` plus the pauses.
    """
    return (
        await apply_postgres_schema(
            pool,
            preprovisioned=preprovisioned,
            allow_retired_drop=allow_retired_drop,
            lock_timeout_ms=lock_timeout_ms,
            lock_attempts=lock_attempts,
            apply_lock_wait_ms=apply_lock_wait_ms,
        )
    ).unfinished


async def apply_postgres_schema(
    pool: Any,
    *,
    preprovisioned: bool = False,
    allow_retired_drop: bool = False,
    lock_timeout_ms: int = SCHEMA_INIT_LOCK_TIMEOUT_MS,
    lock_attempts: int = SCHEMA_INIT_LOCK_ATTEMPTS,
    apply_lock_wait_ms: int = SCHEMA_INIT_APPLY_LOCK_WAIT_MS,
) -> SchemaRunCounts:
    """Apply the schema as `create_postgres_schema` does and return the run's one tally.

    Every step the run reports (each statement, the vector, role, grant and extension steps, the
    refused drops, the drift check and the version record) is counted once, so
    `succeeded + failed + not_attempted == total` and `total` equals the `✅ Schema:` plus `❌` lines.
    """
    logger.info("🔧 Creating PostgreSQL schema (tables and indexes)...")
    counts = SchemaRunCounts()

    async with pool.connection() as conn:
        await conn.set_autocommit(True)
        # psycopg async cursor types are not fully inferred by mypy
        async with conn.cursor() as cursor_cm:
            cursor = cast("Any", cursor_cm)
            statements = list(_schema_statements())
            if preprovisioned:
                statements = [item for item in statements if item[0] not in _PREPROVISIONED_EXTENSION_STATEMENT_NAMES]
            # Everything below, the retired-table row counts included, runs as the only initializer
            # on this database; see SCHEMA_INIT_APPLY_LOCK_KEY.
            if not await _acquire_apply_lock(cursor, wait_ms=apply_lock_wait_ms):
                await _reset_lock_timeout(cursor)
                counts.not_attempted += len(statements)
            else:
                try:
                    await _apply_schema_under_lock(
                        cursor,
                        statements,
                        preprovisioned=preprovisioned,
                        allow_retired_drop=allow_retired_drop,
                        lock_timeout_ms=lock_timeout_ms,
                        lock_attempts=lock_attempts,
                        counts=counts,
                    )
                finally:
                    await _release_apply_lock(cursor)

    logger.info(f"✅ PostgreSQL schema creation complete: {counts.summary()}")
    return counts


async def _reset_lock_timeout(cursor: Any) -> None:
    """Reset the session `lock_timeout`; the next borrower of the pooled connection must not inherit it."""
    try:
        await cursor.execute("RESET lock_timeout")
    except Exception as error:
        logger.warning("Schema: could not reset lock_timeout (%s)", error)


async def _apply_schema_under_lock(
    cursor: Any,
    statements: list[tuple[str, Any]],
    *,
    preprovisioned: bool,
    allow_retired_drop: bool,
    lock_timeout_ms: int,
    lock_attempts: int,
    counts: SchemaRunCounts,
) -> int:
    """Apply the schema while holding the schema-init lock, recording every step in `counts`.

    Returns the number of failed steps, as `create_postgres_schema` always has: statements that were
    never attempted because the run stopped are in `counts.not_attempted`, not in this number.
    """
    statements, refused_drops = await _guard_retired_table_drops(cursor, statements, allow_retired_drop=allow_retired_drop)
    try:
        await cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{int(lock_timeout_ms)}ms",))
    except Exception as error:
        logger.warning("Schema: could not set lock_timeout (%s); statements may wait for locks", error)
    try:
        # A refused drop was taken out of `statements`; it is a failed step of this run all the same.
        counts.failed += refused_drops
        _success, bounded_failures = await _execute_schema_statements_bounded(
            cursor,
            statements,
            lock_timeout_ms=lock_timeout_ms,
            attempts=lock_attempts,
            retry_pause_s=SCHEMA_INIT_LOCK_RETRY_PAUSE_S,
            counts=counts,
        )
        failure_count = refused_drops + bounded_failures - counts.not_attempted
        if preprovisioned:
            failure_count += await _apply_preprovisioned_vector_schema(cursor, counts)
        else:
            failure_count += await _apply_vector_schema(cursor, counts)
            failure_count += await _apply_pg_stat_statements(cursor, counts)
        # Exit 0 is deployment's readiness signal, so it has to mean the database matches this schema,
        # not only that no statement raised: an idempotent rerun leaves a hand-altered column as it is.
        failure_count += await _verify_and_record(cursor, failure_count + counts.not_attempted, counts)
    finally:
        await _reset_lock_timeout(cursor)
    return failure_count
