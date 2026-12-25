"""Tables analytics-engine writes its computed insights into."""

from __future__ import annotations

from groovemap_schema.pg.retired_indexes import _drop_unread_index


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
