# The PostgreSQL inventory

The executable PostgreSQL inventory is the package
[`src/groovemap_schema/pg/`](../../src/groovemap_schema/pg/__init__.py), one module per area.
[`src/groovemap_schema/postgres.py`](../../src/groovemap_schema/postgres.py) re-exports every name
and applies the statements in the order `_schema_statements()` gives. To add a column or an index,
edit the module named for its table below:

- public Discogs document tables, in [`pg/entities.py`](../../src/groovemap_schema/pg/entities.py): `artists`, `labels`, `masters`, and `releases`;
- account tables, in [`pg/users.py`](../../src/groovemap_schema/pg/users.py): `users`, `oauth_tokens`, `app_tokens`, `app_config`,
  `user_collections`, and `user_wantlists`;
- operational tables, in [`pg/operations.py`](../../src/groovemap_schema/pg/operations.py): `sync_history`, `extraction_history`,
  `admin_audit_log`, `loader_extraction_latch`, `loader_derived_refresh_cursor`, and
  `loader_derived_refresh_job` (see [Loader coordination](loader-coordination.md));
- `extraction_history.source` (`VARCHAR(20)`, nullable, no default, no backfill) records which
  extractor a run went to. A named CHECK, `extraction_history_source_check`, allows NULL,
  `'discogs'`, or `'musicbrainz'`, and `idx_extraction_history_source_created_at` indexes
  `(source, created_at DESC)`. Rows written before the column existed keep `source` NULL. Each
  step is idempotent, so a second application is a no-op and a database whose table predates
  the column gains it. See `extraction_history_source` in
  [the persistence compatibility contract](../../contracts/persistence/);
- native identity tables, in [`pg/identity.py`](../../src/groovemap_schema/pg/identity.py) (see [Identity](identity.md)): `catalog_items`, `artifacts`, `owned_copies`,
  `collection_snapshots`, `observations`, `provider_aliases`, `catalog_item_supersessions`,
  `catalog_item_moves`, and `identity_link_events`, plus `identity_ledger_refresh_state` and the four
  Identity Ledger tables, in [`pg/ledger.py`](../../src/groovemap_schema/pg/ledger.py) and [`pg/ledger_events.py`](../../src/groovemap_schema/pg/ledger_events.py) (see
  [the precomputed Identity Ledger](identity-ledger.md)): `identity_ledger_edition_events`,
  `identity_ledger_edition_parents`, `identity_ledger_work_summary`, and
  `identity_ledger_density`);
- retired, in [`pg/operations.py`](../../src/groovemap_schema/pg/operations.py): `queue_metrics` and `service_health_metrics` are no longer created. The schema
  runs `DROP TABLE IF EXISTS` for each (their indexes go with them), so applying it to a
  database that still has them removes them and a second application is a no-op. Their rows
  are not migrated: VictoriaMetrics holds the same series (ADR 0018). See `retired_relations`
  in [the persistence compatibility contract](../../contracts/persistence/);
- insight tables in the `insights` schema, in [`pg/insights.py`](../../src/groovemap_schema/pg/insights.py): `artist_centrality`, `genre_trends`,
  `label_longevity`, `monthly_anniversaries`, `data_completeness`, `release_rarity`,
  `community_counts`, `computation_log`, and `activity_summary` (analytics-engine's
  daily per-dimension rollup of `activity` events and impressions, keyed by
  `summary_date`, `dimension`, and `dimension_key`);
