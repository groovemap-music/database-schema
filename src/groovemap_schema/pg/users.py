"""Per-user tables: accounts, OAuth and app tokens, app config, collections and wantlists."""

from __future__ import annotations

from groovemap_schema.pg.identity import _IDENTITY_TABLES
from groovemap_schema.pg.operations import _OPERATIONS_TABLES


# User-facing tables for auth and personal data
_USER_ACCOUNT_TABLES: list[tuple[str, str]] = [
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
]

# The public tables in creation order, which foreign keys fix: the native identity tables
# reference `users`, `user_collections` and `user_wantlists`, so they come after them.
_USER_TABLES: list[tuple[str, str]] = [*_USER_ACCOUNT_TABLES, *_IDENTITY_TABLES, *_OPERATIONS_TABLES]
