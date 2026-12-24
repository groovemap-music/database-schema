"""Operational tables: sync history, the admin audit log, the loader latches and refresh jobs, retired metrics."""

from __future__ import annotations


_OPERATIONS_TABLES: list[tuple[str, str]] = [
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
    # this repository is the sole DDL issuer (see docs/architecture/loader-coordination.md and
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
    # same relation when it adopts the pattern; see docs/architecture/loader-coordination.md.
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
