# Changelog

All notable changes to the GrooveMap database schema will be documented here.

## Unreleased

### Release notes

A schema-init rerun against a finished schema now takes no lock on any graph view or table. It used to re-send the 37 `graph` views, the eight capture triggers and the two `n_distinct` settings, which take ACCESS EXCLUSIVE, SHARE ROW EXCLUSIVE and SHARE UPDATE EXCLUSIVE, so one open reader of a graph view, one open writer or a manual `ANALYZE` of `graph.credited_on` stopped the run with exit 1. Each view and trigger now carries a comment with a digest of its definition, and a rerun sends only what differs. A database from before this release is sent each view and trigger once, on its first run, and stamped; that first run takes the same locks as before, so run it when nothing holds those views. The one new comment is on the `activity.events` claim trigger. `--plan` no longer keeps SHARE ROW EXCLUSIVE on `activity.events` until it ends. No table, column or index changes, and the contract is unchanged.

The initializer now refuses to drop any retired table that still holds rows, as the README promises: the guard reads the shape of each `DROP TABLE IF EXISTS` instead of a list of two names, so `identity_ledger_work_summary_day` is covered too. A database that still holds rows in it now needs `POSTGRES_ALLOW_RETIRED_DROP=true` for the drop (the rows are derived and can be rebuilt). A rerun also sends a trigger again when somebody disabled it by hand, as `CREATE OR REPLACE` used to. `--plan` shows a trigger it only recreates as `replace`, not as a drop, so status 3 means a relation, column or constraint is dropped; and it exits 1, listing each difference, when the run would fail on a column whose type, nullability or default differs from the declaration. No table, column or index changes, and the contract is unchanged.

The schema check after an apply now also covers keys and indexes. Every declared primary, unique and foreign key must be present (compared by kind and columns, not by name or `ON DELETE` action) and every declared index must exist under its name with its declared definition; a missing or changed one fails the run and is named, where it used to exit 0. An addition a newer release or an operator made is never a failure, and a database a newer release applied only warns. `docs/runtime-configuration.md` lists what exit 0 covers and what it does not. No contract change: consumers need no new copy of `contracts/persistence/v1`. An index whose definition needs an extension the database does not have, the `graph.genre` and `graph.style` trigram indexes without `pg_trgm`, is skipped by the run on purpose and is not expected: the snapshot records the extension each index needs, read from its definition, and a missing index fails the check only while that extension is installed. The same holds for `--plan`.

A port that is not a number (`POSTGRES_PORT`, a port in `POSTGRES_HOST`, `NEO4J_PORT`) is refused with a `refusing to start:` line and exit 2 instead of being replaced by 5432, and an unreadable `*_FILE` secret is the same refusal instead of a traceback, even for `--version`. `--plan` sends its log lines to stderr, and a run outside the container no longer starts with a warning about `/logs`. The summary total is the same on every run: the drift check and the version record count as two steps, the second not attempted when an earlier step failed; a failed run's status is now failed steps plus that one. `NEO4J_DATABASE` (default `neo4j`) names the Neo4j database.

## v0.19.0 (2026-12-25)

### Release notes

Schema-init adds a nullable `dump_version TEXT` column to `musicbrainz.artists`, `labels`, `releases` and `release_groups`, with no backfill. `musicbrainz-sql-loader` uses it to stop a late event from an older dump overwriting a newer row. Apply this schema before deploying a loader that writes the column. Adding it takes a brief `ACCESS EXCLUSIVE` lock on each of the four tables, with no rewrite.

A schema-init rerun against a finished schema also skips the `graph.genre` and `graph.style` trigram indexes when they exist. Each sits in a block that checks for `pg_trgm`, which the rerun used to send every time, so it waited for `SHARE` on the table behind any open writer. No row or definition changes, and there is no manual step.

Schema-init adds four `loader_seen` lists, `musicbrainz_artists`, `musicbrainz_labels`, `musicbrainz_release_groups` and `musicbrainz_releases`, each keyed on the row's `mbid`, with `_stale` and `_shadow` functions like the existing lists. `musicbrainz-sql-loader` can then purge entities deleted upstream without rewriting the unchanged ones. The lists are new unlogged tables, so applying the schema takes no lock on an existing table, and a rerun takes none either. Nothing writes to them until a loader release that names them.