- the Genre Atlas insight tables, all written by analytics-engine (design spike
  the Genre Atlas design, recommendation for B) and read by catalog-api:
  - `style_year_counts`: release and master counts per style and year, keyed by `(style, year)`,
    from which the style lifecycle stages are computed;
  - `genre_year_counts`: release counts per genre and year, keyed by `(genre, year)`, from which
    genre emergence years are computed; it mirrors `style_year_counts` without the master count;
  - `style_parents`: every parent genre of a style at share >= 0.20, keyed by `(style, genre)`,
    with `share` in (0, 1] and exactly one `is_dominant` parent per style (at most one is enforced
    by a partial unique index; "at least one" is the writer's contract);
  - `genre_atlas_sectors`: the genre ring, one row per genre per month, keyed by `(month, genre)`
    with every column NOT NULL. `ring_order` is the genre's position on the ring;
    `sector_start` and `sector_end` are the sector bounds in radians and may wrap past 2π,
    so `sector_end` is not constrained against `sector_start`; `x` and `y` are the genre
    node's position in the layout's unit plane;
  - `style_atlas_layout`: one row per placed style node per month, keyed by
    `(month, node_kind, style, genre)`, with `node_kind` either `style` or `ghost` (a copy under
    a secondary parent). `genre` is the host sector: the dominant parent for a style row and the
    secondary parent for a ghost row. `x` and `y` are in the same unit plane. Genre nodes live in
    `genre_atlas_sectors`, so no key column holds a sentinel. Both layout tables keep prior months
    so the next monthly run can pin the ring order and sector frames to the previous frame;
  - `style_landmark_masters`: the landmark masters of a style for the Genre Atlas master plane,
    keyed by `(style, master_id)`, each with a `title`, an optional `year`, a non-negative
    `release_count`, and a `rank` from 1 to 25 that is unique within the style
    (`UNIQUE (style, rank)`); and
  - `style_cotags`: the lateral co-tag edges of a style for the Genre Atlas, on demand: the top 25
    other styles that share releases with it, keyed by `(style, other)`, with every column NOT NULL,
    a non-negative `release_count` of shared releases, and a `rank` from 1 to 25 that is unique
    within the style (`UNIQUE (style, rank)`). A style is never its own co-tag
    (`CHECK (style <> other)`);
- activity tables in the `activity` schema, in [`pg/activity.py`](../../src/groovemap_schema/pg/activity.py) (see [Activity](activity.md)): `user_subjects`,
  `consent_grants`, `events`, `impressions`, `event_idempotency`, and `erasures`;
- MusicBrainz tables in the `musicbrainz` schema, in [`pg/musicbrainz.py`](../../src/groovemap_schema/pg/musicbrainz.py): `artists`, `labels`, `releases`,
  `release_groups`, `relationships`, and `external_links`;
- the `graph` schema, in the `pg/graph_*.py` modules, its statements in order in [`pg/graph.py`](../../src/groovemap_schema/pg/graph.py)
  (see [Graph schema](graph.md));
- the title search side tables `public.release_search` and `public.master_search`, in
  [`pg/search.py`](../../src/groovemap_schema/pg/search.py) (see [Title search](search.md));
- the reload seen lists in the `loader_seen` schema, in [`pg/seen_lists.py`](../../src/groovemap_schema/pg/seen_lists.py) (see
  [Reload seen lists](reload-seen-lists.md));
- indexes retired on evidence, in [`pg/retired_indexes.py`](../../src/groovemap_schema/pg/retired_indexes.py) (see
  [Unread indexes retired](retired-indexes.md));
- `public.artist_embeddings`, in [`pg/vector_schema.py`](../../src/groovemap_schema/pg/vector_schema.py), with its HNSW indexes in [`pg/embedding_indexes.py`](../../src/groovemap_schema/pg/embedding_indexes.py)
  (see [Vector embeddings and the embedding pipeline role](vectors.md)),
  guarded on the `vector` extension being present, alongside the `embedding_pipeline` role;
  and
- `public.artist_embedding_releases` and `public.artist_similar_artists`, in [`pg/similarity.py`](../../src/groovemap_schema/pg/similarity.py) (see
  [Precomputed similar-artist lists](similar-artists.md)), which do not depend on the `vector` extension.

The statement lists also carry the migrations required for an existing database: additive
authentication and media columns, rarity-signal columns, Discogs cross-reference widening to
`BIGINT`, the widened `musicbrainz.relationships` natural key (`UNIQUE NULLS NOT DISTINCT` across both entity
identifiers and types, relationship type, dates, and attributes), and the hash key beside it (see
[MusicBrainz relationships: the hash key](musicbrainz.md#musicbrainz-relationships-the-hash-key)). These statements intentionally run with the table/index declarations because
`CREATE TABLE IF NOT EXISTS` cannot update an existing table. Do not translate them into an
out-of-band migration or remove retained provenance fields.

`musicbrainz.relationships` and `musicbrainz.external_links` were declared with `created_at`
only, unlike every other MusicBrainz entity table, so an additive `updated_at TIMESTAMPTZ NOT
NULL DEFAULT NOW()` column (with a plain index, `idx_mb_rels_updated_at` and
`idx_mb_links_updated_at`) closes the gap. `musicbrainz-sql-loader` is the consumer:
delete-reconciliation, modelled on `discogs-sql-loader`'s `purge_stale_rows` over the Discogs
entity tables' own `updated_at`, refreshes the column on every upsert and deletes rows where
`updated_at < run start` at the end of a full re-extraction. DDL ownership is this repository
alone, so the column is declared here rather than carried as a startup `ALTER` in the loader.