### Feat

- **postgres**: add loader_seen lists for MusicBrainz entities
- **postgres**: add dump_version to the MusicBrainz entity tables

### Fix

- **plan**: plan the trigram index blocks under their own guard
- **postgres**: let a rerun skip the genre and style trigram index blocks

## v0.18.0 (2026-12-25)

### Release notes

The package now says what the README already told other services: contract v1 is stable. The package classifier moves from `Development Status :: 3 - Alpha` to `Development Status :: 5 - Production/Stable`, and the README states that contract v1 is the compatibility promise and what it covers. The rules themselves are unchanged: additive changes stay within v1, and renames, removals, type changes, constraint changes or changed relationship semantics need a new major contract and a migration. The package version stays `0.x` and `major_version_zero` stays `true`; moving to `1.0.0` is a release decision for the operator. No schema, configuration or manual step changes.

Schema-init adds a nullable `dump_version TEXT` column to the Discogs `artists`, `labels`, `masters` and `releases` tables, with no backfill. `discogs-sql-loader` uses it to stop a late event from an older dump overwriting a newer row. Apply this schema before deploying a loader that writes the column. Adding it takes a brief `ACCESS EXCLUSIVE` lock on each of the four tables, with no rewrite.

A schema-init rerun against a finished schema no longer fails when a transaction is open on `artists`, `labels`, `masters` or `releases`. The `updated_at` and `gm_item_id` indexes and the `gm_item_id` column on those four tables were always re-sent, so a reader such as a backup made the rerun wait for `ACCESS EXCLUSIVE`, and a writer such as the loader made it wait for `SHARE`. After 3 lock timeouts the init stopped with exit 1, which the deployment reads as not ready. A rerun now finds those objects already present and skips them, as it does for every other index and column. No row or definition changes, and there is no manual step.

Schema-init no longer fails when several copies start at once, as happens with a restart loop or two replicas. Before, a `CREATE DATABASE` that lost the race failed the losers, and against an empty database every copy exited 1 with hundreds of catalog unique-violation errors. Now the PostgreSQL apply holds a session advisory lock on the database, so a second copy waits up to 15 minutes for the first and then finds every object present. A `CREATE DATABASE` that another copy won counts as success. On Neo4j, a rule another copy has just created counts as applied, and a transient deadlock is retried. Every copy exits 0 and the schema matches what a single run builds. The lock needs a direct or session-mode pooled PostgreSQL connection, as the init's session `lock_timeout` already did. No schema, configuration or manual step changes.

A schema-init exit of 0 now means the database matches the declared schema, not only that no statement raised. Every statement is idempotent, so a column changed by hand kept its wrong type, nullability or default through every rerun, and the init still exited 0. After the apply, the init now compares every declared table column's type, nullability and default with the catalog, logs each difference as `Schema drift`, and exits 1. It does not change an existing column: restore it, or apply the migration that should have, then rerun. A column the schema does not declare is logged as a warning and fails nothing. The declared columns ship in the package as `declared_columns.json`. A clean apply now records its package version in a new one-row table, `public.database_schema_version`. When that row shows a newer package has applied the database, as after an image rollback, drift is logged as warnings and the init still exits 0. A deliberate schema rollback that undoes a newer version's changes should also delete that row. The comparison is one catalog read per init and takes no table lock.

A source distribution built locally now holds only `src/`, `contracts/`, `pyproject.toml`, `README.md`, `LICENSE`, `NOTICE` and `.gitignore`. Before, hatchling packed every file the tracked `.gitignore` did not exclude, so a build in a checkout with local issue-tracker state under `.beads/` and `.bh/` made a 54.5 MB sdist holding it; even a clean clone shipped the docs, tests, scripts and `.github`. The tracked `.gitignore` now also ignores `.beads/`, `.bh/` and `.100x/`. The wheel, the image and the schema are unchanged.

### Feat

- **initializer**: add --plan to preview a run read-only
- **postgres**: add dump_version to the Discogs entity tables

### Fix

- **security**: verify the automation pin is the release tag its comment names
- **packaging**: promote patched runtime dependency metadata
- **security**: replace vulnerable JSON codec with patched compatibility bridge
- **docs**: list each runtime metric once and pin the list to the code
- **postgres**: compare each capture trigger's definition, not how many exist
- **postgres**: make the schema run's summary counts add up
- **initializer**: refuse to start without an explicit host or non-default passwords
- **release**: read the version from commit subjects, and reject an empty release
- **build**: ship only the package in the sdist, and ignore local tracker state
- **integration**: run the Neo4j half without PostgreSQL or the network
- **postgres**: fail the init when a declared column drifts, and record the applied version
- **schema-init**: let initializers started together all succeed
- **postgres**: refuse to drop a non-empty retired table unless allowed
- **postgres**: let a rerun skip the Discogs entity indexes and columns

### Refactor

- **postgres**: give native identity and operational tables their own modules
- **postgres**: split postgres.py by area into groovemap_schema.pg

## v0.17.0 (2026-12-01)

### Release notes

`groovemap-runtime` moves from python-libraries `e5d5ad6` to `c440b6f`. Operators see one change: schema-init's `db.client.operation.duration` and `db.client.connection.wait_time` histograms now have seconds-scale buckets (0.1 ms to 60 s) instead of the OpenTelemetry millisecond-scale defaults, which put nearly every observation in the first bucket. Metric names, units and attributes are unchanged. The `le` values change, so a query or alert that names an old `le` value must be updated, and percentiles over a window that spans the upgrade mix the two layouts. An operation longer than 60 s is counted in `+Inf`. The rest of the range changes `AsyncBatchEngine` and the agent tools, which schema-init does not use; the PostgreSQL pool, Neo4j driver and health probes are unchanged. No schema, configuration or manual step changes.

The image is now published as a multi-platform index for `linux/amd64` and `linux/arm64`, each platform built on a native runner, so an arm64 host pulls a native image. Pin the index digest; each host then selects its own platform. The schema and the initializer are unchanged, with no configuration or manual step.

### Fix

- **image**: keep buildx discoverable in the isolated docker config
- **telemetry**: give schema_init.duration seconds-scale buckets
- **deps**: move groovemap-runtime to c440b6f for seconds-scale buckets

## v0.16.1 (2026-11-15)

### Release notes

Schema-init drops eight more indexes that nothing reads, freeing 2.35 GB (2.19 GiB) on production, measured 2026-11-16. The free-text key lookups `graph.credited_to_company_id_hash`, `graph.person_name_trgm`, `graph.person_name_hash` and `graph.company_company_id_hash` (2.12 GB) were built for a planned PostgreSQL read of person and company, which went away when catalog-api removed its PostgreSQL graph backend in October 2026. Person and company reads, autocomplete included, run on Neo4j. The search filter indexes `idx_releases_year`, `idx_masters_year`, `idx_releases_genres` and `idx_releases_media_families` (232 MB) are never reached: catalog-api filters on `public.release_search` and `public.master_search` and casts the year to `int`. Production shows 0 scans for seven of the eight and 2 for `idx_releases_year`, and no repository has a query that could use any of them; `docs/audits/2026-11-14-unread-index-drops.md` has the evidence. `graph.same_as_person_name_hash` stays, because the embedding pipeline joins on it. The unique `<relation>_key` indexes are unchanged. The free-text key migration now restores `NOT NULL` on `graph.person.name`, `graph.company.company_id` and `graph.credited_to.company_id` without building a lookup index. The persistence contract's `graph_schema.free_text_keys` records `lookup: null` for those three relations, and a new `not_null_restored` field; no consumer reads either field and no writer changes. Stop the loaders, then run schema-init. Every drop is `DROP INDEX IF EXISTS`, takes its table lock for milliseconds, and a rerun is a no-op. No manual steps. Rollback is the original `CREATE INDEX` (in `tests/integration/test_unread_index_drops.py`) plus a rebuild, `CONCURRENTLY` on a live database.

### Perf

- **postgres**: retire the unread free-text key lookups and search filter indexes

## v0.16.0 (2026-11-15)

### Release notes

Schema-init drops 16 indexes that nothing reads, freeing 14.6 GiB (15.7 GB) on production: the `hash` index on `artists`, `labels`, `masters` and `releases` (4.3 GB); the name and title hash indexes on those four tables and on `musicbrainz.artists` and `musicbrainz.labels` (1.4 GB); the GIN indexes `idx_releases_identifiers`, `idx_releases_companies` and `idx_releases_labels` (5.3 GB); `graph.track_by_artist_reverse` (2.8 GB); `insights.idx_release_rarity_gem` (1.6 GB); and `musicbrainz.idx_mb_links_mbid` (0.4 GB, a left prefix of the unique key). Each had 0 scans on production and no reader in any consumer repository, including the rarely-run paths; `docs/audits/2026-11-14-unread-index-drops.md` has the per-index evidence and the 68 indexes that stay, with the reason for each. Stop the loaders, then run schema-init: every drop is `DROP INDEX IF EXISTS`, takes its table lock for milliseconds, and a rerun is a no-op. Reload write amplification falls with them; reads that exist today use other indexes (`data_id`, the relation keys). No manual steps. Rollback is the original `CREATE INDEX` plus a rebuild; the statements are in `tests/integration/test_unread_index_drops.py`. All other indexes are unchanged.

Schema-init drops `public.identity_ledger_work_summary_day` and its two indexes (`DROP TABLE IF EXISTS`; a database that never had it, or already dropped it, is unchanged). catalog-api v0.15.2 reads `identity_ledger_work_events` for a windowed works list and no longer reads the table, and the reviewed set runs catalog-api v0.15.3. A catalog-api older than v0.15.2 reads it for a window of full days, so apply this only after v0.15.2 or newer is the one running. The drop takes a brief ACCESS EXCLUSIVE lock on a table nothing reads, and frees 796 MB on production (5.2M rows). Rebuild and refresh no longer fill it and `identity_ledger_verify()` no longer returns a row for it, so each full ledger rebuild is about 50 s shorter (a refresh no longer replaces a dirty work's day rows either). The upgrade requests no rebuild. Rollback is the previous release's schema apply, which recreates the table empty, then `SELECT identity_ledger_request_rebuild();` and one `identity_ledger_refresh()`.

The OpenTelemetry packages move to 1.45.2 / 0.66b2, which fixes the quadratic-time `traceparent` parsing denial of service (Dependabot #2).

### Feat

- **postgres**: drop identity_ledger_work_summary_day

### Perf

- **postgres**: drop 16 unread indexes

## v0.15.1 (2026-11-11)

### Release notes

Schema-init grants `embedding_pipeline` `SELECT` on `public.loader_extraction_latch`, and nothing more. It is needed by analytics-engine v0.9.0's nightly similar-artists job, which reads the latch before each run so it can skip while a Discogs or MusicBrainz load is running. The role cannot write the latch. The grant is applied on every schema-init, guarded on the role's existence like the other role grants, and a rerun is a no-op. No manual steps are needed before or after. The change is additive. Deploy it before analytics-engine v0.9.0 runs its nightly job; on production, the grant is applied by the next schema-init.

### Fix

- **postgres**: grant embedding_pipeline SELECT on loader_extraction_latch

## v0.15.0 (2026-11-10)

### Release notes

Schema-init adds `public.identity_ledger_work_events (event, work_id, at, prev_at, next_at)`, created empty, unique on `(event, work_id, at)` and indexed on `(event, at DESC, work_id) INCLUDE (prev_at, next_at)`. It holds each work's distinct event instants per filter (`'any'` or an event type) with the previous and next instant, so catalog-api's windowed works list counts a `[since, until)` window (`prev_at IS NULL OR prev_at < since`) and pages it (`next_at IS NULL OR next_at >= until`, `ORDER BY at DESC, work_id`) from that index. On a populated ledger schema-init requests one ledger rebuild; after schema-init, as the schema owner and outside a transaction, run `SELECT identity_ledger_refresh();` (a full rebuild, about 6 minutes, of which the new table adds an estimated 30 to 55 seconds), then `SELECT * FROM identity_ledger_verify();` must return `0, 0, 0` for every relation. The table takes about 1.1 GB on production. catalog-api reads it only after that refresh. All changes are additive.

### Feat

- **postgres**: add identity_ledger_work_events for windowed works lists

## v0.14.0 (2026-11-10)

### Release notes

Stop the loaders, then run schema-init. It replaces `graph.refresh_artist_member_of()` and `graph.refresh_vertex_degree()` (`CREATE OR REPLACE`, milliseconds). Each now takes a transaction-scoped advisory lock before its `TRUNCATE`, so a Discogs refresh and a MusicBrainz refresh queue instead of interleaving. Where the `embedding_pipeline` role exists, schema-init grants it `USAGE` on schema `public`. It then revokes `EXECUTE` from `PUBLIC` on every SECURITY DEFINER routine the schema owner owns, outside the system schemas. The owner keeps its own grant, and trigger functions fire as before, because firing a trigger does not check `EXECUTE`. Where PUBLIC no longer holds the privilege, the revoke is skipped, so a rerun is a no-op. No manual steps are needed before or after. All other changes are additive.

### Feat

- **postgres**: make musicbrainz-sql-loader a second refresh owner of the member-of union and vertex degree

### Fix

- **postgres**: grant embedding_pipeline USAGE on schema public
- **postgres**: revoke PUBLIC EXECUTE on SECURITY DEFINER routines

## v0.13.0 (2026-11-09)

### Release notes

Before schema-init, as the schema owner and outside a transaction, run `CREATE UNIQUE INDEX CONCURRENTLY issued_on_pkey_new ON graph.issued_on (release_id, source, medium_id);` (about 1.6 GB of temp space on a full catalog) and verify that `indisvalid` is true. Without it, schema-init builds the key blocking. Then stop the loaders and run schema-init. It swaps the primary key of `graph.issued_on` to `(release_id, source, medium_id)` as a catalog-only change (about 250 ms under ACCESS EXCLUSIVE). It creates the `loader_seen` schema (UNLOGGED, index-free seen lists for discogs artists, labels, masters and releases, and musicbrainz relationships and external_links; the lists registry; start, intact, status, `<list>_stale` and `<list>_shadow` objects; `hash_key`) and `musicbrainz.external_link_key`, and starts each list once. A rerun is a no-op. Rollback is the same key swap in the old order. Loaders pick the lists up on restart: shadow mode by default, and seen mode only after operator approval of a matching shadow run. All other changes are additive.

### Feat

- **postgres**: add reload seen lists for the loaders' stale-row purge

### Fix

- **postgres**: key graph.issued_on on (release_id, source, medium_id)

## v0.12.0 (2026-11-08)

### Release notes

Schema-init adds five columns to `public.release_search` (`genres`, `year`, `country`, `media_families`, `media_mediums`); each `ADD COLUMN` takes milliseconds. It recreates the capture triggers on `public.releases` (a few milliseconds of SHARE ROW EXCLUSIVE lock) and adds `public.master_search`, with capture triggers on `public.masters` (lock held for 25 ms or less). It pins `n_distinct` on `graph.credited_on.release_id` (-0.145) and `graph.track_credited_on.release_id` (-0.074); this is catalog-only. On a populated identity ledger whose `work_summary_day` is empty or missing, it requests one ledger rebuild. After schema-init, as the schema owner and outside a transaction, run `ANALYZE graph.credited_on;`, `ANALYZE graph.track_credited_on;`, `SELECT identity_ledger_refresh();` (a full rebuild, about 6 minutes), `CALL public.master_search_backfill();` (about 1 minute), then `SELECT * FROM public.master_search_drift();` must return `(0,0,0)`. Then run `CALL public.release_search_backfill();` (about 10 minutes; it rewrites every `release_search` row, so run `VACUUM public.release_search;` afterwards), then `SELECT * FROM public.release_search_drift();` must return `(0,0,0)`. If a drift check hits `/dev/shm` limits, run `SET max_parallel_workers_per_gather = 0;` first. catalog-api reads the new columns and `master_search` only after both drift checks pass. All changes are additive.

### Feat

- **postgres**: carry search facet and filter attributes in release_search
- **postgres**: store the master title vector and year in a side table

### Fix

- **postgres**: pin graph.track_credited_on release_id n_distinct as a row fraction
- **postgres**: request a ledger rebuild when an upgrade leaves a derived table missing or unfilled
- **postgres**: pin graph.credited_on release_id n_distinct as a row fraction

### Refactor

- **postgres**: generate the release search side table from a declaration

## v0.11.0 (2026-11-07)

### Release notes

Adds `public.release_search` (`title_tsv`, with GIN index `idx_release_search_title_tsv`), kept current by triggers on `public.releases`. Schema-init creates it under a SHARE ROW EXCLUSIVE lock held for a few milliseconds. After schema-init, run `CALL public.release_search_backfill();` once as the schema owner, outside a transaction, in a quiet window; then `SELECT * FROM public.release_search_drift();` must return `(0,0,0)` before catalog-api reads `release_search`. Also adds the per-day per-work identity ledger rollup table, and creates `pg_stat_statements` only when the server preloads it and the role is a superuser; otherwise it logs a skip. All changes are additive.

### Feat

- **postgres**: store the release title search vector in a side table
- **schema**: create pg_stat_statements in groovemap when the server preloads it
- **postgres**: add a per-day per-work rollup of the identity ledger events

### Fix

- **postgres**: run the release search backfill's SQL with a pinned search_path

## v0.10.0 (2026-11-07)

### Release notes

Adds `insights.label_longevity.is_placeholder` (boolean, default false), additive and safe for older writers. Deploy before analytics-engine v0.7.0, which writes it.

### Feat

- **schema**: add insights.label_longevity.is_placeholder

## v0.9.0 (2026-11-06)

### Release notes

Breaking: `relationships_natural_key` is dropped, and `relationships_key` (hash) is the only key. Apply this before MusicBrainz is enabled, and only with musicbrainz-sql-loader v0.6.0 or later as the writer: an older writer's upserts fail. The drop is guarded and instant on an empty table.

### BREAKING CHANGE

- an ON CONFLICT (source_mbid, target_mbid, source_entity_type,
target_entity_type, relationship_type, begin_date, end_date, attributes)
target on musicbrainz.relationships fails with "there is no unique or
exclusion constraint matching the ON CONFLICT specification". Deploy
musicbrainz-sql-loader v0.6.0 or later first.

### Feat

- **postgres**: retire the MusicBrainz relationships natural-key constraint

### Fix

- **postgres**: guard the natural-key drop with IF EXISTS

## v0.8.0 (2026-11-06)

### Release notes

Deploy this before discogs-sql-loader and musicbrainz-sql-loader: both write `loader_extraction_latch.purge_vetoed`, and check-images pairs the Discogs loader with this release. `data_completeness.completeness_pct` is nullable, and `bootstrap_fill` applies the Person name padding rule.

### Feat

- **insights**: make data_completeness.completeness_pct nullable
- **postgres**: record vetoed purges durably on the extraction latch

### Fix

- **graph**: apply the Person name padding rule in bootstrap_fill

## v0.7.0 (2026-11-05)

### Deploy order with catalog-api

This release goes to production at the reset, on a fresh database. Documented orders for the changes it carries:

1. `catalog-api` first: the release that drops the `relkind = 'm'` filter from its two Identity Ledger freshness statements and also requires the state row. The ledger tables were materialized views through v0.6.3 and are plain tables now.
2. This schema, applied by the initializer. Every change is additive or guarded, and nothing else reads the new columns.
3. `catalog-api`'s stream carrying `label_ids` and `artist_ids`, then `analytics-engine`'s `COPY` listing both columns, then one complete rarity run.
4. The route that reads `label_ids` and `artist_ids` last. Before that run finishes, those lookups return empty groups.

### Feat

- **musicbrainz**: add a hash key beside the relationships natural key
- **musicbrainz**: key relationships on a hash instead of the eight-column constraint
- **postgres**: add label and artist ids to insights.release_rarity
- **postgres**: maintain the Identity Ledger per item instead of refreshing views

### Fix

- **postgres**: decide whether a statement is a no-op right before sending it
- **postgres**: set the schema init lock timeout with a bound parameter
- **postgres**: bound schema init's lock waits and skip no-op index and column statements
- **postgres**: order the rarity tier index release_id ascending, as the route does
- **postgres**: write an edition's rows under the snapshot that resolved its members
- **postgres**: guard the refresh's temporary table drops
- **postgres**: spell the ledger's guarded blocks as the schema's idempotence check reads them

### Perf

- **musicbrainz**: retire the redundant relationships source_mbid index
- **graph**: compute first_year set-based and index the move ledger's item keys
- **postgres**: index the rarity tier keyset and observations.owned_copy_id

## v0.6.3 (2026-11-04)

### Fix

- **graph**: key credits on one hash and drop their person hash indexes

## v0.6.2 (2026-11-04)

### Fix

- **graph**: make credit_role_category cheap per row

## v0.6.1 (2026-11-04)

### Fix

- **graph**: key free-text relations through a fixed-size hash

## v0.6.0 (2026-10-30)

### Feat

- **schema-init**: add pre-provisioned mode with verify-only checks

### Fix

- **deps**: upgrade msgpack past CVE-2026-114613

## v0.5.0 (2026-10-27)

### Feat

- **neo4j**: index per-category Person credit counts
- **postgres**: declare the Identity Ledger materialized views and identity_ledger_refresh()
- **postgres**: add public.identity_link_events
- **postgres**: record the extraction source on extraction_history
- **postgres**: retire the queue_metrics and service_health_metrics tables
- **postgres**: add insights.style_cotags
- **postgres**: add insights.style_landmark_masters
- **postgres**: add insights.genre_year_counts
- **postgres**: add style-lifecycle and atlas-layout insights tables
- **postgres**: index musicbrainz.releases on release_group_mbid
- **schema**: compact similar artists into release-keyed arrays
- **postgres**: add artist_similar_artists and artist_embedding_releases
- **graph**: add track-level credits and track performer relations
- **embeddings**: serve artist kNN via per-model_version partial HNSW indexes

### Fix

- **activity**: enforce event idempotency across partitions
- **graph**: publish collected and wants release_id as text
- **contracts**: correct stale table counts and key-column types in the persistence contract
- **deps**: upgrade filelock to 4.2.1 past CVE-2026-112940
- **deps**: upgrade certifi and opentelemetry past PYSEC-2026-4320 and CVE-2026-114603
- **ci**: adopt verified signed coverage workflow
- **deps**: update urllib3 lock to 2.8.0
- **graph**: unwrap tracklist's raw xmltodict shape and key tracks by ordinal
- **graph**: re-declare graph.catalog when its definition changed (0.4.1) (#9)

### Refactor

- **postgres**: move genre nodes out of style_atlas_layout into genre_atlas_sectors
- **postgres**: remove SQL PGQ activation

## v0.4.1 (2026-09-25)

### Fix

- **graph**: re-declare graph.catalog when its definition changed

## v0.4.0 (2026-09-25)

### Feat

- **graph**: publish gm_item_id on the four MusicBrainz vertices
- **identity**: add catalog item supersessions, move ledger, and resolution
- **postgres**: add the artist HNSW index and its build procedure
- **postgres**: add pgvector extension, artist embeddings, and pipeline role
- **pg19**: build pgvector onto the digest-pinned PG19 beta test image
- **loader**: declare durable derived-refresh job state
- **graph**: add bounded explore traversal
- **loader-latch**: add discogs_loader_extraction_latch table
- **graph**: add graph.find_shortest_path as a vertex-at-a-time search
- **graph**: add the per-vertex degree that orders frontier expansion
- **musicbrainz**: add updated_at to relationships and external_links
- **graph**: materialize the MEMBER_OF union across both provenances
- **spike**: provision the cloud mode on IBM Cloud with Terraform
- **spike**: add the measurement harness, local and cloud
- **spike**: expand one vertex at a time and stop at first touch
- **graph**: ship a bootstrap fill of every loader-owned relation
- **graph**: replace the phase 0 graph views with loader-written tables
- **postgres**: declare the catalog property graph behind a PostgreSQL 19 gate
- **ci**: add an advisory PostgreSQL 19 beta integration tier
- **postgres**: add person, company, and media graph relations
- **postgres**: add the graph schema of vertex and edge views
- **neo4j**: add Company constraint and Release.country index
- **postgres**: add GIN indexes on identifiers and companies blocks

### Fix

- **postgres**: add a rebuild mode and validate maintenance_work_mem
- **postgres**: gate vector extension creation on superuser, not just availability
- **graph**: align counters with normalized imports
- **tests**: remove integration container volumes
- **loader-latch**: rename to loader_extraction_latch, add loader discriminator
- **spike**: generate every table instead of merging reports by hand
- **spike**: name the borrowed harness by branch, not by repository
- **graph**: stop label_stats.release_count fanning out over its joins
- **graph**: carry the counters as properties of the labels Neo4j carries them on
- **spike**: stop the Neo4j harness overwriting the PostgreSQL timings
- **postgres**: skip the id widening when a view already reads the column
- **postgres**: rename user_account view to app_user
- **postgres**: gate the MusicBrainz id widening on the column type

### Docs

- Document `graph.find_shortest_path` and `graph.explore_traversal`, including their caps,
  shared temporary seen-set design, the mandatory Explore row limit, and the owner's decision
  to retain shortest-path parity through depth 10 despite the measured cost beyond depth 4.
- Record both procedural functions and the loader ownership of
  `graph.refresh_artist_member_of()` and `graph.refresh_vertex_degree()` in the additive
  `groovemap.persistence` v1 contract metadata.
- Document the graph schema's edge model, relation ownership, and the bootstrap fill in
  `docs/architecture.md`, `docs/runtime-configuration.md`, and the README, and complete the
  `groovemap.persistence` v1 contract metadata to match.
- **loader-latch**: correct the `extraction_latch` contract's `design_decision`, the
  `loader_extraction_latch` DDL comment, the schema test docstring, `contracts/README.md`,
  and `docs/architecture.md`, which still described `discogs-sql-loader` probing a two-name
  `LATCH_CANDIDATES` list and honouring the `loader` discriminator "when present." The
  loader now probes only `public.loader_extraction_latch`, requires `loader` via
  `REQUIRED_COLUMNS`, scopes every statement to `loader = 'discogs'`, and verifies via
  `pg_constraint` a PRIMARY KEY or UNIQUE constraint over exactly `(loader, version)` (a
  bare unique index is declined by design); `musicbrainz-sql-loader` will write
  `loader = 'musicbrainz'` rows into the same relation when it adopts it.

## v0.3.0 (2026-09-14)

### Feat

- add the insights.activity_summary table
- add the partitioned activity schema with immutability and consent
- add native identity tables and provider aliases
- add gm_id range indexes to the Neo4j catalog labels
- **telemetry**: trace store initialization and sample event-loop lag

### Fix

- **telemetry**: keep exception payloads off the schema_init spans
- **ci**: accept commitizen's no-eligible-commits bump-preview state
- **deps**: bump python to 3.14.7-slim and dockerfile frontend to 1.27 (#1)

### Refactor

- **automation**: normalize recipe dependency graph
- **schema**: centralize statement execution

## v0.2.0 (2026-09-04)

### Feat

- **postgres**: add media JSONB columns, GIN indexes, and rarity columns
- **neo4j**: add Medium and MediaFamily constraints and media indexes
- **telemetry**: adopt common.telemetry and record schema-init metrics

### Fix

- **ci**: use public python libraries
- **release**: record v0.1.2 verification

## v0.1.2 (2026-08-31)

### Fixed

- Republish the unchanged initializer after the organization release-action
  allowlist prevented the v0.1.1 workflow from starting.

## v0.1.1 (2026-08-31)

### Fixed

- Accept the explicit no-new-commits result when validating an already-released
  revision in CI.
- Accept the explicit pre-tag release gap while version metadata is ahead of
  the latest immutable tag.

## v0.1.0 (2026-08-31)

### Added

- Extract the Neo4j and PostgreSQL compatibility authority into a dedicated
  GrooveMap package.
- Restore the runnable one-shot database initializer and its container image.
- Validate package, image, release, provenance, and source-boundary contracts.
