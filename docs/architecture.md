# Initializer architecture

`database-schema` owns the executable Neo4j and PostgreSQL definitions, their compatibility
contract, and the one-shot initializer image. Deployment owns credentials, service ordering,
resource policy, and the released image digest. Schema implementation files do not move into
deployment.

```mermaid
flowchart LR
    DI[discogs-ingestion] -->|owns| DE[Discogs event contract]
    MI[musicbrainz-ingestion] -->|owns| ME[MusicBrainz event contract]
    DS[database-schema] -->|owns| PC[Persistence contract and initializer image]
    RT[python-libraries / groovemap-runtime] -->|owns| CL[Database driver and pool implementations]
    API[catalog-api] -->|owns| AC[Consumer API contract]
    DEP[deployment] -->|owns| OP[Credentials, configuration, ordering, image digest]
    PC -->|declares| PG[(PostgreSQL schema)]
    PC -->|declares| N[(Neo4j schema)]
    PG -->|projects| GV[graph schema: relational tables and views]
    PC -. uses .-> CL
    OP -. runs .-> PC
```

The source-specific ingestion repositories own their event shapes. This repository owns only
the persistence definitions and compatibility metadata; it does not own producer payloads,
consumer API shape, credentials, or rollout orchestration. The former combined
`catalog-ingestion` repository is retired and is not an active owner.

## Execution flow

```mermaid
flowchart TD
    E[database-schema entrypoint] --> P[Parse PostgreSQL endpoint]
    P --> D{Target database exists?}
    D -->|no| C[Create database through postgres admin database]
    D -->|yes| R[Database ready]
    C --> R
    R --> F[Run schema families concurrently]
    F --> PG[Apply PostgreSQL tables and indexes]
    F --> N[Verify Neo4j and apply constraints and indexes]
    PG --> GV[Apply graph tables, views, and functions]
    GV --> DC[Compare declared columns with the catalog, record the version]
    DC --> G{Both succeeded?}
    N --> G
    G -->|yes| Z[Exit 0]
    G -->|no| X[Exit 1]
    Z --> S[Deployment may start dependent services]
```

The PostgreSQL administrative connection has a bounded connection timeout. Each schema
statement is idempotent, and a partial statement failure is still fatal to the initializer.
The Neo4j path verifies connectivity before applying definitions. Both clients are closed on
success or failure.

## Health and failure contract

The image intentionally has no listening port or Docker health check. Its process exit status
is the health contract: zero means the target database exists, both schema families were
applied, and every declared PostgreSQL column matches the catalog; any administrative connection,
connectivity, or schema failure, or a column that differs, returns nonzero.
Deployment may retry or stop the rollout, but it must not reinterpret a failed initializer as
healthy.

The image runs as numeric user and group `1000:1000`, writes its file log under `/logs` (optional outside the
container), and is named `ghcr.io/groovemap-music/database-schema` when released.

### Initializers started together

Several initializers may run at once against one database: a restart loop, two replicas, or a
manual run during a deploy. Every one of them exits 0 and the schema they leave is the one a single
run builds. Until gm-database-schema-pngu that was not so. `IF NOT EXISTS` does not cover two
sessions creating the same object at the same moment: both see it missing, both create it, and the
loser fails on a catalog unique index. Three processes started together against a missing database
left two exiting 1 at `Failed to ensure PostgreSQL database exists`. Against an empty database all
three exited 1 with 230-254 failed statements each (`pg_type_typname_nsp_index`,
`pg_class_relname_nsp_index`, `pg_proc_proname_args_nsp_index`, `tuple concurrently updated`,
`trigger ... already exists`).

- **The database.** A `CREATE DATABASE` that loses the race to another initializer counts as
  success once `pg_database` shows the database. PostgreSQL 19 reports the loss as a
  `UniqueViolation` on `pg_database_datname_index` (23505) when both creations are in flight, and as
  `DuplicateDatabase` (42P04) when the other one committed first. Any other error still fails.
- **The PostgreSQL apply.** `create_postgres_schema` holds one session advisory lock for its whole
  run, `pg_advisory_lock(hashtextextended('groovemap:schema-init', 0))`, taken before the
  retired-table row counts and released after the last statement. A second initializer logs
  `another initializer is applying the schema to this database`, waits for the first, and then
  applies against a finished schema, which skips every index and column and creates nothing. The
  lock is scoped to the database and queues only other initializers, never a reader or writer of a
  table. The wait is bounded by its own `lock_timeout`, 15 minutes
  (`SCHEMA_INIT_APPLY_LOCK_WAIT_MS`), separate from the 2 s per-statement timeout below. An
  initializer that cannot get the lock in that time applies nothing, counts every statement as
  failed and exits 1. The lock is a session lock, so the init needs a direct or session-mode pooled
  connection, as its session `lock_timeout` already did. A transaction-mode pooler would release it
  between statements.
- **The Neo4j apply.** Neo4j has no advisory lock. A statement that fails with
  `EquivalentSchemaRuleAlreadyExists` means another initializer has just created that exact rule,
  with the same name and definition, so it counts as applied. A rule with the same name and a different
  definition reports a different code and still fails. A transient error, such as the
  `DeadlockDetected` two schema transactions on one label produce, is retried up to 5 times
  (`SCHEMA_INIT_TRANSIENT_ATTEMPTS`) with a growing pause.

`tests/integration/test_concurrent_initializers.py` starts three real initializer processes at once
against a missing database, an empty database, and an empty Neo4j schema. It requires every process
to exit 0 with 0 failed statements, and the PostgreSQL catalog to match one built by a single,
uncontended run. On the code before this change it reproduces the failures above.

### Declared columns and the applied version

Every PostgreSQL statement is idempotent: `CREATE TABLE IF NOT EXISTS` and `ADD COLUMN IF NOT
EXISTS` skip an object that exists, whatever shape it has now. Until gm-database-schema-b7rw a
rerun therefore left a hand-altered column as it was and still exited 0. The ship-readiness judge
made `users.hashed_password` nullable, retyped `users.email` to `text`, dropped
`artists.updated_at`'s default and dropped `extraction_history_source_check`. The rerun reported
`495 succeeded, 0 failed`. The check constraint came back, because its statement probes for it,
but the other three stayed wrong. Nor did the database record which package had applied it.

- **The comparison.** After the last statement, still under the schema-init lock, the init reads
  `pg_attribute` once for the schemas the declaration names and compares every declared column's
  type (`format_type`), nullability and default (including identity and generated columns). Each
  difference is logged as `Schema drift: <schema>.<table>.<column>: ...` and counts as a failure,
  so the init exits 1. It changes nothing: retyping a column or adding `NOT NULL` to a loaded table
  is a migration that needs a decision, not something a one-shot init should do unattended. Restore
  the column, or apply the migration that should have run, and rerun. The read takes no table lock.
- **What is declared.** `src/groovemap_schema/declared_columns.json` is the catalog a clean apply
  builds: every table (not view) in the schemas this repository owns, excluding partitions and
  extension-owned tables. Types and defaults are rendered with `search_path` set to
  `pg_catalog, public`, so they compare the same whatever search path the connecting role has. It
  is generated from a real engine rather than parsed from the SQL, because a column's final shape
  is the sum of every statement that touches it. After a schema change, regenerate it:

      UPDATE_DECLARED_COLUMNS=1 INTEGRATION_TESTS=tests/integration/test_declared_columns.py just test-integration

  `tests/integration/test_declared_columns.py` requires a fresh apply to build exactly these tables
  and columns, so the snapshot cannot drift from the statements. `tests/test_declared_columns.py`
  also fails, in `just check`, when a statement creates a table the snapshot does not name.
  `public.artist_embeddings` is marked `requires_extension: vector`: missing is expected while
  pgvector is not installed. An engine without pgvector keeps the snapshot's existing entry when it
  regenerates.
- **What is not drift.** A column the declaration does not name is logged as a warning and fails
  nothing: a newer schema version or another owner may have added it, and additive changes are
  compatible. A table the declaration does not name is not read at all.
- **The applied version.** A clean apply writes one row to `public.database_schema_version`:
  `package_version` (the last package to complete an apply), `newest_package_version` (the newest
  one ever to have) and `applied_at`. Nothing is written when any statement failed or any column
  differs, so the row always names a package whose schema the database fully carries.
- **Rollback.** When `newest_package_version` is newer than the running package, as after an image
  rollback, the init cannot judge a column a newer version changed (a widened type, say), and it
  must not block the rollback. It logs each difference as a warning, exits 0, and updates
  `package_version` while keeping `newest_package_version`. A deliberate schema rollback that
  undoes a newer version's changes should delete the row, or set `newest_package_version` to the
  version it restored, so the older package's comparison is strict again. Versions compare by their
  numeric release segment; one that has none is never treated as newer.

`tests/integration/test_declared_columns.py` replays the judge's alterations. The rerun fails with
exactly the three column differences, restores the check constraint, and leaves the version row
untouched. Once the columns are restored by hand it succeeds again.

## Integration tiers

The real-engine proof runs through one script, `scripts/test-integration.sh`. The script
takes its engine images from `POSTGRES_INTEGRATION_IMAGE` and `NEO4J_INTEGRATION_IMAGE`; the
PostgreSQL default is the local image the recipe builds, and the Neo4j default is a
digest-pinned reference. It applies the production initializers twice,
compares the PostgreSQL and Neo4j catalogs across the two passes, asserts that the native
identity tables carry an engine `uuidv7()` default, and proves sentinel rows survive the
second pass.

| Tier | Recipe | PostgreSQL engine | CI status |
| --- | --- | --- | --- |
| Required | `just test-integration` | `postgres:19-alpine` (PostgreSQL 19.0), digest-pinned, with pgvector 0.8.7 built on locally | Blocks merge |

There is one tier and it is the gate: the shared reusable workflow executes it as
`integration-command`. The recipe builds
[`scripts/postgres-pgvector.Dockerfile`](../scripts/postgres-pgvector.Dockerfile) onto the
digest-pinned official image and runs the script against that local, never-published image.
Because the engine has pgvector, the
[ADR 0013](https://github.com/groovemap-music/design/blob/main/docs/adr/0013-pgvector-catalog-embeddings.md)
scenarios (the `artist_embeddings` table, its grants, and the HNSW builds) run on every change.
`test_the_integration_engine_is_postgresql_19_with_pgvector` fails the suite on an engine
without a released PostgreSQL 19 and pgvector, so those scenarios cannot skip unnoticed.

GrooveMap runs the
[`groovemap-music/postgres`](https://github.com/groovemap-music/postgres) v19.0.0 release,
which is this same base digest with pgvector built from the same tag and commit. The tier does
not pull it because that release is published for `linux/amd64` only. On an arm64 workstation
it runs under emulation, where the suite does not finish within its per-test timeout: the
identity ledger test that races refreshes against writers took 9.7 s on a native arm64
PostgreSQL 19.0 and exceeded the 60 s limit on the emulated release (measured 2026-11-30,
Colima without Rosetta). Building from the same sources runs natively on both architectures.
The cost is that the tier needs the Alpine package index and the pgvector repository to be
reachable, and that the binary it tests is built from production's sources without being
production's binary. CI is `linux/amd64` and could run the release natively, but it builds this
image too, so that CI and workstations test one engine: nothing in this repository runs the
released image.

The suite builds the artist embeddings HNSW index (`build_artist_embeddings_index` in
[`postgres.py`](../src/groovemap_schema/postgres.py)) over a small synthetic fixture, and a
parallel HNSW build needs `/dev/shm` at least as large as the `maintenance_work_mem` it runs
with. The script therefore gives the PostgreSQL container 256 MB of shared memory
(`POSTGRES_INTEGRATION_SHM_SIZE`) instead of Docker's 64 MB default, which covers the modest,
test-only `maintenance_work_mem` that build passes (never the ~2 GB the "Building the artist
HNSW index" procedure below documents for production).

No real engine in this tier runs without pgvector or on PostgreSQL 18. The initializer still
supports both: PostgreSQL 18 remains the minimum, and a server without pgvector skips the
vector table and its index. The unit tests cover that gate.

### Running the Neo4j half alone

`just test-integration` needs the network twice: `docker run` downloads the pinned Neo4j image
when it is absent, and the pgvector build reaches the Alpine package index (`apk add`) and GitHub
(`git clone`) unless Docker's build cache already holds that step. A machine that already holds
the pinned Neo4j image can still prove the Neo4j half with `just test-integration-neo4j`. The recipe runs the same script with
`INTEGRATION_STORES=neo4j` and `INTEGRATION_PULL=never`, so it:

- starts only the Neo4j container, from the digest-pinned image, and refuses to start if that
  image is absent instead of downloading it;
- builds nothing and starts no PostgreSQL. The PostgreSQL connection points at
  `postgres-not-started.invalid`, which never resolves, so a test that needs PostgreSQL fails
  instead of reaching a server that happens to listen on the machine;
- runs only the tests marked `neo4j_only`. They apply the Neo4j initializer twice and check that
  each declared constraint and index exists with its declared kind, label and property, comes
  online and survives the second pass unchanged. They also check that data written between the
  two passes survives, and that each uniqueness constraint refuses a duplicate.

The full tier runs the `neo4j_only` tests too. The recipe is not the merge gate: the PostgreSQL
and pgvector scenarios, including `artist_embeddings` and the HNSW builds, run only in
`just test-integration`, so a change still needs that tier to pass where the network is reachable.

### Upgrade note: the move to PostgreSQL 19 GA

PostgreSQL 19 reached general availability, which was the exit condition of the advisory beta
tier. The two earlier tiers, a required one on `postgres:18-alpine` and an advisory
`test-integration-pg19` one on `postgres:19beta3-alpine` with pgvector built locally, are now
the single required tier above. The `postgres-19-beta` CI job and the `test-integration-pg19`
recipe are gone, and the test-only pgvector Dockerfile moved from the beta base and pgvector
0.8.6 to the released base and pgvector 0.8.7.

This changes what the repository tests, not the schema: no database statement or persistence
contract changed. Which engine a server runs belongs to
[groovemap-music/deployment](https://github.com/groovemap-music/deployment). SQL/PGQ stays
removed (see [the removal note](sql-pgq-removal.md)): nothing declares a property graph or
queries one on PostgreSQL 19.

To move the engine pin, change the base digest in the `Justfile` and the Dockerfile (and, for a
pgvector release, its tag and commit) together with the guards in
[`scripts/check-repository.py`](../scripts/check-repository.py) and
`tests/test_container_contract.py`, and run the tier. A new PostgreSQL major or pgvector
version also changes the engine assertion in the integration suite. Keep the pins in step with
the `groovemap-music/postgres` release GrooveMap runs.

## Neo4j media schema

[ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md)
introduces a canonical media taxonomy, with the canonical block shape defined by
[`taxonomy/media/v1/media-block.schema.json`](https://github.com/groovemap-music/design/blob/main/taxonomy/media/v1/media-block.schema.json)
in the design repository. Neo4j gains two supporting node types alongside the existing
Artist, Label, Master, Release, Genre, Style, User, and Person nodes:

- `Medium` — one canonical medium (for example `vinyl_lp`), unique on `id`, with `family` and
  `label` properties.
- `MediaFamily` — one of the closed set of media families (for example `vinyl`), unique on
  `name`.

Two relationships connect them into the existing graph:

- `(:Medium)-[:IN_FAMILY]->(:MediaFamily)` — the medium's family.
- `(:Release)-[:ISSUED_ON {qty, source}]->(:Medium)` — the media a release was issued on.
  `qty` is the unit count for that medium on that release (Discogs `qty`, or `1` per
  MusicBrainz medium); `source` names the producer that asserted the edge (`discogs` or
  `musicbrainz`), so a release known to both catalogs can carry both catalogs' media and the
  API can reconcile disagreements between them.

`Release` also carries a `media_families` list property — the sorted, unique family names
present on that release — so consumers can filter by family without traversing `ISSUED_ON`
edges. See `SCHEMA_STATEMENTS` in `src/groovemap_schema/neo4j.py` for the backing
constraints and index.

The complete executable inventory is `SCHEMA_STATEMENTS` in
[`src/groovemap_schema/neo4j.py`](../src/groovemap_schema/neo4j.py). It currently declares
unique constraints for `Artist.id`, `Label.id`, `Master.id`, `Release.id`, `Genre.name`,
`Style.name`, `Medium.id`, `MediaFamily.name`, `User.id`, `Person.name`, and `Company.id`.
Constraint-backed properties deliberately have no duplicate range index. Additional range
indexes cover native `gm_id` identifiers, ingestion hashes, selected names and years,
`Release.media_families`, `Release.country`, genre/style first years, `Person.credit_count` and the per-category `Person.credit_count_<category>` counts (below),
and MusicBrainz identifiers; six full-text indexes cover artist,
release, label, genre, style, and person text search. These are schema declarations, not node
or relationship creation: the source-specific producers populate the graph.

### Person credit counts

`Person.credit_count_<category>` is the number of distinct releases the person is
`CREDITED_ON` with that category, and `Person.credit_count` is the distinct-release total
across all categories. The Discogs graph enricher writes them; the catalog-api role
leaderboard reads them. One `IF NOT EXISTS` range index covers each:
`person_credit_count` (`credit_count`), `person_credit_count_production`,
`person_credit_count_engineering`, `person_credit_count_mastering`,
`person_credit_count_session`, `person_credit_count_design`,
`person_credit_count_management`, and `person_credit_count_other`. The category list is
imported from `common.credit_roles.ALL_CATEGORIES` in the pinned `groovemap-runtime`
(python-libraries), not copied, so the index set follows the shared vocabulary. Adding a
category upstream adds its index here on the next runtime pin bump. The indexes are
additive within persistence contract v1.

## Neo4j identity projection

[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
introduces GrooveMap-minted native identity in PostgreSQL (see Identity below). Neo4j's
share of that is four range indexes — `artist_gm_id`, `label_gm_id`, `master_gm_id`, and
`release_gm_id` — on a `gm_id` property on `Artist`, `Label`, `Master`, and `Release`. Nodes
keep their existing provider `id` and its unique constraint; `gm_id` carries no constraint of
its own because the property is additive and null until a projection job backfills it from
`provider_aliases`, and a uniqueness constraint cannot be declared over a property most nodes
don't yet have. See `SCHEMA_STATEMENTS` in `src/groovemap_schema/neo4j.py` for the four
statements.

## Identity

[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
adds GrooveMap-minted UUIDv7 identity for five entities in PostgreSQL, so every catalog row
and physical copy has an id that does not depend on any one provider staying alive or
consistent. Six new tables carry this, declared in `_USER_TABLES` in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py) after `users`,
`user_collections`, and `user_wantlists` because they reference those tables:

- `catalog_items` — one row per native entity (`release`, `master`, `artist`, or `label`);
  the id every other identity table and the additive `gm_item_id` columns point at.
- `artifacts` — an edition of a catalog item, optionally attributed to the user who first
  captured it.
- `owned_copies` — the physical copy a user holds. It exists because a user says it does, not
  because a provider listed it, and its optional `collection_row_id` back-link to
  `user_collections` is set to `NULL` on delete rather than cascading, so the copy survives a
  collection resync.
- `collection_snapshots` — a point-in-time content hash and copy-id list for a user's
  collection, for detecting drift between syncs.
- `observations` — user-captured evidence about a copy or an edition (a matrix inscription, a
  grading, a purchase price); a check constraint requires at least one of `owned_copy_id` or
  `artifact_id` to be set.
- `provider_aliases` — maps every external namespace (Discogs, MusicBrainz, Wikidata,
  barcodes, catalogue numbers, ISRCs, matrix inscriptions, …) onto a native id, with a
  validity interval so a provider merge or split is a new row rather than an in-place
  rewrite.

`provider_aliases` carries the lookup-or-create key: a unique index on
`(provider, entity_kind, external_id)` scoped to `WHERE valid_to IS NULL`. Because the
uniqueness holds only over the currently valid row rather than the whole table, any number of
concurrent writers can run the same `SELECT` / `INSERT ... ON CONFLICT DO NOTHING` / re-`SELECT`
sequence against the same external id and converge on one native id, instead of racing to
insert two aliases for the same provider entity.

Every provider-keyed table also gains an additive, nullable `gm_item_id UUID` column pointing
at `catalog_items`, each with a plain index: the four Discogs entity tables (`artists`,
`labels`, `masters`, `releases`, added in `_entity_schema_statements()`), the four
`musicbrainz.*` entity tables (`artists`, `labels`, `releases`, `release_groups`, indexed by
`idx_mb_artists_gm_item_id`, `idx_mb_labels_gm_item_id`, `idx_mb_releases_gm_item_id`, and
`idx_mb_release_groups_gm_item_id`), and `user_collections` and `user_wantlists`. Discogs
`data_id`/`release_id` and the `musicbrainz.*` `mbid` columns remain each table's primary key;
`gm_item_id` is a pointer into the native identity graph, not a replacement key.
`user_collections` also gains an additive, nullable `owned_copy_id UUID` column (indexed by
`idx_user_collections_owned_copy_id`), the native counterpart to the provider `instance_id`
that will eventually identify the physical copy. Both `release_id`/`instance_id` and the
Discogs/MusicBrainz primary keys stay authoritative until a future contraction decision
retires them.

### Discogs dump version

The four Discogs entity tables (`artists`, `labels`, `masters`, `releases`) carry an additive,
nullable `dump_version TEXT` column: the version of the dump a row was last written from, as the
producer stamps it on every record. `discogs-sql-loader` guards each upsert with it, so a late event
from an older dump cannot overwrite a newer row. There is no default and no backfill, so a row
written before the column reads NULL (version unknown). This repository declares the column only;
apply the schema before deploying a loader that names it.

### Superseded catalog items

ADR 0009's
[2026-09-25 amendment](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md#2026-09-25-superseded-catalog-items-and-native-id-merge)
decides what happens when two native catalog items turn out to be one, through an ADR 0014
edition promotion or catalog re-attachment. The superseded item keeps its `catalog_items`
row; this repository declares the shape and `catalog-api` writes every row, inside the ADR
0014 transaction that moves the aliases:

- `catalog_item_supersessions` — `superseded_id` → `survivor_id` (both foreign keys to
  `catalog_items`), a `cause` checked against the closed set `edition_promotion` and
  `catalog_reattachment`, a `decision_ref` naming the matching decision or `admin_audit_log`
  entry that authorized it (a bare UUID, not a foreign key), a `valid_from`/`valid_to`
  interval, and `via_id`. A partial unique index on `superseded_id WHERE valid_to IS NULL`
  admits at most one current survivor per item. Resolution is always one hop: when B, which
  survives A, is superseded into C, the writer closes A → B and opens A → C with `via_id`
  naming the B → C row, so reverting B → C can close exactly the rows it compressed and
  re-open their predecessors.
- `catalog_item_moves` — the ledger of asserted references a merge re-pointed:
  `supersession_id`, `table_name` (`artifacts` or `owned_copies`), `row_id`, `from_item_id`,
  `to_item_id`, the owning `user_id`, and `moved_at`, unique per `(supersession_id,
  table_name, row_id)`. A revert moves back only the ledgered rows that still point at
  `to_item_id`. The ledger is personal data: erasure deletes a user's rows by `user_id` (and
  deleting the `users` row cascades), and export includes them.
- `public.resolve_catalog_item(native_id uuid)` — the published resolution: the current
  survivor, or the id itself when it is not superseded. It is a function rather than a view
  because it must answer for any native id, including ids with no `catalog_items` row, such as
  an `activity.impressions.item_id` or an outcome recorded verbatim.
- `graph.catalog_item` excludes currently superseded items, so the vertex never exposes a
  tombstone.

`artifacts.item_id` and `owned_copies.item_id` are indexed (`idx_artifacts_item_id`,
`idx_owned_copies_item_id`), because the merge re-point and `catalog-api`'s dependents guard
both walk from an item to its dependents.

`identity_link_events` is the Identity Ledger's dated link history: one row per change of a
MusicBrainz row's Discogs link. `provider_aliases` and `catalog_item_supersessions` stamp
`now()` at write time, so neither can say when a link changed. Two writers fill it:
`catalog-api`'s one-time backfill from the MusicBrainz full export and
`musicbrainz-sql-loader`'s live recording at load, and `dated_from`
(`musicbrainz_fullexport` or `groovemap_load`) keeps their provenance apart, because a
backfilled date is a row-id creation bound that belongs to an older, since replaced link for
about 9% of rows. The columns are `provider` (checked to `musicbrainz`), `entity_kind` (the
values `provider_aliases` uses for MusicBrainz rows), the MBID as `external_id`, `event`
(checked to `link_added`, `link_changed`, or `link_removed`), `discogs_id_before` and
`discogs_id_after` (`BIGINT`, the type of the `musicbrainz.*.discogs_*_id` columns), `event_at`,
`dated_from`, `source_ref` (the full-export name or the dump version), `decision_ref` (the
backfill run's `admin_audit_log` id, a bare UUID, NULL for a load row), and `recorded_at`. A
CHECK ties the ids to the event: an added link has no before id and an after id, a removed link
the reverse, and a changed link has both and they differ. The unique key over `(dated_from,
source_ref, provider, entity_kind, external_id, event, event_at)` makes a rerun of the same
backfill or load idempotent. Indexes lead with `(provider, entity_kind, external_id, event_at)`
and `(event_at)`. No user data is stored.

### The precomputed Identity Ledger

`catalog-api`'s Identity Ledger works list and density routes used to compute every release
item's event history on each request: a window function over all of `provider_aliases` joined
to `catalog_items`, and only then the filter. gm-catalog-api-278z measured the default works
list at 71.5 s p95 at 50% scale, against a 2 s budget, and no index helps, because each
statement aggregates the whole history before it filters. Four tables in `public` now hold what
those statements compute, and `catalog-api` reads rows from them instead. They are declared in
`_IDENTITY_LEDGER_STATEMENTS` in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py), after the graph
statements, because the refresh reads `graph.derived_from` as well as `provider_aliases`,
`catalog_items`, `catalog_item_supersessions`, `identity_link_events`, and
`musicbrainz.releases`. Their definitions are `catalog-api`'s route SQL with the filters lifted
out, as its prototype composed them (`_view_statements` in `scripts/ledger_scale.py` at
`catalog-api` `6d744e2`). The integration suite builds that prototype verbatim beside them,
from [`tests/integration/fixtures/identity_ledger_reference.sql`](../tests/integration/fixtures/identity_ledger_reference.sql),
and requires every row to match.

An *edition* is a release-kind item resolved one hop through an open supersession, and a
*work* is a master-kind item resolved the same way.

- `identity_ledger_edition_events (edition_id, at, type, events)` — every non-mint event of a
  release item, counted per edition, instant, and type. The events are aliases opened after
  the mint (the first MusicBrainz one on an item that already holds a Discogs alias is
  `linked_at_ingest`), aliases closed other than by a supersession, both sides of each
  supersession (`reattached`, `promoted`, and `reverted` when it closes), and the
  `identity_link_events` rows of the MusicBrainz releases the item currently holds. An alias
  opened or closed at the instant of a supersession of its item was moved by it and is no
  event. Unique on `(edition_id, at, type)`, and indexed on `(at)` and `(type, at)` for the
  windowed works list.
- `identity_ledger_edition_parents (edition_id, work_id)` — every work parent of every evented
  edition: the Discogs master its current Discogs release aliases name through
  `graph.derived_from`, and the release group its current MusicBrainz release aliases name
  through `musicbrainz.releases`, each through that master's current alias, resolved one hop.
  An edition with two rows disagrees about its work. Unique on `(edition_id, work_id)`, and
  indexed on `(work_id)` for the refresh.
- `identity_ledger_work_summary (work_id, event, evented_editions, repaired_editions,
  first_event, last_event)` — the works list's rows: one per work with `event = 'any'` over
  every event type, and one per work and event type. `repaired_editions` counts editions with a
  `reattached`, `promoted`, or `reverted` event. Unique on `(event, work_id)`, and indexed on
  `(event, last_event DESC, work_id)` for the page and on `(work_id)` for the refresh.
- `identity_ledger_work_summary_day` — **retired** (gm-database-schema-ahg8). It was the works
  list's rollup per UTC day, for windows of full days. catalog-api v0.15.2 reads
  `identity_ledger_work_events` (below) instead, so schema-init runs `DROP TABLE IF EXISTS` on it,
  which takes its two indexes along. A rebuild and a refresh no longer fill it, `identity_ledger_verify()`
  no longer recomputes it, and the rebuild request no longer checks it, so the upgrade requests no
  rebuild. On lux it held 5.2M rows and 796 MB, and its fill was about 50 s of each full rebuild.
- `identity_ledger_work_events (event, work_id, at, prev_at, next_at)` — the works list in a
  `[since, until)` window (gm-database-schema-xq8r). One row per work, event filter, and distinct
  instant at which any of the work's editions has an event of that filter. `event` is `'any'` or
  an event type, the filter set of `identity_ledger_work_summary` (no `'repaired'`). `prev_at` and
  `next_at` are the work's previous and next instant of the same filter, NULL at its first and its
  last. Unique on `(event, work_id, at)`, and indexed on `(event, at DESC, work_id) INCLUDE
  (prev_at, next_at)` for both reads.

  The retired day rollup could not answer a window cheaply: it is keyed per edition, so the window's
  `count(DISTINCT work)` and each work's last event in it group every row in range per work (8.1 s
  on lux, 4.6 s from the raw events, against a 2 s budget). Here each work has exactly one row in a
  window with `prev_at` before it, and exactly one with `next_at` after it:

  - **Total** for filter `F`: `count(*)` over `event = F`, `at >= since`, `at < until`, and
    `prev_at IS NULL OR prev_at < since`. That counts each work once, at its first instant in the
    window.
  - **Page**: the rows with `event = F`, the same range, and `next_at IS NULL OR next_at >= until`,
    `ORDER BY at DESC, work_id`. That is each work's last event in the window, most recent first.

  Both are index-only scans of the one read index; the total reads its range in any order. An
  all-time window is `since = '-infinity'`, `until = 'infinity'`. A page's edition counts come from
  `identity_ledger_edition_events` for that page's works only. The neighbours span a work's whole
  history, so a refresh replaces every row of each dirty work (the set it already rewrites for the
  summaries), deleting through the key with a skip scan over the few filters. The integration
  suite holds the rows to a window function and to a recompute in Python, after a rebuild and
  after a refresh that adds, moves, and removes a work's events, and holds the total and the page
  to a `GROUP BY` over the events for every window over the fixture's instants: inside one day,
  across days, empty, and all time.

  **Measured.** On lux, read-only, the fill's `SELECT` returns 5,183,076 rows (2,469,689 `'any'`)
  in 9.8 s. Locally on PostgreSQL 18 with 2.09M events and 2.44M parents (5.1M rows), a rebuild's
  insert takes 34 s, against 60 s for `work_summary` and 50 s for the since-retired `work_summary_day`. Nearly all of
  it is index maintenance: 4.8 s with no index. A first shape with a separate `(event, at)
  INCLUDE (prev_at)` index for the total took 49 to 53 s and 1,510 MB, against 34 s and 1,073 MB
  for one index. A refresh with 1,000 dirty works adds 60 to 95 ms; with 20,000, 1.8 to 2.0 s, where
  the planner chooses a sequential scan for the delete in either shape (about 1.1 s). On lux that
  is an estimated 30 to 55 s more per full rebuild, about 9 to 16% of the 354 s one takes today.
- `identity_ledger_density (kind, month, type, dated_from, events)` — events per UTC month,
  type, and provenance for each of `release`, `master`, `artist`, and `label`. Unlike the
  edition tables it counts mints, counts a supersession once rather than per side, and counts a
  link change no current alias holds. Unique on `(kind, month, type, dated_from)`.

`identity_ledger_refresh_state` is one row (`singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK
(singleton)`) holding `refreshed_at`, `duration`, and the caller's `source_watermark` (JSONB,
nullable). Only the refresh writes it, and it is empty until the first refresh.

#### Maintained per item

These four relations were materialized views through v0.6.3. `REFRESH` recomputes all history
whether or not anything changed (45 s on lux to produce 4 rows, estimated 3 to 6 minutes at full
size) and `CONCURRENTLY` then diffs every row, so a materialized view cannot cost less than its
history. gm-database-schema-xen5 replaced them with tables of the same names, columns, column
types, and indexes, kept current per item.

1. **Capture.** Statement-level `AFTER` triggers on the six sources append what changed to
   `identity_ledger_changes`, in the writer's own transaction: an item, or a provider key for a
   change that names no item (a `graph.derived_from` row, a `musicbrainz.releases` row, a link
   event, a master alias that may be gone by the refresh). A change and its record commit or roll
   back together, so a transaction that began before a refresh and commits after it is never
   missed, which a timestamp watermark cannot promise, and a deletion is visible. The log has no
   key on purpose: two loaders inserting the same keys in different orders would deadlock on one.
   A statement that changes no row, such as `ON CONFLICT DO NOTHING` on a row already there,
   writes nothing.
2. **Density deltas.** Link and supersession events count in density whoever holds them, so the
   triggers log their signed counts to `identity_ledger_density_changes`, and no per-event state
   is kept. A refresh folds each delta in exactly once.
3. **Per-item state.** Density's old counts cannot be read back from base tables after they
   change, so `identity_ledger_item_mints` and `identity_ledger_item_events` keep each item's mint
   and alias events as last computed. They are the price of this design: one row per item, and
   no consumer reads them.
4. **Refresh.** `public.identity_ledger_refresh(source_watermark jsonb DEFAULT NULL) RETURNS
   timestamptz` drains the log first, so a change committed after the drain stays for the next
   refresh and one committed before it is visible to everything after. The dirty unit is the
   whole item, because `linked_at_ingest` reads the item's `discogs_at`, so a later Discogs alias
   reclassifies an older MusicBrainz event. It then recomputes each dirty item's stored rows, the
   edition that item resolves to, every edition a dirty master reaches backwards through
   `graph.derived_from` and `musicbrainz.releases`, and every work those editions sat under
   before or sit under now. With no change it writes only the state row, whose `refreshed_at` is
   the instant the refresh started, and it returns `refreshed_at`.
5. **Rebuild.** The first refresh, a `TRUNCATE` of a source, a change to an item's id or kind,
   `public.identity_ledger_request_rebuild()`, and a refresh finding more than 10% of the catalog
   dirty (and over 100,000 items) rebuild every table from the base tables instead. The deltas
   are not idempotent, so a rebuild drains them in the one statement that counts link and
   supersession events, which gives both one snapshot.

Everything a refresh writes runs in the caller's one transaction, so a failed refresh leaves
every table, the log, and the state row as they were.

- **Not refreshed yet.** Every table is created empty, so applying the schema to a loaded catalog
  never runs the whole history inline. The state row, not the tables' emptiness, answers
  "refreshed yet?", because a catalog with no events is empty too. Applying the schema again never
  empties a table.
- **Readers never block.** A refresh writes rows, so readers keep the previous rows until it
  commits, the first build and a rebuild included. It takes the advisory lock
  `hashtext('groovemap:identity-ledger-refresh')`, which `catalog-api` already holds around a
  refresh, so refreshes run one at a time.
- **Freshness.** All four tables commit at one instant. A refresh runs `READ COMMITTED`, so a
  change that commits while it runs can show in part: an item resolved before a supersession
  committed stays under its old edition, while a later statement may already read that
  supersession's own event. That is bounded to one refresh, because the change's log row
  outlived the drain, so the next refresh recomputes both sides exactly, and `catalog-api`'s
  watermark, read before each refresh, moves and asks for that refresh. How fresh the tables are
  otherwise depends on when `catalog-api` triggers the refresh. This repository declares the
  refresh and never calls it.
- **A missing trigger stops the refresh.** A source without its triggers would silently stop the
  ledger following it, so the refresh raises SQLSTATE `55000` if any capture trigger is missing or
  disabled. `session_replication_role = replica` bypasses triggers without showing in the catalog;
  no writer sets it, and a restore that does must call `identity_ledger_request_rebuild()`.
- **Who may refresh.** The function is `SECURITY INVOKER`. `catalog-api` refreshes as the owner:
  every service connects as the one login that owns `public` (deployment's `.env.example`,
  `POSTGRES_USERNAME`), and `EXECUTE` on a function defaults to `PUBLIC`, so no grant is declared.
  A separate `catalog-api` login would need `SELECT, INSERT, UPDATE, DELETE` on the tables in
  `IDENTITY_LEDGER_REFRESH_GRANTS` and `SELECT` on the six sources. The capture functions are
  `SECURITY DEFINER`, so a role that writes a source needs no grant on the log. The integration
  suite shows that this grant set is enough and that a role without it is refused.

#### Verifying against a full recompute

`SELECT * FROM public.identity_ledger_verify()` runs the view bodies as they were, which remain
the definition of correct, against the tables in one statement, and returns one row per table:

| Column | Meaning |
| --- | --- |
| `relation` | The table compared |
| `missing` | Rows the recompute has and the table lacks |
| `unexpected` | Rows the table has and the recompute lacks |
| `pending_changes` | Changes still waiting for a refresh |

The ledger equals a full recompute when every row reads `0, 0, 0`. With `pending_changes` above
0, a difference is only the work the next refresh still has to do, so refresh and ask again. One
statement is one snapshot, so a concurrent refresh cannot show as a difference, and it writes
nothing, so a read-only login can run it. It costs what one full recompute did, so it belongs
outside load windows. If it reports a real difference, call
`SELECT identity_ledger_request_rebuild()`, refresh, and treat the difference as a bug.

The integration suite goes further: `test_any_history_refreshed_in_steps_equals_a_full_recompute`
writes a random history of every kind of change, and after each batch requires all four tables to
equal both `catalog-api`'s prototype and `identity_ledger_verify()`.

#### Upgrading from v0.6.3

The upgrade is one ordinary schema apply, and is safe while the database holds data and while
loaders write short transactions. Nothing in the ledger is source data: every row it removes is
derived. Check for a long transaction first, for the reason in step 2.

1. **Deploy `catalog-api` before this schema upgrade.** This order is required. Its two freshness
   statements filter `relkind = 'm'`, so against tables they find nothing and it answers "not
   refreshed yet" on every ledger route until it is updated, however current the tables are. The
   version to deploy drops that filter and also requires the state row to exist, which holds on
   both shapes, so it runs correctly against v0.6.3 first.
2. **Apply the schema.** A guarded transaction drops the four views and deletes the state row, then
   the tables and triggers are created. Until every trigger exists the refresh refuses to run.

   Only the trigger statements have a lock timeout. Each table's triggers go on in one transaction
   under a 30 s `lock_timeout`: `CREATE TRIGGER` takes `SHARE ROW EXCLUSIVE`, so it waits for running
   writes and briefly holds new ones, and a long transaction fails that statement. Running the
   apply again finishes the rest, and a table already covered takes no lock in that statement.

   Everything else in the apply waits with no timeout, on every apply, and this predates the
   ledger. `CREATE INDEX IF NOT EXISTS` takes `SHARE` before it finds the index exists, so even a
   no-op waits for every open writer of that table, and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
   takes `ACCESS EXCLUSIVE` before it finds the column, so it also waits for readers. The index
   statements reach `provider_aliases`, `catalog_item_supersessions`, `identity_link_events`,
   `musicbrainz.releases`, and `graph.derived_from`, and the `ALTER TABLE` statements reach
   `musicbrainz.releases`, all ahead of the trigger statements. A statement waiting for a lock
   queues later writers of that table behind it, so one
   long transaction there stalls the apply and that table's writers until it ends, and the 30 s
   timeout does not help. The retirement's `DROP MATERIALIZED VIEW` likewise waits, with no timeout,
   for a running `REFRESH`, and readers of that view queue behind it.

   So before applying, confirm in `pg_stat_activity` that no transaction has been open for long on
   those tables. If an apply stalls, cancel it, or end the long transaction: the apply is safe to
   run again.
3. **The first refresh rebuilds.** With no state row, the next refresh builds every table from
   the base tables, so a write made before capture started is in that build. It costs about one
   old refresh, plus index maintenance. `catalog-api`'s poll does this on its own, within one
   interval. Readers see "not refreshed yet" until it commits.
4. **Verify.** Run `identity_ledger_verify()` once outside a load, and expect `0, 0, 0`.

The largest cost of this design is space and a small charge on every write: see "Measured" below.

#### Measured

`catalog-api`'s deterministic `scripts/ledger_scale/seed.sql` at two scales, on PostgreSQL 18 in a
disposable container with default memory settings. Each database was loaded and timed on v0.6.3,
then upgraded in place to the tables and timed again. Each change batch is the same mix: half new
items, the rest new MusicBrainz links with their link events, alias closures, and supersessions.

| Refresh | 449,000 items | 1.35M items |
| --- | ---: | ---: |
| v0.6.3, nothing changed | 3.6 s, 77 MB temp | 15.4 s, 339 MB temp |
| v0.6.3, 1,000 changes | 3.7 s, 82 MB temp | 13.1 s, 340 MB temp |
| Tables, nothing changed | 0.03 s, no temp | 0.05 s, no temp |
| Tables, 100 changes | 0.10 s | 0.07 s |
| Tables, 1,000 changes | 0.19 to 0.25 s | 0.21 to 0.22 s |
| Tables, 10,000 changes | 1.1 s | 2.3 s |
| Tables, 100,000 changes | 7.4 s | 9.9 s |
| First build, after the upgrade | 3.5 s | 11.3 s |
| `identity_ledger_verify()` | 3.1 s | 12.8 s |

Tripling the catalog tripled the old refresh. The new one stayed level up to 1,000 changes, and
rose 1.3 to 2.2 times at 10,000 and 100,000, where the batch itself is a large share of the smaller
catalog and sorts begin to spill. Maintenance and a rebuild cost about the same at 10% of the
catalog dirty, which sets the threshold. `identity_ledger_verify()` reported `0, 0, 0` after each build and after the batches.
These are synthetic rows without identifier aliases, so read them as a comparison, not as a
forecast for lux. Lux's refresh was never timed on this build, because nothing has been applied there.

**Space.** `identity_ledger_item_mints` is the largest table: 129 MB at 1.35M items, about 96 bytes
an item, so about 2 GB at lux's 20.5M items and 5 to 6 GB at an estimated 60M. Density's old refresh
wrote 339 MB of temp per call at this scale for comparison. The log costs about 59 bytes a row and
holds about two rows per changed item until a refresh drains it, so a load writing 100M rows
without a refresh would hold about 6 GB; `catalog-api`'s staleness rule drains it every 6 hours.

**Writers.** Capture on against off, in a server-side loop with no client round trip, which is the
worst case for the ratio because a real statement also pays the network:

| Statement | Off | On | Added |
| --- | ---: | ---: | ---: |
| One-row insert into `catalog_items` or `provider_aliases` | 63 µs | 87 µs | 24 µs |
| `graph.derived_from` delete and insert, per statement | 127 µs | 218 µs | 91 µs |
| `ON CONFLICT DO NOTHING` that changes nothing | 15 µs | 22 µs | 7 µs |

#### Rolling back

Both shapes hold derived rows only, so no history is at risk.

1. Stop `catalog-api`'s refreshes (`IDENTITY_LEDGER_REFRESH_ENABLED=false`).
2. Run `IDENTITY_LEDGER_ROLLBACK_STATEMENTS` from `groovemap_schema.postgres` in order. It removes
   the triggers, functions, index, and tables, and empties the state row. `CREATE MATERIALIZED VIEW
   IF NOT EXISTS` would otherwise find a table of that name and silently do nothing.
3. Apply the previous release's schema, which recreates the views `WITH NO DATA`.
4. Refresh once with the previous release's function, and restore the poll.

The integration suite runs the rollback statements and requires the recreated views to match the
reference.

Every table and column above is additive within persistence contract v1 — see
[the persistence compatibility contract](../contracts/persistence/).

## Activity

[ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)
adds a first-party, append-only behavioural record in a new `activity` PostgreSQL schema,
declared in `_ACTIVITY_STATEMENTS` in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py) after the
user-owned tables because `activity.user_subjects` and `activity.consent_grants` reference
`users(id)`:

- `activity.user_subjects` — the pseudonym link from a user id to a `subject_id`. Events and
  impressions reference only `subject_id`, never the user id, so the behavioural tables can be
  read and joined without carrying account identity, and removing this one row is what makes
  an erased subject unre-associable with the account it belonged to.
- `activity.consent_grants` — per-purpose consent (`product_analytics` or `model_training`); a
  revocation sets `revoked_at` rather than deleting the grant, so history stays
  reconstructible.
- `activity.events` — the typed event envelope: event type, schema/feature/model versions, the
  `subject_id`, and a `consent_purposes` snapshot taken at write time.
- `activity.impressions` — what a shown recommendation needs for later offline evaluation
  (`policy_id`, `candidate_set_id`, `position`, `propensity`); outcomes are recorded as
  `activity.events` rows carrying the impression id, never as columns here, which is what
  keeps an impression row immutable while one impression accrues several outcomes.

`activity.events` and `activity.impressions` are both declared `PARTITION BY RANGE
(occurred_at)` — month-range partitions — and each has a `_default` partition
(`activity.events_default`, `activity.impressions_default`) so an insert into a month with no
partition yet does not fail. The `activity.ensure_month_partition(table_name, month)` function
is what a writer calls before insert to land the row in its own partition: it creates
`<table>_yYYYYmMM` for that month if it doesn't already exist and returns the partition name.

Both tables are immutable by construction, not by convention. The `activity.reject_mutation()`
trigger function raises unless the session-local `groovemap.erasure` setting is `on`, and a
`BEFORE UPDATE OR DELETE` trigger on each of `activity.events` and `activity.impressions`
(`activity_events_reject_mutation`, `activity_impressions_reject_mutation`) invokes it —
declared on the partitioned table, so the trigger applies to every existing partition and is
cloned onto partitions `ensure_month_partition()` creates later. Only the erasure procedure
sets `groovemap.erasure`, and because the setting is session-local the bypass never outlives
the transaction that opened it.

`activity.erasures` records each erasure run: `subject_id`, timing, the count of
events/impressions deleted (and, in `idempotency_keys_deleted`, of event idempotency keys), and `model_versions_before` — the model versions that had already
trained on the data before it was deleted, so the residual question ("which models saw this
subject's data") stays answerable rather than invisible.

Every table, function, and trigger above is additive within persistence contract v1 — see
[the persistence compatibility contract](../contracts/persistence/).

### Set-based `first_year` and the move-ledger indexes

`graph.genre_stats` and `graph.style_stats` fill `first_year` in one pass (`_first_year_by_tag` in
`postgres.py`): read each release's `year` once from `public.releases`, keep the positive decimal
years, and `min()` them per tag through the tag edge, `LEFT JOIN`ed to the vertex so a tag with no
dated release still gets `NULL`. The old form was a correlated subquery per tag over the
`graph.release` view, which re-read a release's document once for each tag it carries and probed
`provider_aliases` for a `gm_id` the counter never uses. The year test is unchanged: `^[0-9]+$` and
`> 0`, so `0`, `0000`, empty, padded and text years behave as before; the integration test runs both
bodies on the same malformed years and requires identical rows. On PostgreSQL 18 with 120,000
releases carrying one to three genres and styles: genre 1,041 ms to 135 ms, style 2,738 ms to 80 ms
(about 8 times and 34 times). The audit measured over 120 s against 33.7 s on lux at 3.97M releases;
the lux acceptance (35 s or less, identical values) is not reproduced here.

**Upgrade path.** Function and loader text only, no table change. The loader's `COUNTER_BODIES` in
`discogs-sql-loader` (`tableinator/graph_counters.py`) holds the same two bodies and must take the
same SQL; either side can deploy first because the two produce identical rows, and until the loader
changes it keeps its correlated form. Rollback is restoring the previous text.

`idx_catalog_item_moves_from_item_id` and `idx_catalog_item_moves_to_item_id` index the two foreign
keys to `catalog_items`. `common.identity` deletes orphaned `catalog_items`, and each such delete
checks both columns for a ledger row that still names the item; without an index the check scans the
ledger once per deleted item. With 150,000 ledger rows, deleting 150 orphaned items took 2,356 ms
without the indexes and 25 ms with them. Both are `CREATE INDEX IF NOT EXISTS` on a table that is
small or empty, additive, and safe to apply twice; rollback is `DROP INDEX`.

The other three keys the audit listed are deliberately not indexed. `users` rows are soft-erased and
never deleted, which is why `artifacts.created_by` and `extraction_history.triggered_by` see no
delete; no code path deletes `artifacts`, so `owned_copies.artifact_id` sees none either. Revisit if
one of those starts to delete. `observations.owned_copy_id` is indexed under the rarity and
observation index change.

### MusicBrainz relationships: index retirement

`musicbrainz.relationships` carried eight indexes. `idx_mb_rels_source (source_mbid)` is retired. It
was dropped because the natural key `relationships_natural_key` led with `source_mbid` and answered every
lookup the narrower index did. That constraint is retired too (see "the hash key" below), so **no index
leads with `source_mbid`**, and the narrow index stays retired. The choice: a `source_mbid` lookup is
answered by `idx_mb_rels_endpoint_source (source_entity_type, target_entity_type, source_mbid)` through
PostgreSQL 18's B-tree skip scan, which walks the nine endpoint-type pairs and seeks the identifier in each.
Measured on 300,000 rows, 25 sources, 30 runs each: 0.428 ms with the narrow index, 0.427 ms through the
endpoint index, same rows, and the plan is an index scan with `source_mbid = ...` as its condition. No
consumer repository looks a relationship up by `source_mbid` alone today (the sixteen `graph.mb_rel_*` views filter on the
endpoint-type pair first), and bringing the narrow index back would cost 32 B per row for no measured gain.
The skip scan needs PostgreSQL 18 or later; the PostgreSQL 19 integration tier carries it. Revisit with a
narrow index if a reader on an older engine needs the bare lookup.

The measurement that follows predates the constraint's retirement. Measured on PostgreSQL 18
with 300,000 rows, random UUID endpoints and the dates and attributes MusicBrainz carries on a
minority of rows: index size per row 379 B to 347 B (the heap is 140 B), and a `source_mbid` lookup
unchanged at about 0.6 ms (0.58 ms with the index, 0.62 ms without, same rows, now planned on the
natural key).

Upgrade path: the initializer drops the index where it exists (a guarded `DROP INDEX IF EXISTS`) and
never recreates it, so applying twice changes nothing. A drop takes a brief lock on the table; the
table is empty on lux. Rollback is `CREATE INDEX idx_mb_rels_source ON musicbrainz.relationships
(source_mbid)`; nothing depends on it for correctness.

Where the rest of the per-row cost sat when the natural key still stood, in bytes per row: `relationships_natural_key` 144,
`idx_mb_rels_endpoint_source` 65, `idx_mb_rels_endpoint_target` 64, `idx_mb_rels_target` 39,
`relationships_pkey` 23, `idx_mb_rels_type` 7, `idx_mb_rels_updated_at` 6. Left in place on evidence:

- `idx_mb_rels_type` stays. The audit listed it as unread, but the `artist_member_of` fill filters
  `relationship_type = 'MEMBER_OF'` through `graph.mb_rel_artist_artist`. It costs 7 B per row.
- `idx_mb_rels_endpoint_source` and `_target` serve the sixteen `graph.mb_rel_*` views' endpoint-type
  pair. They are the largest removable-looking cost after the key, but no reader's plan has been
  measured on populated data, so they stay until one has.
- `idx_mb_rels_target` serves a bare `target_mbid` lookup that no other index can.
- `idx_mb_rels_updated_at` becomes a BRIN index only after the seen-in-extraction change (audit B3).

The 8-column natural key with a `jsonb` column was the dominant cost. It is replaced by a fixed-size
hash of the eight values as the one unique key, a breaking change for the writer that named the old
`ON CONFLICT` target, with its own order and rollback (see "the hash key" below).

### Keyset paging over activity tables

Readers page `activity.events` and `activity.impressions` with `ORDER BY occurred_at, <key> LIMIT n`
and the cursor `(occurred_at, <key>) > ($1, $2)`. No extra index is needed: the primary key
`(occurred_at, event_id)` (`(occurred_at, impression_id)` on impressions) is created on every
partition and is exactly that order, so the planner merges the partitions' primary-key scans
(`Merge Append` over `*_pkey`) and stops after `n` rows, with no sort. An index on the same columns
would only add write cost. Measured on PostgreSQL 18 with the real schema, the audited page shape
(15,000 of 20,000 subjects eligible, `model_training` snapshot check, 1,000-row pages):
0.9 to 1.5 ms per page at 400k events and 1.7 to 2.0 ms at 1.2M, at the start, middle and end of the
window. The 102 ms per page an earlier audit measured at 400k events was taken on a table without
this primary key. When only 1% of subjects are eligible a page filters more rows to find its 1,000
(66 ms for the first page at 1.2M events) but each row is still read once across the whole walk, so
total cost stays linear. `tests/integration/test_activity_keyset_paging.py` holds the schema to this:
an index range scan, no sort, and the same buffers per page at any cursor depth or table size.

### Rarity by label and by artist

`insights.release_rarity` carries `label_ids BIGINT[]` and `artist_ids BIGINT[]`, the Discogs label and
artist ids of the release, each with a GIN index. A label's or an artist's rarity page and its exact
total are one statement, with the total as its own subquery and the page joined to it by `LATERAL`:

```sql
SELECT p.release_id, p.rarity_score, t.total
FROM (SELECT count(*) AS total FROM insights.release_rarity WHERE label_ids @> ARRAY[$1]::bigint[]) AS t
LEFT JOIN LATERAL (
    SELECT release_id, rarity_score
    FROM insights.release_rarity
    WHERE label_ids @> ARRAY[$1]::bigint[]
    ORDER BY rarity_score DESC, release_id
    LIMIT $2 OFFSET $3
) AS p ON true
```

It always returns at least one row. A page inside the group returns one row per release, each carrying the
exact `total`. A page past the last one, and a label or artist no release has, return a single row whose
`release_id` and `rarity_score` are `NULL` and whose `total` is still right (zero for an empty group); the caller
drops the `NULL` row. The first form tried, `count(*) OVER ()` beside the page, returns no row at all past
the last page and so no total there, which is why it is not the route's statement. The same lookup on
`artist_ids` is identical with that column. There is no second count and no list of release ids to ship from
Neo4j. The columns are nullable with no default: a release the writer found no label or artist for keeps
`NULL` and does not match.

**Order of rollout.** The rarity table is written by `analytics-engine` (`insights/computations.py`,
`_RARITY_COPY_SQL`), which streams the scored releases from `catalog-api` and `COPY`s them in after clearing the
table. Until it names the two columns they stay `NULL` and these queries return nothing, so the order is:
this schema first; then `catalog-api`'s stream carrying the ids; then `analytics-engine`'s `COPY` listing
`label_ids` and `artist_ids`; then one complete rarity run, which rewrites every row; then the route that reads
them. Do not switch the route over before that run has finished, or it reports empty groups.

**Writer cost of the GIN indexes.** The writer clears the table and `COPY`s every row in one transaction, so both
indexes are built entry by entry as rows arrive. Measured on PostgreSQL 18 with that statement shape and 200,000
rows carrying two ids in each column: 2.9 s with the two indexes against 2.5 s without (about 16% more), and the
indexes hold 5.3 MB (`label_ids`) and 10.1 MB (`artist_ids`) at that size. That is one measurement at 200,000 rows
with few distinct ids; the cost grows with the number of distinct ids, and a reviewer's single 2,000,000-row bulk
load with far more distinct ids (by `INSERT`, not `COPY`) went from 16.0 s to 29.3 s, so re-read the cost at full
size before relying on the 16%. If it matters, drop the two indexes and rebuild them around the load, and do it
**outside** the writer's transaction: a `DROP INDEX` inside it holds `ACCESS EXCLUSIVE` on the table, so readers
block for the whole `COPY`. Outside it, the label and artist lookups run without the index (a sequential scan of
the table) until the rebuild finishes, so take the route out of use, or accept the slow lookups, for that window.
The statements are `IF NOT EXISTS`, so the initializer restores them.

Upgrade path: additive. `ADD COLUMN IF NOT EXISTS` of a nullable column with no default is a metadata-only change,
and the GIN indexes are `CREATE INDEX IF NOT EXISTS` on a table that is empty on lux, so the change is instant and
safe to apply twice. On a populated table the GIN builds take a write lock for their duration; build them first
with `CREATE INDEX CONCURRENTLY` and the same definition and the initializer then skips them. Rollback is `DROP
INDEX` for the two indexes and `ALTER TABLE ... DROP COLUMN` for the two columns; nothing else reads them.

Measured on PostgreSQL 18 with 300,000 rows, median of 7 runs, 20-row pages. The page matches the member release
ids shipped as `release_id = ANY(...)`, and the total is exact. For the statement above against the window form:

| Group | `LATERAL` form | Window form | Shipped ids (ids already in hand) |
| --- | ---: | ---: | ---: |
| 50-release label | 9.0 ms | 4.6 ms | 1.1 ms |
| 30,000-release artist | 18.5 ms | 25.2 ms | 50.2 ms |
| 100,034-release label | 49.1 ms | 61.8 ms | 214.8 ms |

The `LATERAL` form is the faster on large groups and a few milliseconds slower on a tiny one, and it is the only
one that answers past the end. The shipped-ids column leaves out the Neo4j walk that produces the ids, which is
where the 15.7 s for label 1818 went. Both costs grow with the group, since the total needs every member.

### MusicBrainz relationships: the hash key

`musicbrainz.relationships` is keyed by one unique index, `relationships_key`, over
`musicbrainz.relationship_key(source_mbid, target_mbid, source_entity_type, target_entity_type, relationship_type,
begin_date, end_date, attributes)`: a SHA-256 over the eight values the eight-column `relationships_natural_key`
constraint covered. The constraint carried a `jsonb` column and was the largest index on the table; the hash is 32
bytes of key whatever the data. The index arrived beside the constraint (the additive step, ngw9), `musicbrainz-sql-loader`
v0.6.0 moved its conflict target to the expression (1twk), and the constraint is now dropped (00ke).

- **Rule kept.** Two relationships that differ only in date range or attributes are still two rows. Each field is
  length-prefixed, so a value moved across a field boundary is a different key. A `NULL` is one value: two `NULL`
  dates are the same key, and `NULL` is not an empty string and not `jsonb` `null`. `attributes` is hashed as
  `jsonb` text, so key order does not matter. One difference: a number keeps its written scale, so `1` and `1.0`
  are two keys where `jsonb` equality calls them one. While the constraint stood it rejected the second; now the
  pair is two rows. MusicBrainz attributes are strings and arrays of strings, so none is known to hit it.
- **The function is not inlined.** `relationship_key` is an `IMMUTABLE` SQL function whose body calls `convert_to`,
  which is `STABLE`, so the planner keeps the call as written (`EXPLAIN` shows `musicbrainz.relationship_key(...)`).
  An `ON CONFLICT` target is matched to the index by repeating the expression exactly, argument order included;
  that is the form the loader writes.
- **Measured, index bytes per row** on PostgreSQL 18, 200,000 rows inserted in random order, with the dates and
  attributes MusicBrainz carries on a minority of rows (`test_relationships_hash_key.py`):

  | | key index | all eight indexes |
  | --- | --- | --- |
  | constraint only (before ngw9) | 144 | 350 |
  | both keys (after ngw9) | 222 | 429 |
  | hash key only (this step) | 79 | 286 |

  The table now pays 286 bytes of index per row, 64 fewer than before the hash key existed and 143 fewer than
  while both keys stood. A populated table at 500,000 rows gave 402, 482 and 312 bytes per row for the same three
  shapes, with a 168-byte heap row.
- **Write cost: the hash key is slower to maintain than the constraint it replaces.** Each insert computes a SHA-256
  through a SQL function; the constraint compared columns. On a 500,000-row load in 50,000-row batches, in a
  PostgreSQL 18 container on a laptop, one run per shape: the constraint alone loaded 30,600 rows/s, both keys with
  the constraint as the conflict target 22,700, both keys with the hash as the target 18,700, and the hash alone
  21,100 (31 percent below the constraint). Re-upserting 100,000 existing rows through `ON CONFLICT DO UPDATE` took
  4.7 s with the constraint, 7.2 s with both, 8.4 s with both and the hash target, and 6.5 s with the hash alone
  (38 percent above the constraint). Single runs on a shared laptop: read the ordering and the rough size, not the
  decimals; the bulk path is the one that matters at enable time.
- **What the first MusicBrainz load pays.** Into the empty table: the 286 bytes of index per row above, so a million
  relationships cost about 0.29 GB of index (0.40 GB with the constraint alone), and about a third more
  index-maintenance time per row than the constraint did (about 47 s against 33 s per million rows in the run
  above, with every other index in place). The relationship count is the loader's to say; multiply.
- **Order, and what breaks.** The drop is the breaking step. After it, an `ON CONFLICT (<eight columns>)` target finds
  no constraint and fails with `there is no unique or exclusion constraint matching the ON CONFLICT
  specification`, so it needs `musicbrainz-sql-loader` v0.6.0 or later as the writer and runs before MusicBrainz is
  enabled. The contract's `musicbrainz_relationship_key.rollout_order` records expand, migrate, contract, enable, and
  `scripts/check-contracts.py` holds the statement order to it: the function, then the index, then the guarded drop.
- **Upgrade path.** Guarded and idempotent. The drop runs only when `relationships_key` exists and is unique, valid
  and ready; otherwise it keeps the constraint and raises a notice, so a failed or still-running `CREATE UNIQUE INDEX
  CONCURRENTLY` never leaves the table with no key. A drop is a catalog change and a file removal, not a scan: 0.3 s
  for the whole schema apply over 100,000 rows, with a short `ACCESS EXCLUSIVE` lock. Neither `CREATE TABLE` nor the
  five-column migration declares the constraint, so applying again does not bring it back. A populated table that
  lacks the hash index takes a write lock for the build; build it first with `CREATE UNIQUE INDEX CONCURRENTLY
  relationships_key ON musicbrainz.relationships (musicbrainz.relationship_key(...))` and the initializer finds it.
- **Rollback.** `ALTER TABLE musicbrainz.relationships ADD CONSTRAINT relationships_natural_key UNIQUE NULLS NOT
  DISTINCT (<the eight columns>)`: it builds a unique index, so it takes a write lock and fails on two rows that
  `jsonb` equality calls equal (the `1` and `1.0` case). The schema does not restore it, and a writer naming the
  eight columns may run again only after it is restored.

### Event idempotency across partitions

A unique key on a partitioned table must include the partition key, so `activity.events`'
`UNIQUE (occurred_at, idempotency_key)` only catches a retry carrying the original's exact
`occurred_at`. A retry stamped a second, a minute, or a month later is a different key, and the
later ones route to a different partition. `activity.event_idempotency` closes that gap. It is
a plain, non-partitioned table with `PRIMARY KEY (subject_id, idempotency_key)`, plus the
`event_id`, `occurred_at`, and `recorded_at` of the event that holds the key.

The rule is that a key is held only by an event that is stored. The
`activity_events_claim_idempotency_key` `BEFORE INSERT` row trigger on `activity.events` runs
`activity.claim_idempotency_key()`, which enforces it in this order:

1. A row missing one of the key columns passes through untouched, so the `NOT NULL` violation
   is reported against `activity.events` rather than the key table.
2. If a stored event already holds the row's `(occurred_at, idempotency_key)`, the occurrence
   key is going to refuse the row. When that event belongs to the same subject it is this very
   event, so the row is skipped. When it belongs to another subject, the row is handed to the
   occurrence key without claiming anything: `ON CONFLICT` skips it and a plain `INSERT`
   raises, exactly as before this table existed. That way no key is claimed for a row that is
   never stored, and the second subject's own event under that key, at its own instant, is
   still recorded.
3. Otherwise the trigger claims the key with `ON CONFLICT DO NOTHING`. Concurrent retries are
   serialized on the key's primary-key entry: the second waits for the first transaction, and
   it is skipped if the first commits or claims the key itself if the first rolls back.
4. A key that is already held is honoured only while the event it names is stored. In that
   case the trigger returns `NULL` and the event row is skipped, with no error and no
   `RETURNING` row: the same result as an `INSERT ... ON CONFLICT DO NOTHING` that meets its
   conflict, so writers treat both outcomes the same way. A key whose event is not stored is
   moved onto the new event. That covers a dropped partition, and one race step 2 cannot see:
   another subject's insert under the same occurrence key that is still uncommitted. The move
   matches on the old `event_id`, so two racing writers cannot both win it.

Like the immutability trigger, the claim trigger is declared on the parent, so it reaches
every existing partition and every one `ensure_month_partition()` creates later.

A key is as immutable as the event it names. `activity.reject_key_mutation()`
(`activity_event_idempotency_reject_mutation`) rejects `UPDATE` and `DELETE` of a key whose
event is stored unless `groovemap.erasure` is on, as on `activity.events`. A key naming no
stored event rewrites no history, so the claim may move it and the closures below may remove
it.

Erasure closes at the schema level, so a caller never has to list this table:

- `activity_events_release_idempotency_key`, an `AFTER DELETE` trigger on `activity.events`,
  releases the key a deleted event holds. Deleting a subject's events, which already requires
  the erasure bypass, removes their keys.
- `activity_user_subjects_release_idempotency_keys`, an `AFTER DELETE` trigger on
  `activity.user_subjects`, removes the subject's keys that name no stored event: keys no
  event deletion can release. No writer can reach a subject once its link is gone. A key
  whose event is still stored stays with that event, so deleting a user outright, which
  cascades to the link without the bypass, still succeeds.
- `catalog-api`'s erasure transaction (delete events and impressions by subject, then the
  link, under `SET LOCAL groovemap.erasure = 'on'`) therefore leaves no key row for the
  subject. `activity.erasures.idempotency_keys_deleted` records how many there were. Because
  the triggers do the deleting, the erasure procedure counts the subject's keys before it
  deletes the events. The column is `NULL` on older rows.

Retention drops whole `activity.events` partitions. That is DDL, so it fires no row trigger and
leaves the dropped month's keys behind. Run `activity.purge_idempotency_keys(older_than)`
straight after the drop, passing the dropped partition's upper bound, for example
`SELECT activity.purge_idempotency_keys('2026-02-01')` after dropping `activity.events_y2026m01`.
It removes only keys older than the bound whose event is no longer stored, so it can never
release a key that still dedupes, and it returns the count. The
`idx_activity_event_idempotency_occurred_at` index serves it. A retry under a dropped month's
key is stored afresh, purged or not: the original is gone, so the dedup window is the retention
window.

An existing database converges in one statement. Under a `SHARE ROW EXCLUSIVE` lock on
`activity.events`, which holds off every insert into the table and its partitions, the
initializer backfills the key table from the events already stored and then creates the claim
trigger, so no event can land in between without a key. The backfill runs only when the
trigger does not exist yet. The trigger is only ever created together with the backfill, so
its presence means every event has a key: later inits skip the scan and only re-assert the
trigger. Existing duplicate rows, the retries the old key let through, are kept, because
deleting them is a separate data decision. Each key goes to its earliest occurrence, the one a
retry repeats.

The events table keeps `UNIQUE (occurred_at, idempotency_key)`. Writers name it as their
`ON CONFLICT` target, and subject-scoping it would be a coordinated breaking change, so step 2
defers to it instead.

`TRUNCATE` fires no row trigger, so truncating `activity.events` leaves its keys behind. They
name no stored event, so the next insert under one of them takes it over and is recorded. A
test or tool that empties the behavioural tables should still truncate
`activity.event_idempotency` too, so the stale keys do not pile up.

## PostgreSQL media schema

The PostgreSQL family gains an indexed `media JSONB` column, holding the canonical media
block, on every release-shaped table: `releases`, `musicbrainz.releases`, `user_collections`,
and `user_wantlists`. `releases`, `musicbrainz.releases`, and `user_collections` each carry a
GIN index on `media->'families'` for medium-family filtering; the raw provider fields
(`data`, `formats`, `format`) are unchanged and remain the provenance record.
`insights.release_rarity` gains `media_families`, `family_signals`, and `medium_rarity` as
additive, media-neutral rarity signals alongside the retained `format_rarity`. Every change
is additive within persistence contract v1 — see
[the persistence compatibility contract](../contracts/persistence/).

### Schema init and a running rarity job

The rarity writer holds one transaction open for 1.4-1.8 hours on lux (gm-catalog-api-usmt).
Schema init used to wait for it, and worse, make every rarity reader wait too:
`CREATE INDEX IF NOT EXISTS` takes `SHARE` on the table before it finds the index exists, and
`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes `ACCESS EXCLUSIVE` before it finds the column.
A queued `ALTER` blocks every later reader behind it; measured on PostgreSQL 18.6, a reader
waited 2.96, 9.96 and 30.02 s for a 3, 10 and 30 s wait, against a 6.5 ms p50, and with no
`lock_timeout` it would have waited for the whole transaction.

Two changes, neither of which changes what the schema is:

1. **A statement that would be a no-op is not sent.** Immediately before a
   `CREATE [UNIQUE] INDEX IF NOT EXISTS` or a single-clause `ADD COLUMN IF NOT EXISTS`,
   `create_postgres_schema` asks the catalog whether that one index or column exists now
   (`to_regclass` and `pg_attribute`; no lock on any table) and skips the statement if it does. The
   check is made per statement, never from a snapshot taken at the start, because the init itself
   drops indexes (the hash-index and free-text-key migrations retire an index that a later
   `CREATE INDEX IF NOT EXISTS` recreates), and a stale answer would skip that recreate. An
   `ALTER TABLE` with a second clause or any other action is never skipped, a missing object is
   always sent, and a probe that fails means "send it". A re-run against a finished schema takes no
   lock on `insights.release_rarity` or any other table those statements name. The probe reads
   statement text, so every statement in `_schema_statements()` is a plain string, never a
   `psycopg.sql` composition; a composed statement would be sent on every run. Until
   gm-database-schema-3o3j the Discogs `artists`, `labels`, `masters` and `releases` indexes and
   `gm_item_id` columns were composed, so a re-run stopped behind any open reader or writer of
   those four tables, such as a backup or the loader.
2. **What is sent runs under a `lock_timeout`.** The session sets `lock_timeout` to 2000 ms
   (`SCHEMA_INIT_LOCK_TIMEOUT_MS`), retries a statement that timed out up to 3 times
   (`SCHEMA_INIT_LOCK_ATTEMPTS`) with a 1 s pause, and then **stops**: it logs the statement, says
   how long it waited, counts that statement and every statement not yet applied as failed, and
   returns. The timeout is reset before the connection goes back to the pool. Both limits are
   keyword arguments of `create_postgres_schema`.

The bound, stated: schema init waits on another transaction for at most
`lock_timeout x attempts` plus the pauses (about 8 s by default) before it fails (apart from waiting
for another initializer to finish; see "Initializers started together"), and a reader
queued behind one of its statements waits at most one `lock_timeout` (2 s), not the other
transaction's lifetime. The reader stall is bounded, not zero, which is why the instruction below
is to apply an upgrade that needs a lock when the job is not running.

Measured on PostgreSQL 18 with a writer holding an open transaction on `insights.release_rarity`
and a reader polling the table every 50 ms (`tests/integration/test_schema_init_under_long_transaction.py`):

| | init | slowest reader |
|---|---|---|
| before: one no-op `ADD COLUMN IF NOT EXISTS` | still waiting after 3 s, no bound | 2.98 s (until the writer ended) |
| after, schema complete | 0.27 s, 0 failures | 2 ms |
| after, `label_ids` missing, 500 ms x 2 attempts | gave up in 1.28 s (bound about 1.2 s) | 494 ms |

**What to do if schema init meets a running rarity job.**

- *A re-run of an unchanged schema:* nothing. It skips the index and column statements, takes no
  lock on the rarity tables, and finishes while the job runs.
- *An upgrade that adds an index or column to `insights.release_rarity`* (for instance
  `label_ids` and `artist_ids`) **now fails the deploy instead of waiting for the job**: the init stops with `Schema init stopped at '<statement>'` and a
  non-zero failure count. Nothing was half-applied; each statement is idempotent. Wait for the job
  to commit (`SELECT pid, now() - xact_start, state, left(query, 80) FROM pg_stat_activity WHERE
  xact_start IS NOT NULL ORDER BY xact_start` shows it), then run the init again. Do not cancel the
  job to make room for the init.
- *Do not raise `lock_timeout` to 0 to "make it finish".* That is the hang this section removes.

Statements outside these two shapes are unchanged: the trigger statements keep their own 30 s
`lock_timeout`, and the DDL that is not an `IF NOT EXISTS` no-op waits for the lock it needs, now
for at most the session timeout.

### Rarity tier browse and observation indexes

Two indexes are added, both `CREATE INDEX IF NOT EXISTS`, additive, and safe to apply twice:

- `idx_release_rarity_tier_score` on `insights.release_rarity (tier, rarity_score DESC, release_id)`
  serves catalog-api's tier browse `WHERE tier = $1 ORDER BY rarity_score DESC, release_id` and its
  keyset page
  `tier = $1 AND rarity_score <= $2::real AND (rarity_score < $2::real OR release_id > $3)`. The plan
  is one index range scan with no sort of any kind. `release_id` is ascending because the route
  orders it that way; with a descending `release_id` in the index, a page inside a tie group must
  sort the whole group, and the writer rounds scores to 0.1, so a group can hold tens of thousands of
  rows (about 12 ms against 0.7 ms). The keyset form is not a row-wise `<`: that comparison runs every
  column the same way, so it only matches an order where both columns descend, and with
  `release_id` ascending it would repeat or skip rows at a score tie. The first score term seeks into
  the index and the second is the exact boundary. The cursor score is bound as `real`, because
  `rarity_score` is `REAL` and a `float8` cursor does not equal the stored value it was read from,
  so the page boundary would repeat rows. The integration test runs the literal route statement and
  walks a whole tier by keyset on data shaped like the writer's (scores rounded to 0.1, tier derived
  from the score, one score holding most of the tier) and gets every row exactly once, in order.
- `idx_observations_owned_copy_id` on `observations (owned_copy_id)` supports the `ON DELETE CASCADE`
  from `owned_copies`, which otherwise scans every observation per deleted copy, and gives one copy's
  observations a lookup path.

Upgrade path: the initializer runs the same statements on a new and an existing database, so there is
nothing to migrate. A plain `CREATE INDEX` blocks writes to its table while it builds. Both tables are
empty on lux and the build is instant. On a populated database, build them first by hand with
`CREATE INDEX CONCURRENTLY IF NOT EXISTS` and the same definition; the initializer then finds them and
skips. Rollback is `DROP INDEX insights.idx_release_rarity_tier_score` and
`DROP INDEX idx_observations_owned_copy_id`; no reader depends on them for correctness. The older
`idx_release_rarity_tier` is now a prefix of the composite and is left in place: nothing has measured
it as unused, and retiring it needs that evidence.

Measured on PostgreSQL 18 with 300,000 `release_rarity` rows shaped like the writer's (scores rounded to
0.1, tier derived from the score, 55% of rows on one score), median of 15 runs, 20-row pages, with no
index, with a `release_id DESC` variant of the index, and with the shipped one:

| Statement | No index | `release_id DESC` index | Shipped index |
| --- | ---: | ---: | ---: |
| route, `common` first page | 58.8 ms | 1.31 ms | 0.94 ms |
| route, `ultra-rare` first page | 1.28 ms | 1.31 ms | 0.87 ms |
| keyset, page inside the `common` tie group | 27.4 ms | 30.9 ms | 4.23 ms |
| keyset, deep `ultra-rare` page | 1.80 ms | 1.42 ms | 0.89 ms |

The `release_id DESC` variant is no better than no index inside a tie group, which is why the shipped
index orders `release_id` ascending. A keyset page inside a large tie group still skips the tie rows
at or before the cursor id, so it costs more than a first page (4.23 ms here). Deleting 50 owned
copies with 100 observations each (200k observation rows): 731 ms to 29 ms. The 1,984 ms in the audit
came from 4M synthetic rows; this measurement is smaller, so its absolute times are too.

The executable PostgreSQL inventory is in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py):

- public Discogs document tables: `artists`, `labels`, `masters`, and `releases`;
- account and operational tables: `users`, `oauth_tokens`, `app_tokens`, `app_config`,
  `user_collections`, `user_wantlists`, `sync_history`, `extraction_history`,
  `admin_audit_log`, `loader_extraction_latch`, `loader_derived_refresh_cursor`, and
  `loader_derived_refresh_job` (see Loader extraction-latch coordination and Durable
  derived-refresh job state below);
- `extraction_history.source` (`VARCHAR(20)`, nullable, no default, no backfill) records which
  extractor a run went to. A named CHECK, `extraction_history_source_check`, allows NULL,
  `'discogs'`, or `'musicbrainz'`, and `idx_extraction_history_source_created_at` indexes
  `(source, created_at DESC)`. Rows written before the column existed keep `source` NULL. Each
  step is idempotent, so a second application is a no-op and a database whose table predates
  the column gains it. See `extraction_history_source` in
  [the persistence compatibility contract](../contracts/persistence/);
- native identity tables (see Identity above): `catalog_items`, `artifacts`, `owned_copies`,
  `collection_snapshots`, `observations`, `provider_aliases`, `catalog_item_supersessions`,
  `catalog_item_moves`, `identity_link_events`, and `identity_ledger_refresh_state`, plus the
  four Identity Ledger tables (`identity_ledger_edition_events`,
  `identity_ledger_edition_parents`, `identity_ledger_work_summary`, and
  `identity_ledger_density`);
- retired: `queue_metrics` and `service_health_metrics` are no longer created. The schema
  runs `DROP TABLE IF EXISTS` for each (their indexes go with them), so applying it to a
  database that still has them removes them and a second application is a no-op. Their rows
  are not migrated: VictoriaMetrics holds the same series (ADR 0018). See `retired_relations`
  in [the persistence compatibility contract](../contracts/persistence/);
- insight tables in the `insights` schema: `artist_centrality`, `genre_trends`,
  `label_longevity`, `monthly_anniversaries`, `data_completeness`, `release_rarity`,
  `community_counts`, `computation_log`, and `activity_summary` (analytics-engine's
  daily per-dimension rollup of `activity` events and impressions, keyed by
  `summary_date`, `dimension`, and `dimension_key`);
- the Genre Atlas insight tables, all written by analytics-engine (design spike
  `gm-design-4804`, recommendation for B) and read by catalog-api:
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
- activity tables in the `activity` schema (see Activity above): `user_subjects`,
  `consent_grants`, `events`, `impressions`, `event_idempotency`, and `erasures`;
- MusicBrainz tables in the `musicbrainz` schema: `artists`, `labels`, `releases`,
  `release_groups`, `relationships`, and `external_links`;
- `public.artist_embeddings` (see Vector embeddings and the embedding pipeline role below),
  guarded on the `vector` extension being present, alongside the `embedding_pipeline` role;
  and
- `public.artist_embedding_releases` and `public.artist_similar_artists` (see Precomputed
  similar-artist lists below), which do not depend on the `vector` extension.

The statement lists also carry the migrations required for an existing database: additive
authentication and media columns, rarity-signal columns, Discogs cross-reference widening to
`BIGINT`, the widened `musicbrainz.relationships` natural key (`UNIQUE NULLS NOT DISTINCT` across both entity
identifiers and types, relationship type, dates, and attributes), and the hash key beside it (see
[MusicBrainz relationships: the hash key](#musicbrainz-relationships-the-hash-key)). These statements intentionally run with the table/index declarations because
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

### Loader extraction-latch coordination

`loader_extraction_latch` is the loader family's durable, per-`(loader, extraction)` latch for
a post-import pass — for `discogs-sql-loader`, the pass that refreshes counters and reconciles
`member_of`/`same_as` after a full Discogs extraction. A loader handles `extraction_complete`
once per entity type across independently draining fanout queues, and its derived-relation
refresh must not run until all of one extraction's signals have arrived — a per-type refresh
would publish counts over a half-loaded catalog. One row per `(loader, version)` — `version`
falling back to `started_at` when the message carries no version — records which types have
signalled (`signals TEXT[]`), whether the refresh pass has completed (`refreshed_at`), and
superseded-by ordering against a later extraction of the same loader, so a stale signal from a
dump a newer one has replaced is never mistaken for the current one's final signal. It mirrors
`graphinator`'s equivalent Neo4j-side latch, and for the same reason: written before the
triggering delivery is acked, so a restart between signals resumes collection instead of
losing the coordination state the ack would otherwise destroy.

The table is declared here, in `_USER_TABLES` in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py), rather than by a
runtime `CREATE TABLE` in a loader, because this repository is the sole DDL issuer (the
discogs-sql-loader review bounced its own runtime `CREATE TABLE IF NOT EXISTS` for exactly
that reason). `discogs-sql-loader`'s `tableinator/extraction_latch.py` probes
`information_schema` at startup for `public.loader_extraction_latch` and requires the
`loader` column (its `REQUIRED_COLUMNS`) along with the other columns at exact
`information_schema` types (`text`; `ARRAY`/`_text`; `timestamp with time zone` × 3), or it
declines the relation and runs degraded. This repository declares exactly that relation:

```sql
CREATE TABLE IF NOT EXISTS loader_extraction_latch (
    loader       TEXT NOT NULL,
    version      TEXT NOT NULL,
    signals      TEXT[] NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    refreshed_at TIMESTAMPTZ,
    CONSTRAINT loader_extraction_latch_pkey PRIMARY KEY (loader, version)
)
```

It is named for the loader family, not for one loader, and carries the mandatory `loader`
discriminator column the probe requires: the loader keys and scopes every statement on it to
`loader = 'discogs'` (its `KEY_COLUMNS` is `(loader, version)` rather than `(version,)`),
which is why the primary key is declared on `(loader, version)` up front. The
probe verifies via `pg_constraint` that a PRIMARY KEY or UNIQUE constraint spans exactly those
two columns — a bare unique index is declined by design — before its `ON CONFLICT` upsert
runs, so that constraint must exist from the start, not be added later.
`discogs-sql-loader` writes `loader = 'discogs'`;
`musicbrainz-sql-loader` may adopt the same pattern and write `loader = 'musicbrainz'` rows
into this same relation, without this repository declaring a second table. See
`extraction_latch` in [the persistence compatibility contract](../contracts/persistence/) for
the full column and primary-key record.

`purge_vetoed TEXT[] NOT NULL DEFAULT '{}'` records the entity types whose stale-row purge that
extraction vetoed. Dumps are a month apart, so consecutive vetoes can only be counted from
something that survives a restart. The column is additive: the constant default adds it without
a table rewrite, existing rows read as no veto recorded, and a loader that lists its columns keeps
working unchanged.

`loader_extraction_latch` is storage-only: a plain `public` schema table, not part of the
`graph` schema and not a property-graph element.

### Durable derived-refresh job state

The measured million-release refresh did not certify the full Discogs dump against
RabbitMQ's 1,800-second acknowledgement timeout. The schema therefore also declares
`public.loader_derived_refresh_cursor` and `public.loader_derived_refresh_job`, plus a
nullable `generation BIGINT` on the existing latch. They are **additive**: `discogs-sql-loader`
schedules its refresh through them by default (`DERIVED_REFRESH_MODE=durable`, implemented in
its `tableinator/durable_refresh.py`), and `DERIVED_REFRESH_MODE=inline` is its explicit
rollback to refreshing inline and acknowledging only after the transaction commits. No database
trigger or schema initializer starts a job.

The cursor has one row per loader and records its latest accepted `(generation,
version)`. The loader must compare source extraction order before advancing
that cursor: an old signal arriving first *at this consumer* is not thereby a new
extraction. Discogs' producer sends its ordered dump version and `started_at`;
another loader must establish an equally reliable ordering rule. It must serialize
first-signal generation assignment with `SELECT ... FOR UPDATE` on the cursor row,
write the assigned generation on the latch, and never reassign it for a replay of
the same version. Legacy latch rows remain `NULL` until the loader cutover
reconciles unfinished versions; this additive migration does not manufacture a
job from an old row or silently acknowledge its terminal delivery.

On the fourth signal the loader commits the latch update and one `pending` job,
keyed by `(loader, version)`, **before** it acknowledges the delivery. A job's
generation must equal its latch's generation (a composite foreign key enforces
that), and only one version per loader may use any non-null generation. The job
can be `pending`, `leased`, `retry`, `completed`, or `superseded`; it records
attempt count, due time, lease owner/token/epoch/expiry, bounded sanitized error,
and lifecycle timestamps. Partial indexes support due-job and expired-lease
scans. The loader, not this repository, owns scheduling, retry policy, and the
health surface. `discogs-sql-loader` writes only `loader = 'discogs'` rows and
`musicbrainz-sql-loader` only its own discriminator.

A worker may claim a due row transactionally with `FOR UPDATE SKIP LOCKED`, increment
its lease epoch, and set a fresh token. It must also scan expired leases on startup
and periodically, rather than rely on a live notification. Before the refresh
transaction commits it must lock the loader cursor and require its generation and
version to match the job, and require the job's lease token and epoch still to
match. The graph refresh, latch `refreshed_at`, and `completed` transition then
commit together; a stale generation rolls back and becomes `superseded`, never
stamps the old latch. A failure leaves a durable retry obligation, and a later
extraction cannot be undone by a slow old worker. The worker must make pending
age, lease expiry, retry due, last sanitized failure, and newest completed
version visible in health; an acknowledged but stuck job is degraded health, not
success. The full transition and crash-injection requirements are in the
[`discogs-sql-loader` measurement](https://github.com/groovemap-music/discogs-sql-loader/blob/bd0a32b/docs/derived-refresh-ack-budget.md).

The inline path can run against this expanded schema unchanged. Rollback of the
durable worker is to restore inline behavior while retaining these unused additive
relations; dropping them would be a separate contract migration.

## Reload seen lists

A monthly reload of unchanged rows used to rewrite every one of them. `discogs-sql-loader`'s hash
gate finds a row unchanged and still runs `UPDATE {table} SET updated_at = NOW()`, and every
`musicbrainz-sql-loader` upsert rewrites its row on conflict, for one reason: the stale-row purge
deletes the rows whose `updated_at` predates the extraction, so a row the reload did not rewrite
would be deleted as gone upstream. On a releases sample shaped like lux's, the touch costs
230 µs and 7.8 KB of WAL a row, with no HOT updates (13 indexes, and full pages). For lux's 19.6M
releases that is about 75 minutes and 150 GB of WAL a month, plus 19.6M dead tuples to vacuum.
The audit estimated 64 minutes and 127 GB.

The seen list records the same fact without the rewrite. In the transaction that used to touch
the row, the loader appends the row's key to a narrow, unlogged, index-free list. The purge then
deletes a row only when it is **older than the extraction and not in the list**. An append costs
14-18 µs and under 2 bytes of WAL a row, and no entity row is written. One design serves both
loaders (operator decision 2026-11-04; beads `gm-database-schema-uw6d`,
`gm-discogs-sql-loader-g77f`, `gm-musicbrainz-sql-loader-3osm`). Every statement is declared in
`_SEEN_LIST_STATEMENTS` in [`postgres.py`](../src/groovemap_schema/postgres.py), and
`reload_seen_lists` in [the persistence contract](../contracts/persistence/) records it. The
measurements below come from [`audits/2026-11-08-reload-seen-list`](audits/2026-11-08-reload-seen-list/README.md).

### The lists

There is one list per reconciled table and loader, in the `loader_seen` schema. A purge, and the
`TRUNCATE` that restarts its list, then reach that one table and nothing else:

| List | Reconciles | `seen_key` |
| --- | --- | --- |
| `loader_seen.discogs_artists`, `_labels`, `_masters`, `_releases` | `public.<type>` | `TEXT`: the row's `data_id` |
| `loader_seen.musicbrainz_relationships` | `musicbrainz.relationships` | `BIGINT`: `loader_seen.hash_key(musicbrainz.relationship_key(...))` over the eight key columns |
| `loader_seen.musicbrainz_external_links` | `musicbrainz.external_links` | `BIGINT`: `loader_seen.hash_key(musicbrainz.external_link_key(mbid, entity_type, service_name, url))` |

Each list has two columns, `seen_at TIMESTAMPTZ NOT NULL DEFAULT now()` and `seen_key`. `seen_at`
is the appending transaction's start, which is what `updated_at = NOW()` recorded. A list row
takes 44 bytes, so lux's releases need about 870 MB. Each list is:

- **Unlogged.** An append writes no WAL (0.4 bytes a row measured, all of it commit records).
  The cost is that crash recovery empties the list. The registry below turns that loss into a
  skipped purge.
- **Index-free.** This was measured at 5M rows, at lux's 64 MB `work_mem`. With a btree on
  `seen_key`, appends took 2.2 µs a row instead of 0.54 µs and the list was 1.9 times larger. The
  planner still chose a hash anti-join for the purge, so the index bought nothing.
- **Append-only, with duplicates allowed.** A redelivered batch, or a MusicBrainz relationship
  seen from both of its endpoints, appends its key twice. The purge's `EXISTS` and the count's
  `DISTINCT` both ignore the duplicate. Insert-triggered autovacuum is off
  (`autovacuum_vacuum_insert_threshold = -1`), because it would only reread a list that is
  emptied by `TRUNCATE`. Autoanalyze stays on.

A MusicBrainz list keeps 8 of its key's 32 bytes, so the purge's anti-join over 30M relationships
hashes and spills a quarter of the bytes. At 300k relationships the spill went from 40 MB to
none. Two different rows can share 8 bytes, about 2.4e-5 times per 30M-row extraction. A
collision only makes an unseen row look seen, so that row survives one more month. It can never
delete a live row.

### Intact or lost: the registry

`loader_seen.lists (loader, data_type, opened_at)` holds one row per list and is **unlogged too**.
Crash recovery resets every unlogged relation, so it empties the registry together with the
lists it vouches for. A list is *intact* for an extraction only while its registry row exists
and says the list started at least `SEEN_LIST_CLOCK_MARGIN` (15 minutes) before the
extraction's `started_at`:

```sql
SELECT loader_seen.intact('discogs', 'releases', :started_at);  -- one primary-key read
```

- **After a crash**, the registry row is gone, so `intact` is false and the purge is skipped. A
  real crash test (SIGKILL of a backend, then crash recovery) proves this on PostgreSQL 18: the
  list and the registry come back empty, `intact` is false, and the stale function refuses to
  run. The logged entity rows are untouched.
- **A list started after the extraction began** is not intact for that extraction. That covers a
  list restarted while records of the next dump were already arriving, and a list created by a
  schema upgrade during a load. Their earliest keys were emptied, so the purge waits for the next
  extraction.
- **The margin** covers clock skew. `started_at` comes from the extractor's clock and `opened_at`
  from the database's. Lists restart when the previous extraction settles, weeks before the next,
  so the margin costs nothing.
- **`loader_seen.start(loader, data_type)` is the only way to empty a list.** It runs `TRUNCATE`
  on that list and stamps its registry row in the caller's transaction, so a purge that rolls back
  leaves the list and its start time as they were. A loader must never `TRUNCATE` or `DELETE`
  from a list itself: a list emptied behind the registry's back would read as intact.
- The initializer creates and starts a list **only when the list does not exist yet**. A reapply
  neither empties a list a load is filling nor restamps one that a crash emptied.

The operator accepted the trade-off: after a PostgreSQL crash, one month of stale rows may
remain, because live rows must never be deleted.

### Appending in the batch path

The append runs **in the batch's own transaction**, next to the writes it replaces. A batch that
rolls back therefore appends nothing, and a committed batch has always appended. Appends need no
coordination: they are plain heap inserts with no key and no index, so concurrent consumers and
batches never conflict.

- **`discogs-sql-loader`** appends every id the batch processed: unchanged, changed, inserted, and
  backfilled. In `PostgreSQLBatchWriter._process_batch`, after the writes, it runs
  `INSERT INTO loader_seen.discogs_<type> (seen_key) SELECT unnest(%s::text[])` with the batch's
  `latest` ids. Changed and new rows would survive the purge anyway, because the age test keeps
  them, but appending them too makes the count guard comparable to `record_counts`.
  `PostgreSQLRecordPersistence.persist_record`, the single-record path, appends in its
  transaction as well. Every path that writes a row must append it. The shadow comparison finds a
  path that does not.
- **`musicbrainz-sql-loader`** appends one key per child row it upserts, in the message's
  transaction: `INSERT INTO loader_seen.musicbrainz_relationships (seen_key) SELECT
  loader_seen.hash_key(musicbrainz.relationship_key(...)) FROM unnest(...)` with the conflict
  target's own eight values, and the same for links with `musicbrainz.external_link_key`.
- **Redelivery** appends again, which is harmless. **Resumed extractions** keep their
  `started_at`, so keys appended before the resume still count. If an extraction restarts with a
  new `started_at`, the earlier session's keys are older than it, so they do not count. Its count
  then falls below the guard and the purge is skipped. The touch-based purge would have deleted
  those rows, up to the delete-fraction cap.

### The purge

A seen-mode purge for one list runs in one transaction:

1. The existing vetoes still apply: no `started_at`, a type whose extractor reported 0 records,
   dead letters (`purge_veto_reason`), and an already settled extraction.
2. **The list must be intact:** `loader_seen.intact(loader, type, started_at)`. If it is not,
   skip the purge and treat it like a dead-letter veto: record it in `purge_vetoed`, so the
   consecutive-veto alert sees it.
3. **The seen count must not be far below what the extractor sent** (Discogs). The guard skips
   when `(SELECT seen_keys FROM loader_seen.status(loader, type, started_at))` is less than
   `SEEN_MIN_FRACTION × record_counts[type]`. Suggested first value: 0.95, calibrated from the
   ratio the shadow reload logs. The registry catches crashes; this guard catches systematic
   loss, such as a write path that never appends. MusicBrainz has no per-table producer count
   for child rows, so for those lists the delete-fraction cap is the count guard.
4. Compute the purge set once, into a temporary table:
   `CREATE TEMP TABLE stale ON COMMIT DROP AS SELECT * FROM loader_seen.discogs_<type>_stale(started_at)`
   (or `loader_seen.musicbrainz_<table>_stale`). The function refuses a list that is not intact
   with SQLSTATE `55000`, so a loader that forgot step 2 still cannot purge from an emptied list.
5. Keep `PURGE_MAX_DELETE_FRACTION`: refuse when `count(stale) / count(*)` reaches it.
6. Delete by the ids in `stale`, never by `updated_at`. That covers the graph rows first
   (`discogs-sql-loader`'s `purge_document_graph` and `_purge_delete` join `stale.updated_at < %s`
   today; they must join the temporary table instead), then the entity rows.
7. `SELECT loader_seen.start(loader, type)` in the same transaction. The list is restarted when
   the extraction settles for that type: purged, vetoed, or skipped by a guard. A skipped list is
   started in its own transaction, so the next extraction has an intact one.

`<list>_stale(started_at)` returns the rows with `updated_at < started_at` **and** no key in the
list since `started_at`. The age test keeps the old purge's meaning for rows the extraction wrote:
a changed or new row survives even if a path forgot to append it. For Discogs, the anti-join
reads only `data_id`, through an index-only scan of the primary key (864 MB on lux, against
16 GB of heap). A reload that no longer touches unchanged rows leaves their pages all-visible.
Only the few candidates the anti-join leaves are read from the heap for the age test. On the
200k sample this read 6.8k buffers where a heap scan read 33k.

**Temporary space.** The anti-join and the distinct count hash a whole list. At lux's 64 MB
`work_mem`, measured at 5M keys and run serially (the worst case), they take 4-5 s with 198 MB of
temp and 3.4 s with 110 MB. For lux's releases that scales to about 20 s with 0.8 GB, and 13 s
with 0.45 GB. Both are freed when the query ends. `SET LOCAL work_mem = '256MB'` in the purge
transaction kept the 5M-key anti-join in memory. The MusicBrainz relationships purge also reads
the 4 GB heap and hashes the key of each of its 30M rows (about 3 minutes, scaled from 1.75 s
for 300k).

### Shadow mode

Before switching, each loader runs **one full reload in shadow mode**:

- It keeps the touch and the `updated_at` purge exactly as they are, and also appends.
- At each purge, before the old delete, it calls `loader_seen.<list>_shadow(started_at)` and logs
  every column. It never deletes from the new set.
- Then it restarts the list (`loader_seen.start`) as in seen mode.

`<list>_shadow` compares the two purge sets in one pass:

| Column | Meaning |
| --- | --- |
| `intact` | Whether the list is intact for this extraction. A shadow reload whose list is not intact proves nothing: rerun it. |
| `total_rows` | Rows in the reconciled table. |
| `touch_purge` | The old purge set, `updated_at < started_at`. |
| `seen_purge` | What the seen purge would delete once the touch is gone. Without the touch an unchanged row's `updated_at` predates the extraction, so this is every row not in the list. |
| `refreshed_not_seen` | Rows the extraction refreshed that the list lacks. After the switch they would be deleted while live. **Any one of them blocks the switch.** |
| `seen_not_refreshed` | Rows in the list that were not refreshed. The old purge deletes them and the new one keeps them. |

Each count has a sample of up to 20 ids (`p_sample`). The switch needs `intact`,
`refreshed_not_seen = 0`, and `touch_purge = seen_purge`, with every `seen_not_refreshed` row
explained, all recorded with counts on a real reload, **and operator approval**. After the
switch, the loader stops touching unchanged rows and purges from `<list>_stale`. Dropping
`idx_<table>_updated_at` is a separate database-schema change, once nothing else reads it. The
stale function does not need it.

### MusicBrainz: the no-op check

`musicbrainz-sql-loader` has no hash gate. Its entity, relationship and link upserts rewrite
every conflict, so a reload costs as much as the first load. The measured lux load wrote 3.6M
relationship updates for 30M rows, because relationships seen from both endpoints are written
twice in one load. A seen list removes the reason to rewrite. The upserts also have to stop
rewriting, and how they skip matters:

| Reload of unchanged rows, per row | Time | WAL | Dead tuples |
| --- | --- | --- | --- |
| Relationships: upsert that refreshes `updated_at` (today) | 74 µs | 2,244 B | 1 |
| Relationships: `ON CONFLICT DO UPDATE ... WHERE ended IS DISTINCT FROM`, plus the append | 65 µs | 412 B | 0 |
| Relationships: `UPDATE ... WHERE` changed, `INSERT ... ON CONFLICT DO NOTHING`, plus the append | 101 µs | 3.5 B | 0 |
| Entities (2.3 KB rows): upsert (today) | 74 µs | 2,832 B | 1 |
| Entities: `ON CONFLICT DO UPDATE ... WHERE (columns) IS DISTINCT FROM (EXCLUDED columns)` | 69 µs | 1,198 B | 0 |
| Entities: `UPDATE ... WHERE (columns) IS DISTINCT FROM (...)`, then `INSERT ... ON CONFLICT DO NOTHING` | 117 µs | 0.3 B | 0 |

`ON CONFLICT DO UPDATE ... WHERE` skips the update but still **locks** the conflicting row. The
lock writes the tuple's `xmax`, so it dirties every heap page, and each page is logged whole on
its first change after a checkpoint. A plain `UPDATE` locks only the rows its `WHERE` keeps, and
`ON CONFLICT DO NOTHING` locks none. So the lock-free form writes almost nothing, at about 40-60%
more statement time in this bench. That time does not include the 67 GB of WAL a 30M-row
relationship reload writes today, or the vacuum of 30M dead tuples. Recommended shapes:

- **Relationships:** `UPDATE musicbrainz.relationships SET ended = $ended, updated_at = NOW() WHERE
  musicbrainz.relationship_key(<columns>) = musicbrainz.relationship_key(<values>) AND ended IS
  DISTINCT FROM $ended`. The key expression must be spelled exactly as `relationships_key`
  declares it, so the index serves the lookup. Then `INSERT ... ON CONFLICT
  (musicbrainz.relationship_key(...)) DO NOTHING`, then the append.
- **External links:** `INSERT ... ON CONFLICT (mbid, entity_type, service_name, url) DO NOTHING`
  (the key is every column), then the append.
- **Entities:** `UPDATE musicbrainz.<entity> SET ..., updated_at = NOW() WHERE mbid = $mbid AND
  (<columns>) IS DISTINCT FROM (<values>)`, then `INSERT ... ON CONFLICT (mbid) DO NOTHING`. The
  `identity_link_events` CTE keeps its `old` read and records an event only when the update or
  the insert returned a row whose Discogs id differs from the old one. An unchanged entity
  returns no row and writes no event. The identity ledger's statement-level capture trigger on
  `musicbrainz.releases` then sees no changed row.
- `jsonb` comparison is semantic (key order does not matter), so `IS DISTINCT FROM` over `data`
  is a true no-op check.
- Two messages that insert the same new child row concurrently both end in `DO NOTHING` after the
  first commits. If the second carried a different `ended`, its value waits for the next reload.
  Both endpoints of a relationship come from one extraction, so the two carry the same value.
- The MusicBrainz entity tables are not purged today, so they need no list. If an entity purge
  is added later, it gets a list of its own here, keyed on `mbid`.

### Measured

Each run used a 200k-row releases sample shaped like lux's (toasted documents, the full schema's
13 indexes and triggers), PostgreSQL 18. Writes were in the loader's 100-id batches, one
transaction each, after a `CHECKPOINT`, so every page is logged whole on its first change, as it
is over an hour-long reload under lux's 5-minute `checkpoint_timeout`.

| Unchanged reload of 199k releases | Time a row | WAL a row | Updates | HOT | Dead tuples |
| --- | --- | --- | --- | --- | --- |
| Touch (`UPDATE ... SET updated_at = NOW()`) | 197-230 µs | 7.75-8.1 KB | 199k | 0 | 199k |
| Seen-list append | 14-18 µs | 0.4-1.8 B | 0 | 0 | 0 |

| Purge on the 200k sample | Time | Temp |
| --- | --- | --- |
| `loader_seen.status` (distinct count) | 0.06 s | 1.6 MB |
| `loader_seen.discogs_releases_stale` (1,000 rows gone upstream, all found) | 0.07 s | none |
| `loader_seen.discogs_releases_shadow` (`touch_purge` = `seen_purge` = 1,000, differences 0) | 0.5 s | 7.7 MB |

Scaled to lux's 19.6M releases, the touch is 64-75 minutes and about 150 GB of WAL a month,
against 5-6 minutes, about 8 MB of WAL, and an 870 MB unlogged list for the seen list. The audit
measured the touch at 196 µs and 6.5 KB a row on lux itself.

### Upgrade, rollout and rollback

All of it is additive: a new schema, unlogged tables, and functions, plus one new function in
`musicbrainz`. It takes no lock on an existing table and reads no data. A reapply is a no-op.
The first extraction that began before the upgrade has no intact list, so a seen-mode purge would
skip it and a shadow reload would report `intact = false`. The rollout goes expand (this schema),
then shadow (each loader, one full reload), then switch (each loader, operator approval), then
contract (drop `idx_<table>_updated_at` if nothing reads it, in a separate change).

Rollback is per loader and by configuration: it touches again and purges by `updated_at`. The
first purge after switching back must follow a reload that ran with the touch. A reload without
the touch leaves every unchanged row looking stale, and the delete-fraction cap is then all that
stands between it and the table. The schema's own rollback is `SEEN_LIST_ROLLBACK_STATEMENTS`,
which drops the `loader_seen` schema and `musicbrainz.external_link_key`. Nothing else reads them,
so dropping them loses only the current reload's evidence, as a crash would.

### What each loader implements

`discogs-sql-loader` (`gm-discogs-sql-loader-g77f`):

- Probe at startup for `loader_seen.lists`, the four Discogs lists, and the functions, and run in
  touch mode if any is missing. Add a mode setting `touch | shadow | seen`, defaulting to touch,
  then shadow once this schema is deployed.
- Shadow and seen: append every processed id in `_process_batch` and in `persist_record`, in the
  write transaction.
- Shadow: keep the touch and the `updated_at` purge, log `discogs_<type>_shadow(started_at)` at
  every purge, then `loader_seen.start`.
- Seen: drop the touch, keep the backfill UPDATEs, and purge as in "The purge": intact check, count
  guard against `record_counts`, the stale temporary table, the delete-fraction cap,
  `purge_document_graph` and the entity `DELETE` by id, then `loader_seen.start` in the same
  transaction. A not-intact list or a failed count guard is recorded like a dead-letter veto.
- Tests on real PostgreSQL: shadow equality, a crash that empties the list purges nothing, a
  partial list below the guard purges nothing, live rows survive every failure test, and WAL and
  dead tuples are measured before and after the switch.

`musicbrainz-sql-loader` (`gm-musicbrainz-sql-loader-3osm`):

- The lock-free no-op upserts above, for the four entity tables, relationships, and external
  links. They need no list for the entities, and they are worth taking on their own, since they
  stop the entity rewrite.
- The same probe and mode setting. Append both child lists' keys in each message's transaction.
- The four-signal purge, unchanged in when it runs. In shadow mode it logs
  `musicbrainz_relationships_shadow` and `musicbrainz_external_links_shadow`. In seen mode it
  checks that both lists are intact, purges both tables from their stale sets under the
  delete-fraction cap, and calls `loader_seen.start` for both, in the purge's one transaction.
- Fold in the `_RELATIONSHIP_INSERT` comment correction already on the bead.
- The same real-PostgreSQL tests. This must land before MusicBrainz is enabled. No MusicBrainz
  reload has completed yet, so its shadow reload is the first one after this ships.

## Catalog identifiers, manufacturing credits, and release country

[ADR 0011](https://github.com/groovemap-music/design/blob/main/docs/adr/0011-catalog-identifiers-and-manufacturing-credits.md)
adds two PostgreSQL GIN indexes over the additive `identifiers` and `companies` blocks that
`discogs-ingestion` attaches to every Discogs `releases` event, a Neo4j `Company` node, the
`CREDITED_TO` manufacturing-credit edge, and a `Release.country` range index.

PostgreSQL gained `idx_releases_identifiers` on `data->'identifiers'` and
`idx_releases_companies` on `data->'companies'`, GIN indexes meant to serve analytical containment
queries over the two blocks. No such query was ever written: exact barcode and catalogue-number lookup
resolves through `provider_aliases` (see Identity above), and every other read of the blocks goes by
`data_id`. Both indexes, and `idx_releases_labels`, are retired and schema-init drops them
(see [Unread indexes retired](#unread-indexes-retired)). So are `idx_releases_genres` and
`idx_releases_media_families`: the search filters read `public.release_search`.

Neo4j gains `Company` — one manufacturing, mastering, or distribution credit party, unique on
`id` (the `company_id` constraint) — alongside the existing Artist, Label, Master, Release,
Genre, Style, Medium, MediaFamily, User, and Person nodes. The credit itself is a
relationship:

- `(:Release)-[:CREDITED_TO {role, role_category, source}]->(:Company)` — a manufacturing,
  mastering, or rights credit a catalog asserts about a release. `role` is the raw credit
  string and `role_category` its closed-vocabulary category, the same pattern
  `(:Person)-[:CREDITED_ON {role}]->(:Release)` already uses for a person credit; `source`
  names the asserting catalog, the same pattern `(:Release)-[:ISSUED_ON {qty, source}]->(:Medium)`
  above already uses. Like those two edges, `CREDITED_TO` is documented here rather than
  declared in `SCHEMA_STATEMENTS` — the source-specific graph enrichers write it, and this
  repository declares only the `Company.id` constraint it depends on.

`Release` also gains a `country` range index (`release_country`), backing an additive
`Release.country` property that the Discogs graph enricher writes from the release's country,
and an additive `Release.mb_country` property the MusicBrainz graph enricher writes on
releases it matches. `releases.data->>'country'` is already indexed in PostgreSQL
(`idx_releases_country`); this closes the same gap in the graph. See `SCHEMA_STATEMENTS` in
[`src/groovemap_schema/neo4j.py`](../src/groovemap_schema/neo4j.py) for the `company_id`
constraint and the `release_country` index.

Every index and constraint above is additive within persistence contract v1 — see
[the persistence compatibility contract](../contracts/persistence/).

## Release title search vector

catalog-api's search ranks every release whose title matches, because exact top results need a
rank for each. Ranking by `ts_rank(to_tsvector('english', COALESCE(data->>'title', '')), q)`
recomputes the vector from the document, which detoasts the whole `releases.data` per match: on
lux, 'love' matches 497k of 19.6M releases and costs 16.6 s first and 4.1 s repeated, 2.33M of
the route's 2.4M buffers (about 4.7 per match; the table carries 54 GB of toast).

`public.release_search (release_id VARCHAR PRIMARY KEY, title_tsv TSVECTOR NOT NULL)` stores
that vector, one row of about 86 bytes per release, under the GIN index
`idx_release_search_title_tsv`. A ranking reads the side table and joins `releases` only for the
rows that survive its LIMIT. `title_tsv` is exactly `RELEASE_TITLE_TSVECTOR`,
`to_tsvector('english', COALESCE(data->>'title', ''))`, the expression `idx_releases_fts`
indexes, so ranks and their order are unchanged. `idx_releases_fts` stays until catalog-api no
longer reads it.

**Why a side table.** `ADD COLUMN ... GENERATED ALWAYS AS (...) STORED` rewrites all 19.6M rows
under ACCESS EXCLUSIVE, for hours. A nullable column filled in batches avoids the long lock, but
it still writes a new version of every release into every index on `releases`. It also leaves the
ranking reading the wide `releases` heap: on the sample below, today's plan visits 0.85 heap pages
per match, against 0.38 for the side table. The side table is created empty and filled without writing a
single `releases` row.

**Keeping it current.** Triggers on `releases` maintain it, so no loader changes:

| Trigger | Fires | Does |
| --- | --- | --- |
| `release_search_capture_insert` | after each INSERT statement | upserts the inserted rows' vectors from the transition table |
| `release_search_capture_update` | after each row UPDATE that sets `data_id` or `data` | upserts the new vector, drops the old id's on a rename |
| `release_search_capture_delete` | after each DELETE statement | deletes the deleted rows' vectors |
| `release_search_capture_truncate` | after TRUNCATE | empties the table |

The update trigger is per row because only a row trigger can name columns. The loaders refresh
`updated_at` on every unchanged record, and backfill `media` and `gm_item_id`, without setting
`data`. A statement trigger would recompute, and detoast, every one of those rows. An upsert writes
only when the vector changed. The capture functions are SECURITY DEFINER, so a role that writes
`releases` needs no grant on `release_search`. Each one refuses to run on any table but
`public.releases`, and PUBLIC has no EXECUTE on them, so no role can attach one to a table of its
own and write or truncate `release_search` as the owner. There is no foreign key: it would make the
loaders' `TRUNCATE releases` fail.

**Locks.** Creating the four triggers takes SHARE ROW EXCLUSIVE on `releases`. Readers are not
blocked; writers wait. It is held for the catalog change only, 4 to 9 ms on the populated sample,
whatever the table's size. Like every init statement, it waits for an in-flight writer at most the
initializer's 2 s lock timeout per attempt. A reapply finds all four triggers present and takes no
lock. Nothing else in the change locks `releases` beyond a read's ACCESS SHARE. (gm-database-schema-1sle added a fifth trigger and five more columns; see
[Release search facet and filter attributes](#release-search-facet-and-filter-attributes).)

**Backfill.** Run `CALL public.release_search_backfill();` once, outside a transaction block, as the
schema owner. The initializer never runs it. It has two passes, each made of short committed
transactions:

1. Batches of `batch_pages` heap pages (default 1000) read by TID range, so the toast is read in
   the order it was written. Every 100 batches it reports progress; after an interruption,
   `CALL public.release_search_backfill(1000, <last page reported>)` resumes.
2. One read-only anti-join finds the releases still missing, and they are added in batches. An
   update that sets neither `data_id` nor `data` fires no trigger, yet it can move a row behind
   pass 1; a single snapshot sees every row once, wherever it is.

Each batch first takes SHARE on `release_search` through `release_search_backfill_lock()`. It
waits at most 500 ms per try and retries. That lock conflicts with the triggers' writes and with
nothing a reader takes. So a batch never waits on a trigger's uncommitted row, and no trigger
changes a vector between the batch's read and its commit. Without it, the backfill deadlocked
against a concurrent load, and so did the load. A load during a backfill therefore waits up to one
batch, about 0.35 s, per statement. Prefer a quiet window.

A procedure that commits can't pin its `search_path`, so it runs no SQL of its own. It only calls
three step functions that hold every statement and pin `search_path = pg_catalog, pg_temp`. A
`to_tsvector` or `->>` planted in a schema on the caller's path therefore can't take the place of
the real ones. PUBLIC has no EXECUTE on the procedure or its steps.

Afterwards, `SELECT * FROM public.release_search_drift();` returns `(0, 0, 0)`: no release
missing, no vector without a release, none stale. Its `stale` count recomputes every vector, so it
reads every document once, as pass 1 does.

**Measured.** On PostgreSQL 18.6, against a 2M-row Discogs-shaped sample: heap 1.25 GB, toast
4.79 GB (2.5 KB per row; lux has 2.75 KB), and 'love' in 51,144 titles. This is catalog-api's
release branch with its cap of 40:

| | Before (`idx_releases_fts`) | After (`release_search`) |
| --- | --- | --- |
| 'love': ranked-branch buffers | 194,535 (3.80 per match) | 19,327 (0.38 per match), 10.1× fewer |
| 'love': cold / warm | 9.92 s / 0.54 to 1.46 s | 0.74 s / 45 ms |
| 'rock' (9,020 matches): statement buffers, warm | 36,574, 196 ms | 8,083, 30 ms |
| a 66-match term: statement buffers, warm | 1,091, 5.1 ms | 874, 3.0 ms |

The backfill took 65 s for 2M rows with a warm OS cache and 97 s with every cache dropped, which
extrapolates to 11 to 16 minutes for lux's 19.6M. Pass 2 took 5 s, about a minute at lux scale.
At lux scale the side table holds about 1.6 GB of heap, 0.3 GB of GIN and 0.7 GB of primary key.

The triggers add to a 1000-row loader statement about 28 ms for a changed-document upsert (156 to
184 ms), 12 ms for an insert, and 12 ms for the stale-row purge. An `updated_at` refresh shows no
measurable change.

A backfill with loader-shaped writes running alongside it lost and kept nothing it should not.
Those writes were upserts with changed titles, `updated_at` refreshes, deletes and inserts. Drift
afterwards was `(0, 0, 0)`, and no statement failed. The writers' statements took p50 243 ms and at
most 773 ms during it, against 17 ms and 202 ms without it. The scripts, and how to rerun them,
are in [`docs/audits/2026-11-07-release-title-search-vector`](audits/2026-11-07-release-title-search-vector/README.md).

**Rollout and rollback.** The change is additive: apply the schema, run the backfill, check the
drift, then switch catalog-api's search statements to `release_search`. To roll back, first move
catalog-api back to `idx_releases_fts`, then run `RELEASE_SEARCH_ROLLBACK_STATEMENTS` from
`groovemap_schema.postgres` in order. They drop the triggers (with the same brief lock creating
them took), then the functions, the procedure and the table. No `releases` row is touched.

## Master title search vector

catalog-api's master search branch, its year-filtered form and the masters half of the decade
facet all match with `to_tsvector('english', COALESCE(data->>'title', ''))` over `masters.data`.
Every match then reads the master's heap row, a page of about nine whole documents. On lux,
'love' matches 71,692 of 2.6M masters, and the ranked branch reads 69,224 buffers for them (0.97
per match): 118 ms warm and 0.78 s cold. Masters are rarely toasted (188 MB of toast against 2.4
GB of heap), so the cost is the wide heap rather than detoasting.

`public.master_search (master_id VARCHAR PRIMARY KEY, title_tsv TSVECTOR NOT NULL, year TEXT)`
holds one narrow row per master, under the GIN index `idx_master_search_title_tsv`.
`title_tsv` is exactly `MASTER_TITLE_TSVECTOR`, the expression `idx_masters_fts` indexes, so
ranks and their order are unchanged. `year` is `MASTER_YEAR`, `data->>'year'` verbatim, as
text. catalog-api's `(year)::int` filter and its `'^[0-9]{4}$'` decade test therefore apply to
it unchanged, and no document value can make a capture fail, as a cast in a trigger could. It is
NULL only where the document has no year (6.9% of lux's masters). `idx_masters_fts` stays until
catalog-api no longer reads it.

**One implementation for both tables.** `release_search` and `master_search` are each declared
once in `groovemap_schema.postgres` as a `_SearchSideTable`: the entity table, the side table,
its key, its index and the carried columns with their expressions. Every statement in
[Release title search vector](#release-title-search-vector) is generated from that declaration:
the four capture triggers and their SECURITY DEFINER functions, the guarded trigger creation,
the backfill lock, steps and procedure, the drift check and the rollback. So everything said
there about triggers, locks, the backfill, `search_path` and privileges holds for `masters` as
written. With two carried columns, a capture upsert writes only when the vector or the year
changed, and the drift's `stale` count compares both. An upsert of an unchanged document
rewrites nothing.

Two engine changes from gm-database-schema-1sle hold here too (see [Release search facet and filter
attributes](#release-search-facet-and-filter-attributes)). Every statement reads a master's document
once rather than once per carried column, and the backfill's heap pass rewrites a row whose values
differ rather than skipping it, so it also repairs stale rows. The measurements below were taken
before both changes; neither adds work.

**Locks.** Creating the four triggers takes SHARE ROW EXCLUSIVE on `masters`. Readers are not
blocked; writers wait. On the populated 2.6M-row sample the whole statement took 8 to 25 ms
(six runs, timed at the client, so the lock is held no longer than that). It runs under the initializer's 2 s lock timeout per attempt,
and a reapply finds the triggers present and takes no lock on `masters`. Nothing else locks
`masters` beyond a read's ACCESS SHARE.

**Backfill.** Run `CALL public.master_search_backfill();` once, outside a transaction block, as
the schema owner, then check that `SELECT * FROM public.master_search_drift();` returns `(0, 0,
0)`. It works as `release_search_backfill()` does. On the
2.6M-row sample, about lux's size, it took 53 s with every cache dropped and 48 s warm, so expect
about a minute on lux. The drift check took 7 s (19 s without parallel workers). The side
table holds 228 MB of heap (91 bytes a row), 41 MB of GIN and 92 MB of primary key.

**Measured.** On PostgreSQL 18.6, against a 2.6M-row masters sample shaped like lux's
(`generate.py`): 2.5 GB of heap, stored documents p50 816 / p90 1640 / p99 2347 bytes against
lux's 771 / 1559 / 2438, and 'love' in 71,189 titles against lux's 71,692. Today's 'love' ranked
branch reads 74,702 buffers on the sample, against 69,224 on lux. These are catalog-api's
statements in `before.sql` and `after.sql`: the master branch with its cap of 40, the same branch
with `year_min = 1990`, and the decade facet's masters half.

| | Before (`idx_masters_fts`) | After (`master_search`) |
| --- | --- | --- |
| 'love' (71,189 matches): ranked-branch buffers | 74,702 (1.05 per match) | 26,987 (0.38 per match), 2.8× fewer |
| 'love': ranked, cold / warm | 6.64 s / 186 ms | 0.18 s / 48 ms |
| 'love': year-filtered branch buffers, warm | 89,877, 149 ms | 26,950, 40 ms (3.3× fewer) |
| 'love': decade facet masters half, cold / warm | 10,097 reads, 203 ms / 12,365 buffers, 36 ms | 4,249 reads, 37 ms / 4,066 buffers, 17 ms (3.0× fewer) |
| 'rock' (19,494 matches): ranked, cold / warm buffers | 1.41 s / 22,264 | 0.22 s / 14,492 (1.5× fewer) |
| 'dub' (2,818 matches): ranked, warm buffers | 3,398, 17 ms | 2,854, 8.5 ms (1.2× fewer) |

The ranked and year-filtered branches return the same 40 masters in the same order before and
after, for each term. The factor is smaller than release_search's 10×: masters are rarely toasted,
so a match cost about one heap page, not five. A common term now reads most of the side table's
29k pages, and a rare term still reads about one page per match. The larger gain is cold: those
pages are 228 MB of narrow rows instead of matches scattered over 2.5 GB of documents, and they
stay cached.

The triggers add to a 1000-row loader statement, warm, about 8 ms for an insert (75 to 83 ms),
16 ms for a changed-document upsert (63 to 79 ms), 14 ms for an unchanged one, which fires the
update trigger but rewrites no row, and 3.5 ms for the stale-row purge. An `updated_at` refresh
shows no measurable change. A backfill with `churn.sql` rounds running alongside it took 61 s and
ended with drift `(0, 0, 0)` and no failed statement. The writers' statements took p50 109 ms and
at most 864 ms during it, against 20 ms and 322 ms without it. The scripts are in
[`docs/audits/2026-11-08-master-title-search-vector`](audits/2026-11-08-master-title-search-vector/README.md).

**Rollout and rollback.** The change is additive: apply the schema, run the backfill, check the
drift, then switch catalog-api's master statements to `master_search` (gm-catalog-api-2jka).
For a term with more than 10,000 matches, the decade facet's masters half then counts a
different 10,000 masters: its LIMIT has no ORDER BY, and the side table is in a different
physical order. That sample is as arbitrary as today's. To roll back, first move catalog-api
back to `idx_masters_fts`, then run `MASTER_SEARCH_ROLLBACK_STATEMENTS` in order. They drop the
masters triggers, the functions, the procedure and the table. No `masters` row is touched, and
nothing of `release_search` is.

## Release search facet and filter attributes

The title vector made unfiltered ranking cheap, but the rest of catalog-api's search still read
`releases` for every title match. The genre, decade and media facets, and every filtered release
branch (year, genre, media, country), detoast `releases.data` once per match, and once more for
each key they read. On lux, the genre facet for 'love' reads 49,018 buffers for its 10,000 matches
(4.9 per match, 382 ms warm).

`release_search` now carries those inputs as well, so a facet or filtered branch reads only the
side table and its GIN index on `title_tsv`. Each column is exactly the expression catalog-api
evaluates today. None is typed or cleaned, so a clause moved onto the side table answers the
same for every row, odd values included, and no value can make a capture trigger, and with it a
loader write, fail.

| Column | Type | Value | catalog-api today | over `release_search` |
| --- | --- | --- | --- | --- |
| `genres` | JSONB | `data->'genres'` | `data->'genres' ?\| …`, `jsonb_array_elements_text(...)` | `genres` in their place |
| `year` | TEXT | `data->>'year'` | `(data->>'year')::int`, `~ '^[0-9]{4}$'` | `year` in its place |
| `country` | TEXT | `data->>'country'` | `data->>'country' = ANY(...)` | `country` in its place |
| `media_families` | JSONB | `media->'families'` | `media->'families' ?\| …`, `jsonb_array_elements_text(...)` | `media_families` in its place |
| `media_mediums` | JSONB | `jsonb_path_query_array(media, '$.items[*].medium[*]')` | `media IS NULL` | `media_mediums IS NULL` |
| | | | `jsonb_path_exists(media, '$.items[*] ? (@.medium == $m)', ...)` | `media_mediums ? m` |

`media_mediums` lists every value the path filter compares with `$m`: lax jsonpath unwraps one
level of array on both sides, so `?` on the list matches exactly the releases the path filter
matches. It is NULL exactly when `media` is, and `[]` for a block with no items. Year is TEXT, as
`master_search.year` is (gm-database-schema-nu0c), so the two halves of the decade facet stay alike.
An integration test compares every clause row by row, three-valued, over documents and media
blocks of every shape (scalars, nulls, nested arrays, missing keys), and the facets value by value.

**Keeping them current.** The insert, update and delete triggers write every column, from the
same rows they always read. One more trigger covers the write that changes none of `data_id` or
`data`: discogs-sql-loader's media backfill of hash-unchanged rows, an `UPDATE` that sets `media`
alone. `release_search_capture_update_media` fires per row `AFTER UPDATE OF media` and only `WHEN
(OLD.media IS DISTINCT FROM NEW.media)`. It rewrites the two media columns and reads nothing of
`data`. It sorts after `release_search_capture_update`, so when one statement sets both, the update
trigger has already written the media columns and this one finds nothing to change.

**Each document read once.** Every `->` or `->>` over a toasted `data` detoasts the whole document
again, so five carried values read each document four times. The triggers, the backfill and the
drift check therefore read entity rows through `(SELECT data_id, data #> '{}' AS data, ... OFFSET
0)`: `#> '{}'` hands back the detoasted document unchanged, and `OFFSET 0` keeps the planner from
inlining it into every reference. On the sample below, a 1000-page backfill batch fell from
150,384 buffers and 515 ms to 38,392 buffers and 263 ms. `master_search` gets the same.

**Upgrade.** A database at v0.11.0 holds `release_search (release_id, title_tsv)`, filled, under four
triggers. The init adds each column with `ALTER TABLE public.release_search ADD COLUMN IF NOT EXISTS
<column> <type>`: nullable with no default, so a catalog change under ACCESS EXCLUSIVE on
`release_search` alone, never `releases`. The initializer skips each once its column exists, so a
reapply takes no lock. The trigger statement finds four of its five triggers and recreates all five
in one transaction, under SHARE ROW EXCLUSIVE on `releases` (readers not blocked). The new columns
are NULL until the backfill runs.

The backfill's heap pass now upserts, rewriting a side row only when one of its values differs,
instead of skipping rows that exist. So `CALL public.release_search_backfill();` fills the new
columns on a populated table, and repairs any stale row. It still cannot overwrite a newer trigger
write: each batch reads after taking its SHARE lock, so it sees the entity row of every committed
trigger write, and a trigger still to run waits for the batch and writes after it.

Rollout: apply the schema, run the backfill, check `release_search_drift()` is `(0, 0, 0)` (its
`stale` count now compares every column), then move catalog-api's facets and filtered branches onto
the side table. Until then catalog-api reads `releases` as today. To roll back the columns alone,
move catalog-api back first. The columns can stay: nothing else reads them. The full rollback is
`RELEASE_SEARCH_ROLLBACK_STATEMENTS`, which now also drops the media trigger and its function.

**Measured.** On PostgreSQL 18, against a 500k-row Discogs-shaped sample with media blocks: heap and
toast 1.8 GB, 9.5 rows per heap page (lux: 9.2), 'love' in 12,704 titles, 'rock' in 2,309,
'paradise' in 1,136. All warm. Lux's 'love' has 497k matches, so its capped facets read 10,000.

| Statement, 'love' | `releases` today | `release_search` | Fewer buffers |
| --- | --- | --- | --- |
| Genre facet (first 10,000 matches) | 47,948 buffers, 178 ms | 5,487, 21 ms | 8.7× |
| Decade facet, releases half | 93,380, 248 ms | 6,239, 14 ms | 15× |
| Media facet | 8,962, 24 ms | 5,484, 11 ms | 1.6× |
| Filtered results branch (year, genre, media, country) | 45,630, 121 ms | 7,936, 13 ms | 5.7× |
| Filtered count branch | 43,471, 113 ms | 6,969, 9 ms | 6.2× |
| Genre facet over all 12,704 matches, no cap | not run (would read every document) | 7,025, 15 ms | |

'rock' and 'paradise' fall by the same factors (genre facet 11,300 to 2,085 and 5,604 to 1,080;
decade 19,231 to 2,085 and 9,336 to 1,080). The media facet falls least because `media` is stored
inline, not toasted. The filtered results, both counts, and the uncapped genre, media and decade
facets were identical over both tables for all three terms.

| Upgrade step, on the populated sample | Took |
| --- | --- |
| Each `ADD COLUMN` (ACCESS EXCLUSIVE on `release_search` only) | 0.8 to 1.1 ms; the first, 38 ms |
| Recreating the five triggers (SHARE ROW EXCLUSIVE on `releases`) | 3.8 ms (6.2 ms on a 1M-row run) |
| The backfill, filling five columns on 500k rows | 14.7 s, 0.28 s per 1000-page batch |
| A fresh v0.11.0 fill of the same rows, for comparison | 13.5 s |
| `release_search_drift()` afterwards | 13.7 s, `(0, 0, 0)` |

At 0.28 s per batch, lux's 2.08M heap pages make about 2,079 batches, about 10 minutes warm. Expect
more cold: fi4a's cold fill ran 1.5 times its warm one. A writer of `release_search` waits at most
one batch per statement. Every existing row gets a new version, so the side table grows by about
its own size (114 MB here, after a v0.11.0 table of 81 MB; lux's is 1.6 GB today). A plain VACUUM
makes the old versions reusable. With concurrent loader-shaped writes (changed documents, changed
genres and country, a media backfill, `updated_at` refreshes, deletes, inserts) during the
backfill, no statement failed and drift afterwards was `(0, 0, 0)`. A round of those writes took
p50 1.42 s and at most 1.75 s, against 0.27 s without the backfill.

The triggers' cost per 1000-row loader statement, against the same statement with user triggers
disabled: a changed-document upsert +45 ms (fi4a's title vector alone: +28 ms), an insert +29 ms, a
media backfill that changes the block +24 ms. A media backfill that rewrites the same block, and an
`updated_at` refresh, cost nothing measurable.

The scripts are in
[`docs/audits/2026-11-08-release-search-facets`](audits/2026-11-08-release-search-facets/README.md).

## Graph schema

The `graph` schema re-presents the catalog as relational vertex and edge projections matching
the graph the Neo4j enrichers build. Sixty-eight relations, declared in
[`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py): thirty-one
loader-written tables and thirty-seven read-only views over tables declared elsewhere in the
same module. The schema is additive within persistence contract v1:
[the persistence compatibility contract](../contracts/persistence/) records every relation
with its shape and its owner, and the text key rule as additive objects of
version 1.

**This repository declares every relation and writes rows into none of them.** An empty table
on a fresh database is the expected state, not a fault. `discogs-sql-loader` owns most of
them, `musicbrainz-sql-loader` owns the MusicBrainz half and co-owns the shared medium
vocabulary, `catalog-api` owns the personal-collection views, and
[`graph.release_degree`](#the-counter-degree-and-aggregate-relations) is the one relation
split across two owners. The contract names the owner of each. The schema also declares
[`graph.bootstrap_fill()`](#the-bootstrap-fill), which can write those rows on request, but
nothing calls it and applying the schema still writes nothing — and what it writes is not
authoritative.

Twenty of the tables replaced a view that computed the same rows on every read. Spike
gm-database-schema-9c8.1 measured those views and found every hot edge re-unnesting a JSONB
document per query, unable to carry an index, and — because a view cannot be probed from its
target end — reproducing a sequential scan on the traversal direction the ported Cypher uses
most. Spike gm-database-schema-9c8.2 Table 2 and Table 3 fix the shapes, keys, indexes, and
owners; this schema follows them and does not invent one. Seven further tables hold the
counters the graph enrichers compute in a post-import pass, which a graph declared over views
had nowhere to put. The twenty-eighth is `graph.artist_member_of`, the
[cross-provenance MEMBER_OF union](#the-member_of-union), and the twenty-ninth is
`graph.vertex_degree`, [the per-vertex degree](#the-per-vertex-degree) that orders frontier
expansion. Both are derived from the relations above them rather than from a document, and
both exist for [the shortest-path function](#the-shortest-path) that reads them. The thirtieth
and thirty-first are `graph.track_credited_on` and `graph.track_by_artist`,
[the track-level credits and performers](#track-credits-and-track-performers) the FastRP
embedding pipeline reads — never a phase 0 view, and additive rather than a replacement of
anything above.

The sixty-eight relations are unconditional on every supported PostgreSQL engine. Consumers
read them with ordinary SQL; graph pattern queries continue to use Neo4j.

Names are the contract. A vertex view is named for the Neo4j label it mirrors and an edge
view for the relationship type, lowercased and de-reserved: `:User` becomes `app_user`, the vertex
label ADR 0012 records for it, because `user` is reserved; and the overloaded `[:BY]`,
`[:ON]`, and `[:IS]` types become `by_artist`, `on_label`, `in_genre`, and `in_style`. Where
ADR 0012 names a label, its mapping table is the contract and this schema follows it.

That contract is enforced by the engine, not only by convention. `CREATE OR REPLACE VIEW`
may only append columns to the end of an existing view: PostgreSQL refuses to drop, rename,
reorder, or retype a column the view already exposes, and fails the statement outright rather
than replacing it. So adding a column to a view is the only change that is safe to ship on its
own. Renaming a view or a view column, removing one, changing its position, or widening its
type is a breaking change to the published contract and needs a coordinated migration under
the persistence contract's expand/migrate/contract rule — expand with the new shape alongside
the old, migrate readers, then contract — not an edit to the statement list here.

Changing a relation's *shape* is the one case the schema handles itself, and it is the only
place anything here drops anything. A relation that becomes a loader-written table is preceded
by a guarded migration: a `DO` block that reads `pg_class`, drops the view only if a view of
that name is still there, and does nothing otherwise. A fresh database drops nothing. A second
apply finds a table rather than a view and drops nothing either. `CASCADE` also cleans up
dependencies left by the retired experimental SQL/PGQ declaration. The four Discogs vertex
relations that stay views carry the same guard for the same reason, conditioned on their key
column still reading as `character varying`, which makes it self-healing from any half-applied
state.

The same rule binds the base tables underneath. PostgreSQL will not retype a column a view
reads, so once a graph view exposes a column, an `ALTER COLUMN ... TYPE` against it fails
while the view exists. The MusicBrainz provider-id widenings in `_MUSICBRAINZ_TABLES` are
gated on both the column still being narrow and no view depending on it, and emit a `NOTICE`
naming the dependent view instead of failing when it is; reaching that state needs the same
coordinated migration rather than a startup `ALTER`.

Discogs ids live inside JSONB documents as numbers while the catalog tables key on `data_id
VARCHAR`, so every id is read with `->>` and compared as text. Every unnest is guarded by a
`jsonb_typeof(...) = 'array'` check, because a malformed document would otherwise fail the
whole view rather than skip one row, and every element whose `id` is missing or `0` is
dropped — exactly what `graphinator` does before it writes an edge.

Two asymmetries in that projection are worth naming. The Discogs edge views unnest a JSONB
array and do not inner-join the vertex view for their target, so an edge may reference an id
no vertex row carries; the MusicBrainz relationship views do inner-join both entity tables,
so an edge appears only once both endpoints are loaded. Both are faithful to the enrichers
they mirror — `graphinator` merges a Discogs target node as it writes the edge, while the
MusicBrainz enricher only relates entities it has already ingested. And `graph.company`
resolves a company id that several credits spell differently by taking the lexicographically
smallest name (`DISTINCT ON` with a matching `ORDER BY`), where Neo4j's last-write-wins merge
would keep whichever credit was written last; the view's answer is stable and reproducible,
which the graph's is not.

One deliberate narrowness: these views trim with `btrim`, which removes spaces only, while
the Python enrichers use `str.strip()`, which removes every kind of whitespace. A value padded
with a tab or a newline — in `country`, in a normalized credit role, or in the fallback
`name:` company key — is therefore trimmed by the enricher but not by the view. Discogs and
MusicBrainz payloads pad with spaces in practice, so the two agree on real data; a document
that pads otherwise is the known gap.

### Neo4j type to relation mapping

This is the whole mapping between each Neo4j label or relationship type and the ordinary SQL
relation that re-presents it. See [the graph schema](#graph-schema) for the reserved words
handled by the relational names.

Vertex relations. The key column is what edge relations join to, and every one of them is
`text`, `uuid`, or `bigint` — never `character varying`; see
[the text key rule](#the-text-key-rule). "Shape" is `table` where a loader writes the rows and
`view` where the relation is a projection of a table written elsewhere.

Four of these relations also have a `<label>_vertex` view. `:Genre`, `:Style`, `:Label`, and
`:Artist` each get one that joins the relation below to its counter relation, so that the
counters `graphinator` writes onto those four nodes read as columns beside the same rows here.
The rows, the key, and every column in this table are unchanged by that; the projection only
adds columns. See
[the counter relations](#the-counter-degree-and-aggregate-relations).

| Neo4j label | Relation | Shape | Key column | Other columns |
| --- | --- | --- | --- | --- |
| `:Artist` | `graph.artist` | view | `artist_id` | `name`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Label` | `graph.label` | view | `label_id` | `name`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Master` | `graph.master` | view | `master_id` | `title`, `year`, `genres`, `styles`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Release` | `graph.release` | view | `release_id` | `title`, `year`, `country`, `genres`, `styles`, `media_families`, `gm_item_id`, `hash`, `updated_at`, `formats`, `catalog_number`, `gm_id` |
| `:Genre` | `graph.genre` | **table** | `name` | — |
| `:Style` | `graph.style` | **table** | `name` | — |
| `:Person` | `graph.person` | **table** | `name` (hashed, see [Keys over free text](#keys-over-free-text)) | — |
| `:Company` | `graph.company` | **table** | `company_id` (hashed, as above) | `name`, `discogs_label_id` |
| `:Medium` | `graph.medium` | **table** | `medium_id` | `family`, `label` |
| `:MediaFamily` | `graph.media_family` | **table** | `name` | — |
| `:User` | `graph.app_user` | view | `user_id` | `is_active`, `is_admin`, `created_at`, `updated_at` |
| (native identity) | `graph.catalog_item` | view | `item_id` | `kind`, `created_at` |
| (MusicBrainz artist) | `graph.mb_artist` | view | `mbid` | `name`, `sort_name`, `type`, `gender`, `begin_date`, `end_date`, `ended`, `area`, `begin_area`, `end_area`, `disambiguation`, `discogs_artist_id`, `updated_at`, `gm_item_id` |
| (MusicBrainz label) | `graph.mb_label` | view | `mbid` | `name`, `type`, `label_code`, `begin_date`, `end_date`, `ended`, `area`, `disambiguation`, `discogs_label_id`, `updated_at`, `gm_item_id` |
| (MusicBrainz release) | `graph.mb_release` | view | `mbid` | `name`, `barcode`, `status`, `release_group_mbid`, `discogs_release_id`, `media_families`, `updated_at`, `gm_item_id` |
| (MusicBrainz release group) | `graph.mb_release_group` | view | `mbid` | `name`, `type`, `secondary_types`, `first_release_date`, `disambiguation`, `discogs_master_id`, `updated_at`, `gm_item_id` |

The six name-keyed vertex relations are tables because their views were the most expensive
relations in the schema and could not carry an index. Each was a `SELECT DISTINCT` over a full
unnest of every release and every master to yield a few hundred rows, which is why a scan of
`masters` appeared in the label DNA plan even though that query has nothing to do with
masters. `graph.genre` and `graph.style` also carry a `GIN` trigram index on
`name`, which the six full-text query functions the coverage spike found need and which a view
cannot carry at all. `graph.person` had one too, retired with the PostgreSQL graph read (see
[Keys over free text](#keys-over-free-text)). The extension is created by the initializer and each index is guarded on
it actually being present, so a deployment whose role cannot create an extension loses trigram
search rather than the schema.

`graph.company`'s identity rule is the producer's and the table deliberately does not
recompute it: a whole Discogs id of at least one when the source supplies one, otherwise
`name:` followed by the name case-folded with inner whitespace collapsed and punctuation left
alone. PostgreSQL's `lower` only approximates Python's `casefold` — they disagree on the
German eszett and a handful of other characters — so the loader writes the rule's own answer
and the approximation retired with the view.

The four Discogs entity relations stay views: they are straight projections of an indexed
table and do not need materializing on read grounds. Each now publishes its key as
`data_id::text`, which retires the appended `<entity>_key` restatement the phase 0 views
carried. Each also appends `gm_id`, the native catalog identity ADR 0009 mints, read from
`provider_aliases` — the one table `catalog-api`'s `gm_id` projection job reads — through its
partial unique index on `(provider, entity_kind, external_id) WHERE valid_to IS NULL`. The
join is a single index probe, cannot multiply a row, and is a `LEFT JOIN` so an entity the
resolver has not reached yet is still a vertex. Exposing it here is what makes a cross-store
copy unnecessary.

`graph.release` also publishes `formats` and `catalog_number`, the two `:Release` properties
the graph writes from `data->'formats'[].name` and `labels[0].catno`. `catalog_number` was
written twice in the graph — by `graphinator` and again by `catalog-api`'s syncer — and
neither `user_collections` nor `user_wantlists` has a column for it, so the Discogs copy is
the one with a relational home.

`graph.app_user` deliberately omits `email` and every credential column: the Neo4j
`:User` node carries only an id, and a graph relation is the wrong surface on which to widen
personal data.

Edge relations. Every one exposes a stable key column set plus the source and target key
columns that join the vertex relations above. **Every edge table is indexed in both
directions**: the primary key serves the forward walk and a second index serves the reverse,
because the ported Cypher enters these edges from the target end as often as from the source.
A table indexed one way only reproduces the exact failure the views had. "Reverse index" is
that second index; the primary key is the key column set in the column before it. The four
edge relations keyed on free text have no primary key. The UNIQUE index that replaces it serves
the walk from the release or artist, a hash index serves `same_as` from the other end, and
`credited_to` and the two credit relations have no second index, as
[Keys over free text](#keys-over-free-text) sets out.

| Neo4j relationship | Relation | Shape | Key columns | Reverse index | Source → target | Source |
| --- | --- | --- | --- | --- | --- | --- |
| `(:Release)-[:BY]->(:Artist)` | `graph.by_artist` | **table** | `release_id`, `artist_id` | `(artist_id, release_id)` | `release_id` → `artist_id` | `releases.data->'artists'` |
| `(:Release)-[:ON]->(:Label)` | `graph.on_label` | **table** | `release_id`, `label_id` | `(label_id, release_id)` | `release_id` → `label_id` | `releases.data->'labels'` |
| `(:Release)-[:DERIVED_FROM]->(:Master)` | `graph.derived_from` | **table** | `release_id`, `master_id` | `(master_id, release_id)` | `release_id` → `master_id` | `releases.data->>'master_id'` |
| `(:Release)-[:IS]->(:Genre)` | `graph.in_genre` | **table** | `release_id`, `genre_name` | `(genre_name, release_id)` | `release_id` → `genre_name` | `releases.data->'genres'` |
| `(:Release)-[:IS]->(:Style)` | `graph.in_style` | **table** | `release_id`, `style_name` | `(style_name, release_id)` | `release_id` → `style_name` | `releases.data->'styles'` |
| `(:Master)-[:BY]->(:Artist)` | `graph.master_by_artist` | **table** | `master_id`, `artist_id` | `(artist_id, master_id)` | `master_id` → `artist_id` | `masters.data->'artists'` |
| `(:Master)-[:IS]->(:Genre)` | `graph.master_in_genre` | **table** | `master_id`, `genre_name` | `(genre_name, master_id)` | `master_id` → `genre_name` | `masters.data->'genres'` |
| `(:Master)-[:IS]->(:Style)` | `graph.master_in_style` | **table** | `master_id`, `style_name` | `(style_name, master_id)` | `master_id` → `style_name` | `masters.data->'styles'` |
| `(:Style)-[:PART_OF]->(:Genre)` | `graph.part_of` | view | `style_name`, `genre_name` | — | `style_name` → `genre_name` | releases and masters carrying exactly one genre |
| `(:Artist)-[:MEMBER_OF]->(:Artist)` | `graph.member_of` | **table** | `member_artist_id`, `group_artist_id` | `(group_artist_id, member_artist_id)` | `member_artist_id` → `group_artist_id` | `artists.data->'members'` and `->'groups'` |
| (`MEMBER_OF`, both provenances) | `graph.artist_member_of` | **table** | `member_artist_id`, `group_artist_id`, `source` | `(group_artist_id, member_artist_id)` | `member_artist_id` → `group_artist_id` | `graph.member_of` and `graph.mb_rel_artist_artist` |
| `(:Artist)-[:ALIAS_OF]->(:Artist)` | `graph.alias_of` | **table** | `alias_artist_id`, `artist_id` | `(artist_id, alias_artist_id)` | `alias_artist_id` → `artist_id` | `artists.data->'aliases'` |
| `(:Label)-[:SUBLABEL_OF]->(:Label)` | `graph.sublabel_of` | view | `sublabel_id`, `parent_label_id` | — | `sublabel_id` → `parent_label_id` | `labels.data->'parentLabel'` and `->'sublabels'` |
| `(:Person)-[:CREDITED_ON]->(:Release)` | `graph.credited_on` | **table** | `person_name`, `release_id`, `role` | `credited_on_key`, leading with `release_id`; `person_name` by hash | `person_name` → `release_id` | `releases.data->'extraartists'` |
| `(:Person)-[:SAME_AS]->(:Artist)` | `graph.same_as` | **table** | `person_name`, `artist_id` | `same_as_key`, leading with `artist_id`; `person_name` by hash | `person_name` → `artist_id` | `releases.data->'extraartists'` and `->'tracklist'[].extraartists` (and their `sub_tracks`) |
| (track credit — no Neo4j equivalent) | `graph.track_credited_on` | **table** | `person_name`, `release_id`, `track_ordinal`, `sub_track_ordinal`, `role` | `track_credited_on_key`, leading with `(release_id, track_ordinal, sub_track_ordinal)`; `person_name` by hash | `person_name` → `release_id` | `releases.data->'tracklist'` (xmltodict-wrapped; and its `sub_tracks`) |
| (track performer — no Neo4j equivalent) | `graph.track_by_artist` | **table** | `release_id`, `track_ordinal`, `sub_track_ordinal`, `artist_id` | `(artist_id, release_id, track_ordinal, sub_track_ordinal)` | `release_id` → `artist_id` | `releases.data->'tracklist'` (xmltodict-wrapped; and its `sub_tracks`) |
| `(:Release)-[:CREDITED_TO]->(:Company)` | `graph.credited_to` | **table** | `release_id`, `company_id`, `role`, `source` | `company_id` by hash | `release_id` → `company_id` | `releases.data->'companies'` |
| `(:Release)-[:ISSUED_ON]->(:Medium)` | `graph.issued_on` | **table** | `release_id`, `medium_id`, `source` | `(medium_id, release_id)` | `release_id` → `medium_id` | `releases.media` and `musicbrainz.releases.media` |
| `(:Medium)-[:IN_FAMILY]->(:MediaFamily)` | `graph.in_family` | view | `medium_id`, `family_name` | — | `medium_id` → `family_name` | `graph.medium` |
| (artist genre aggregate) | `graph.artist_genre` | **table** | `artist_id`, `genre_name` | `(genre_name, artist_id)` | `artist_id` → `genre_name` | `graph.by_artist` × `graph.in_genre` |
| (label genre aggregate) | `graph.label_genre` | **table** | `label_id`, `genre_name` | `(genre_name, label_id)` | `label_id` → `genre_name` | `graph.on_label` × `graph.in_genre` |
| `(:User)-[:COLLECTED]->(:Release)` | `graph.collected` | view | `collection_id` | — | `user_id` → `release_id` | `user_collections` |
| `(:User)-[:WANTS]->(:Release)` | `graph.wants` | view | `wantlist_id` | — | `user_id` → `release_id` | `user_wantlists` |
| (native ownership) | `graph.owns` | view | `owned_copy_id` | — | `user_id` → `item_id` | `owned_copies` |
| (MusicBrainz relationship) | `graph.mb_rel_<source>_<target>` | view | `relationship_id` | — | `source_mbid` → `target_mbid` | `musicbrainz.relationships` |

Three edges stay views, and Table 2 of the coverage spike says why in each case. `part_of` is
bounded by 757 styles times 16 genres, `in_family` by the media taxonomy, and `sublabel_of`
is read by nothing in `catalog-api`'s `api/queries/` at all — Table 2 says to materialize it
only when a caller appears, and none has. The personal-collection edges stay views because
`user_collections` and `user_wantlists` are real tables with real indexes; ADR 0012 phase 4
makes them views on purpose. `part_of` keeps its single-genre guard verbatim and now
inner-joins the style and genre vertex tables so an edge never points at a vertex row that is
not there; `in_family` projects `graph.medium` rather than re-unnesting both providers' media
blocks.

Two more properties of the edge tables are worth stating because they are deliberate.
**No edge table declares a foreign key.** A loader writes an edge in the same transaction as
the document it came from and may legitimately name an entity it has not ingested yet, exactly
as `graphinator` merges a target node as it writes the edge; resolution is the property
graph's job. And **`source` stays in the key of `credited_to` and `issued_on`**, with its own
index, precisely so `discogs-sql-loader` writing `source='discogs'` and
`musicbrainz-sql-loader` writing `source='musicbrainz'` do not collide and so each one's
source-scoped prune reaches only its own rows.

`graph.credited_on.role_category` is a generated column over
`graph.credit_role_category(role)` rather than a column a loader writes. Nine credits
functions read it and a loader that forgot to set it would produce a silent null rather than a
failure. The expression binds to the function at creation time, so re-rendering that function
from a newer runtime pin does not recompute stored rows; a taxonomy move is a backfill, which
is what it is in Neo4j too.

`graph.collected` also exposes `instance_id`, `folder_id`, `condition`, `rating`, and
`date_added`; its natural key is `(user_id, release_id, instance_id)`. `graph.wants` exposes `rating`
and `date_added` over a natural key of `(user_id, release_id)`. `graph.owns` also exposes
`artifact_id`, `collection_row_id`, and `acquired_at`.

`user_collections` and `user_wantlists` hold the raw Discogs release id as a `BIGINT` and
carry no foreign key to `releases`, so both edge views cast it to text and inner-join the
catalog. That cast is the join the whole graph turns on: `releases.data_id` is the Discogs id
as a string.

### MusicBrainz relationship edges

`musicbrainz.relationships` is polymorphic — one table holding every (source type, target
type) combination — and carries no foreign keys, so a row can name an mbid the loader has not
stored yet. Ordinary SQL consumers need typed relations whose rows resolve to both endpoints. The schema therefore declares all sixteen ordered
pairs over the four modelled entity types, named `graph.mb_rel_<source>_<target>` with
`release-group` spelled `release_group`:

`mb_rel_artist_artist`, `mb_rel_artist_label`, `mb_rel_artist_release`,
`mb_rel_artist_release_group`, `mb_rel_label_artist`, `mb_rel_label_label`,
`mb_rel_label_release`, `mb_rel_label_release_group`, `mb_rel_release_artist`,
`mb_rel_release_label`, `mb_rel_release_release`, `mb_rel_release_release_group`,
`mb_rel_release_group_artist`, `mb_rel_release_group_label`, `mb_rel_release_group_release`,
and `mb_rel_release_group_release_group`.

Each one filters on its own `(source_entity_type, target_entity_type)` pair and inner-joins
both endpoint tables, which is what drops the dangling rows. All sixteen are declared rather
than only the pairs some catalog happens to hold today, so the set of relations is a property
of the schema and not of the data loaded into it. Every one exposes `relationship_id`,
`source_mbid`, `target_mbid`, `relationship_type`, `begin_date`, `end_date`, `ended`,
`attributes`, and `raw_relationship_type`.

Until now nothing indexed that pair filter. `musicbrainz.relationships` carries a natural-key
constraint that guarantees uniqueness but leads with the source identifier, which is not a
useful access path for a filter on the endpoint types. Two indexes close it —
`(source_entity_type, target_entity_type, source_mbid)` and the mirrored
`(…, target_mbid)` — because a relationship is reached from its target as often as from its
source. `musicbrainz.artists (discogs_artist_id)` is the column the MusicBrainz read crosses
key spaces on and is already indexed.

**The two stores disagree about the relationship vocabulary, and the disagreement is closed
here.** `musicbrainz-sql-loader` stores the raw MusicBrainz string; the graph enricher maps it
to a Neo4j relationship type before it writes an edge. A query ported from Cypher asks for
`MEMBER_OF` and would find `member of band`. `graph.mb_relationship_type(text)` renders
`brainzgraphinator`'s `MB_RELATIONSHIP_MAP` verbatim — eight entries, pinned entry by entry in
the test suite — so `relationship_type` publishes the Neo4j name and `raw_relationship_type`
publishes the string the loader stored.

The enricher resolves an unmapped string to `None` and writes no edge at all. The relational
side cannot drop the row, because `musicbrainz.relationships` holds every relationship the
loader ingested rather than only the eight the enricher projects, so the mapped column is
`NULL` there and the raw string stays readable beside it. A consumer filtering on the mapped
name therefore sees exactly the edges Neo4j carries; one filtering on the raw string sees
everything.

| MusicBrainz relationship | Neo4j type |
| --- | --- |
| `artist rename` | `RENAMED_TO` |
| `collaboration` | `COLLABORATED_WITH` |
| `founder` | `FOUNDED` |
| `member of band` | `MEMBER_OF` |
| `subgroup` | `SUBGROUP_OF` |
| `supporting musician` | `SUPPORTED` |
| `teacher` | `TAUGHT` |
| `tribute` | `TRIBUTE_TO` |

### Credits, companies, and media

`graph.credited_on` carries `role` verbatim and `role_category` from the shared
credit-role taxonomy in `groovemap-runtime` (`common.credit_roles`). A view cannot call
Python, so the taxonomy is rendered into an `IMMUTABLE` SQL function,
`graph.credit_role_category(text)`, at statement-build time, from the runtime's own
`ROLE_CATEGORIES` data rather than a second copy of it. The rendered `CASE` reproduces
`categorize_role` exactly: an exact match on the lowered, trimmed role first, then a
fragment scan ordered longest-first globally across categories, so a generic fragment
declared in an earlier category cannot pre-empt a longer, more specific one declared later.
The function is `LANGUAGE plpgsql` with `SET search_path = pg_catalog, pg_temp`, not
`LANGUAGE sql`: it backs a stored generated column, so it runs once per credit row on every
insert, and a SQL function with a `FROM` clause is never inlined (154 us per call against
2.3 us, measured with a per-row value, since a constant argument folds at plan time). Its
name, signature, volatility and every result are unchanged, so `CREATE OR REPLACE` swaps the
body under the generated column without rewriting or recomputing a stored row.
`graph.medium_label(text)` is rendered the same way from the vendored media taxonomy, and
falls back to the id itself for a medium a newer producer taxonomy names. When the
`groovemap-runtime` pin moves, both functions move with it; nothing in this repository
restates a role or a label.

`graph.credited_to` takes `role_category` from the canonical companies block instead: ADR
0011 makes that the producer's mapping, fixed by conformance fixtures, and re-deriving it
here would make this schema a second, unverified implementation of those rules. A
pre-cutover record whose `companies` key still holds the raw Discogs list contributes
nothing, which is the intended reading — such a record is silent about company credits
rather than asserting it has none.

A company's identity follows the producer's rule: a whole Discogs id of at least one when
the source supplies one, otherwise `name:` followed by the name case-folded with inner
whitespace collapsed. PostgreSQL's `lower` approximates Python's `casefold` — they differ
for a handful of characters such as the German eszett — and punctuation is deliberately
left alone, so two spellings differing by a comma stay two companies a later reconciliation
can merge rather than one that cannot be taken apart again.

`:Medium` and `:MediaFamily` are shared across catalogs and each provider writes its own
`[:ISSUED_ON]` edge to them, so `source` is part of the `graph.issued_on` key rather than a
property, and the MusicBrainz side joins down to the Discogs release id the enricher keys
`:Release` on. Two format entries resolving to the same canonical medium — a 2xLP split
across two Discogs entries — are one edge whose `qty` is their sum, and an absent,
non-integer, or non-positive `qty` defaults to one.

`:Person` is keyed on the credit name, verbatim: `Person.name` is the Neo4j key, so folding
it here would key the vertex differently from the node it mirrors. The whole name is stored
and the key is enforced over its hash, because the name has no upper bound; see
[Keys over free text](#keys-over-free-text). `graph.person` reads both
`releases.data->'extraartists'` and `->'tracklist'[].extraartists` (and their `sub_tracks`,
gm-database-schema-ug3v) so a person credited only on a track, never on the release itself,
is still a `:Person` row rather than a `graph.track_credited_on` edge referencing a vertex this
relation never publishes.

### Track credits and track performers

Follow-up from gm-analytics-engine-ieu (maintainer decision 2026-09-25). `graphinator` has
never projected a track into Neo4j — `graph.credited_on` and `graph.by_artist` above are
release-level only — but the FastRP embedding pipeline in `analytics-engine` needs the credit
and performer edges Discogs states per track and sub-track. Spike gm-analytics-engine-ieu.2
sized the gap on the 2026-08 dump: full credit scope reaches ~96.5M edges against 51.0M
release-level, and track performers alone are 24,370,971 edges naming 1,271,244 artists beyond
the release's own credit. Companion bead gm-discogs-sql-loader-b2a writes the rows into the two
relations this bead declares; `graph.bootstrap_fill()` also fills them, from the same
`tracklist` and `sub_tracks` shape that loader reads, so an environment can be populated once
before that loader has run, exactly like every other loader-owned table (see
[the bootstrap fill](#the-bootstrap-fill)).

**Resolution mirrors what each source array already gives, exactly as the release-level pair
does.** `graph.track_credited_on` reads `tracklist[].extraartists` (and each track's
`sub_tracks[].extraartists`) — the same free-text credit shape `graph.credited_on` reads at
release level: a name, a role, and an id that is sometimes absent or wrong. It therefore never
stores that id, for the same reason `credited_on` does not: `person_name` is the key that joins
to `:Person`, and `graph.same_as` is the one relation that resolves a person to an artist id.
`graph.same_as` needs no new shape to serve the track-level case — it is keyed on
`(person_name, artist_id)`, not on where the credit was found, so a loader that also reads
track-level ids into it converges on the same row a release-level credit would produce; this is
additive to `graph.same_as`'s population, not a change to it. `graph.person` is extended the
same way, reading both credit sources, so a person credited only on a track is still a
`:Person` row rather than an edge referencing a vertex `graph.person` never publishes. `graph.track_by_artist` reads
`tracklist[].artists` (and `sub_tracks[].artists`), the same formal, id-bearing shape
`graph.by_artist` reads from `releases.data->'artists'`, most often naming a different artist
than the release's own credit on a various-artists compilation — so it stores `artist_id`
directly, exactly as `by_artist` does, with no name-based resolution step.

**`tracklist` keeps the raw xmltodict wrapper, unlike every field this schema reads at release
level.** `discogs-ingestion`'s `normalize_release` (`src/discogs/normalize.rs`) unwraps
`extraartists`, `artists`, `companies`, `genres`, `styles`, and every other release-level array
this schema reads into a plain JSON array before the document is stored — one child collapses to
a bare object under a singular key otherwise (`{"artist": {...}}`), several children are a real
array under it (`{"artist": [...]}`), which is the ordinary xmltodict shape a straight XML-to-JSON
conversion produces. `normalize_release` never recurses into `tracklist`, so it, each track's
`sub_tracks`, and a track's or sub-track's own `extraartists`/`artists` are still exactly that raw
shape in the stored document: `releases.data->'tracklist'` is `{"track": {...}}` for one track,
`{"track": [...]}` for several, never a bare JSON array. Reading that with the plain "is it an
array" guard `graph.by_artist` and `graph.credited_on`'s sources use sees an object, not an array,
and unnests nothing: a synthetic fixture built as a plain array would look correctly populated
while the same relation stayed silently empty against a real dump. `_xmltodict_array` is the guard
built for this shape: see its docstring in `src/groovemap_schema/postgres.py` for the four cases
it handles, matching
`discogs-ingestion`'s own `unwrap_container` case for case.

**Track identity is `(release_id, track_ordinal, sub_track_ordinal)`, not the dump's own
`position` string.** A heading entry's `position` is empty, and two entries can legitimately
share one, so a key built from it would silently drop the first case (filtered out as empty) and
collapse the second (two credits merged under one key). `track_ordinal` is `tracklist`'s own
1-based position after `_xmltodict_array` unwraps it, read with `WITH ORDINALITY` the same way
`graph.credited_to`'s `entry_position` already is; `sub_track_ordinal` is the sub-track's own
1-based ordinal within its parent's `sub_tracks`, or `0` for a credit on the track itself, because
a primary key column cannot be `NULL`. Both are stable for one dump's document, which is all a key
inside one row's projection needs. `track_position` is still carried, as a plain nullable column
rather than a key column, so a consumer that wants the dump's own string for display still can —
it is simply never filtered on and never assumed unique.

**Indexes are sized for the embedding pipeline's block reads.** Both tables carry the same
"indexed in both directions" shape every edge table in this schema does, and the release-led
direction leads with `release_id` (then the two ordinals), because the pipeline's dominant
access pattern is a block read walking release by release, not the person- or artist-led lookup
`credited_on`/`by_artist` serve. In `graph.track_credited_on` that direction is the
`track_credited_on_key` unique index itself; see [Keys over free text](#keys-over-free-text).
`graph.track_credited_on` also carries the
`(role_category, release_id, track_ordinal, sub_track_ordinal)` fan-out index `credited_on`
carries on `(role_category, release_id)`, for the categorized block reads spike
gm-analytics-engine-ieu.2 calls for — `role_category` is the same generated column, over the same
`graph.credit_role_category(role)`, so a track credit's category is computed by the identical
rule a release-level one is. `graph.track_by_artist` needs no equivalent, mirroring
`graph.by_artist`.

No Neo4j relationship type binds either relation, the same standing `graph.artist_genre` and
`graph.label_genre` already have. Both endpoints resolve to an existing vertex
(`:Person`/`:Release` and `:Release`/`:Artist`), so SQL consumers can join them without
reparsing source documents.

The `embedding_pipeline` role's `GRANT SELECT ON ALL TABLES IN SCHEMA graph` (see
[`embedding_pipeline`](#embedding_pipeline)) already covers both relations on the initializer's
next run — no grant list to update, which is the whole reason that grant is schema-wide rather
than an enumerated relation list.

### Fidelity notes

- `PART_OF` is projected only from a record carrying exactly one genre, because with two,
  nothing in the document says which genre a style sits under. This matches the enricher rule
  and applies to release and master documents alike.
- `member_of` and `sublabel_of` are `UNION`, not `UNION ALL`: Discogs states both relations
  from each end, and a reciprocal pair would otherwise assert the same edge twice.
- `DISTINCT` is used where a source array can repeat a reference — a release lists the same
  label once per catalogue number — and omitted where the source is a scalar.
- `year` is exposed as text because the indexes on `masters` and `releases` are on
  `(data->>'year')`; casting it in the view would defeat them.
- Base tables are schema-qualified so a view's meaning does not depend on the `search_path`
  in force when it was created.
- `ALTER COLUMN ... TYPE BIGINT` on the four `discogs_*_id` columns is now gated on the
  column still being narrow. PostgreSQL refuses to retype a column a view reads even when the
  requested type is the one it already has, and the graph schema exposes exactly those
  columns as the bridge between the MusicBrainz and Discogs halves of the graph.

### The text key rule

Every Discogs vertex and edge key in the `graph` schema is `text`; the keys of the
application-owned and MusicBrainz relations are `uuid` or `bigint`. That includes
`graph.collected.release_id` and `graph.wants.release_id`, which publish `data_id::text`, so a join
against `graph.release.release_id` needs no cast; the contract records the non-text keys under
`graph_schema.key_columns.types`. None is an appended restatement of another column. The four Discogs entity
tables key on `data_id VARCHAR`, so the original vertex views inherited that type and carried
an appended `text` restatement — `artist_key`, `label_key`, `master_key`, and `release_key` —
because `CREATE OR REPLACE VIEW` refuses to retype a published column. **Those four columns
are retired.** The loader-written tables are declared `text` from the start, and the four
Discogs vertex views now publish `data_id::text` as `<entity>_id` itself, so ordinary SQL
joins between Discogs vertices and edges compare one type throughout. A guarded migration drops and recreates each view when its key column still reads
as `character varying`; on a database that has already been migrated it does nothing.

The change is invisible to a consumer: psycopg returns `str` for both types, and the column
name and its position are unchanged. The persistence contract records the retirement under
`graph_schema.key_columns`.

### Keys over free text

PostgreSQL refuses a btree entry over 2704 bytes after compression, and it refuses the row, not
the index. A Discogs credit whose name compressed to 2888 bytes stopped the first SQL load on
`person_pkey` on 2026-11-04 (gm-database-schema-brim). Discogs bounds neither a credit's name
nor its role, so the release could not be stored at all, and the edge tables keyed on the same
text would have failed next. Truncating would have merged two people, so the whole value stays
in its column and the key no longer stores it.

**`graph.text_key(value)` is SHA-256 of the value's UTF-8 bytes**, 32 bytes whatever the input.
A collision would make `ON CONFLICT DO NOTHING` drop a real credit in silence, which rules out
a 32- or 64-bit hash, and SHA-256 is why that outcome is not a case to handle. Equality is byte
equality, the same as the deterministic collation the btree keys compared under.

**`graph.credit_key(person_name, role)` is `text_key` over the name's length, a colon, the name,
and the role.** The two credit relations key on it, so a credit costs one hash rather than two.
The length is what keeps `('ab', 'c')` and `('a', 'bc')` apart: without it the two would share a
key, and `ON CONFLICT DO NOTHING` would drop the second in silence. The function is one
expression, so the planner inlines it.

| Relation | Unique key (`<relation>_key`) | Hash index (`<relation>_<column>_hash`) | NOT NULL restored by the migration |
| --- | --- | --- | --- |
| `graph.person` | `text_key(name)` | none (retired) | `name` |
| `graph.company` | `text_key(company_id)` | none (retired) | `company_id` |
| `graph.credited_on` | `release_id, credit_key(person_name, role)` | none | none: declared by the table |
| `graph.same_as` | `artist_id, text_key(person_name)` | `person_name` | `person_name` |
| `graph.track_credited_on` | `release_id, track_ordinal, sub_track_ordinal, credit_key(person_name, role)` | none | none: declared by the table |
| `graph.credited_to` | `release_id, text_key(company_id), role, source` | none (retired) | `company_id` |

The natural keys are unchanged: the same rows are the same row and two rows that differed still
do. A primary key cannot hold an expression, so these six relations have a unique index instead.
Each unique index leads with the relation's fixed-size column, so it also serves that direction
and the old `_reverse` index retires into it. Where a consumer walks the other direction, that is
a hash index on the column itself, because `ON same_as.person_name = credited_on.person_name`
names the column. A hash index stores a 32-bit hash per entry and answers that unchanged; a btree
over `text_key` would serve only a query rewritten to hash its parameter.

The two credit relations have no such index, because no repository reads them by person. It would
cost more than a wasted write: a hash insert walks the bucket's overflow chain, so one value
repeated a million times cost 906 µs an insert against a btree's 6.7 µs, and `Traditional` heads
for about 386,000 track credits. `same_as` keeps its index, because the embedding pipeline's join
reads it.

**The person, company and `credited_to` lookups are retired with the PostgreSQL graph read**
(gm-database-schema-ntr5). `person_name_hash`, `company_company_id_hash`, `credited_to_company_id_hash`
and the trigram index `person_name_trgm` were built for a planned PostgreSQL read of person and company.
That read went away when `catalog-api` removed its PostgreSQL graph backend in October 2026 (see
[SQL/PGQ removal](#sqlpgq-removal)): person and company reads, autocomplete included, run on Neo4j. On
lux on 2026-11-16 none of the four had been scanned since the statistics were created, and no repository
reads these columns by `=`, `LIKE` or similarity: the loaders delete `credited_to` by `release_id` and
`source`, which leads the unique key, and every writer's `ON CONFLICT` uses `<relation>_key`. Dropping
them frees 2.12 GB (1.97 GiB) on lux: `credited_to_company_id_hash` 1,405 MB, `person_name_trgm` 357 MB,
`person_name_hash` 306 MB, `company_company_id_hash` 51 MB. Each keeps its statement's place as
`DROP INDEX IF EXISTS` (see [Unread indexes retired](#unread-indexes-retired)). The NOT NULL these columns
lost with the old primary key does not depend on the index: each `_FREE_TEXT_KEYS` entry declares its
lookup index and its NOT NULL restoration separately, so a database upgraded from the primary-key shape
still gets `person.name`, `company.company_id` and `credited_to.company_id` back as NOT NULL, with no
lookup index built.

`credited_on_role_category` moves from `(role_category, person_name)` to
`(role_category, release_id)` for the same reason. The trigram index on `graph.person.name` needed
no change for the key, since `pg_trgm` stores three-byte trigrams, not the value. It is retired with
the person lookup (above).

**Writers change nothing.** Every loader statement names its columns and uses a target-less
`ON CONFLICT DO NOTHING`, which fires on any unique index, so `discogs-sql-loader`'s
`VERTEX_COLUMNS` and `EDGE_COLUMNS` and its `_BOOTSTRAP_COLUMNS` mirror stay exact. An
`ON CONFLICT (name)` with a target would no longer infer an index, and none exists.

**A generated key column was the other candidate, and the measurement ruled it out.** Both were
loaded with 4,965,111 credited rows and 661,775 Zipf-distributed names on PostgreSQL 18, against
the old shape:

| `graph.credited_on` shape | Heap | Indexes | Total | Load |
| --- | --- | --- | --- | --- |
| v0.6.0, btree primary key | 380 MB | 789 MB | 1169 MB | 137 s |
| Stored generated `bytea` key columns | 696 MB | 1361 MB | 2057 MB | 255 s |
| **Expression unique index, as shipped** | 380 MB | 929 MB | 1309 MB | 205 s |

A stored column also has to be added by rewriting the table under `ACCESS EXCLUSIVE`, on a
relation that reaches 147M rows across the two credit tables, to hold a value nothing reads.

**One hash and no person index cut the credit relations by about a third.** v0.6.3 against v0.6.2,
per million rows on PostgreSQL 18, five interleaved pairs on each relation, on a laptop other
containers were using:

| Relation | Key | All indexes | WAL | Load, median | Paired gain |
| --- | --- | --- | --- | --- | --- |
| `credited_on`, v0.6.2 | 168 MB | 256 MB | 609 MB | 47.4 s | |
| `credited_on`, v0.6.3 | 93 MB | 146 MB | 412 MB | 35.7 s | 7.8 s, faster in 4 of 5 |
| `track_credited_on`, v0.6.2 | 194 MB | 315 MB | 674 MB | 46.9 s | |
| `track_credited_on`, v0.6.3 | 140 MB | 227 MB | 489 MB | 34.7 s | 9.6 s, faster in 5 of 5 |

At 51.0M and 96.5M rows that takes all the indexes on the two relations from 42.4 GB to 28.7 GB,
and removes about 27 GB of WAL from a full load. The keys and person indexes alone go from 31.5 GB
to 17.8 GB, or 10.5 GB once rebuilt, because a key built over loaded rows is packed: 56 MB and
82 MB per million rows. Index sizes and WAL were the same on every run.

**The query plans keep their shape.** On the same data, against the v0.6.0 shape:

| Query | v0.6.0 | Now |
| --- | --- | --- |
| Credits of one person | Index Only Scan | Seq Scan: no index leads with the person |
| Credits on one release | Index Scan on `_reverse` | Index Scan on `_key` |
| `same_as` by person | Index Only Scan | Index Scan on the hash index |
| Person to artist credit join | Nested Loop over indexes | Nested Loop over indexes |
| `analytics-engine` credited-artist edges | Seq Scan, Memoize, 6.8 s | Seq Scan, Memoize, 5.2 s |
| Releases of a credit category | Seq Scan, 1.6 s | Seq Scan, 1.5 s |

The one real cost is a person-led read of a credit relation, which is now a sequential scan.
Nothing reads `graph.credited_on` that way today, since the person queries run on Neo4j. If they
move here, add `(graph.text_key(person_name), release_id)` and have that query hash its parameter.

#### What the audit found

Every btree index in the schema with a text member was read from `pg_index` on a real engine.
"Fixed" means the value may now be any length.

| Column | Finding |
| --- | --- |
| `graph.person.name`; `person_name` and `role` on `graph.credited_on` and `graph.track_credited_on`; `graph.same_as.person_name` | **Fixed**, above. Free text with no bound. |
| `graph.company.company_id`, `graph.credited_to.company_id` | **Fixed**, above. A numeric Discogs id, or `name:` plus the folded free-text name when the source has no id. |
| `idx_artists_name`, `idx_labels_name`, `idx_masters_title`, `idx_releases_title`, `idx_mb_artists_name`, `idx_mb_labels_name` | **Fixed**: hash indexes now. The 2026-11-01 masters dump tops out at 352 bytes of title and 242 of artist name, which suggests a field limit, but that dump is one of four and the failing credit shows Discogs text can pass the limit. No query in the organisation orders or ranges on these, so the hash index keeps everything they serve. |
| `graph.credited_to.role` | Safe: Discogs' `entity_type_name`, a closed list `common.company_role_vocabulary` maps. |
| `genre`, `style`, and every `genre_name`, `style_name`, and `insights.*` genre or style column | Safe: Discogs' closed vocabularies. The same dump holds 16 genres of at most 26 bytes and 756 styles of at most 27. |
| `graph.media_family.name`, `graph.medium.medium_id`, `graph.issued_on.medium_id` | Safe: rendered from the media taxonomy, a closed list. |
| Every `*_id`, `graph.vertex_degree.key`, `data_id` | Safe: numeric ids, or the closed vocabularies above for a genre or style vertex. |
| `role_category`, `source`, `relationship_type`, `kind`, `status` | Safe: closed vocabularies or literals this schema or its writers state. |
| `idx_releases_country`, `idx_masters_year`, `idx_releases_year` | Safe: a closed country list and a date fragment. The two year indexes are retired since (gm-database-schema-ntr5). |
| `public.provider_aliases.external_id` | **Measured, and left a btree**: the longest real value is 758 bytes. See [the two keys that stay btrees](#the-two-keys-that-stay-btrees). |
| `musicbrainz.external_links.url` | **Measured, and left a btree**: MusicBrainz's own unique index bounds it, and the largest real URL stores at 2,252 bytes. Same section. |
| `Person.name` in Neo4j | Not this limit. The `person_name` constraint's RANGE index took 8,160 bytes and refused 12,000 on the integration image, against values Neo4j does not compress. |

#### The two keys that stay btrees

gm-database-schema-bmxc measured the two keys the audit left open, across every value in the public
dumps, and left both as they are. Every real value fits its key, and moving them means a strict
release order across three repositories for a value no dump contains. Neither key changed, so no
writer changes and a database needs no upgrade.

| Key | Source | Values | Largest real value | Largest the key accepts |
| --- | --- | --- | --- | --- |
| `external_id`, `matrix` | Discogs 2026-11-01, 19,575,942 releases | 14,654,067 | 758 bytes | 2,677 bytes |
| `external_id`, `catalog_number` | same | 19,402,462 | 138 bytes | about 2,670 bytes |
| `external_id`, `barcode` | same | 6,707,375 | 241 bytes | about 2,670 bytes |
| `external_id`, MusicBrainz barcode and catalogue number | `VARCHAR(255)` upstream | not measured | 1,020 bytes at most, by schema | about 2,670 bytes |
| `url` | MusicBrainz 20261104-002222, `url` table | 22,939,582 | 3,046 bytes raw, 2,252 stored | 2,621 bytes |

Values are sized after the normalization `common.identifiers` applies. "Largest the key accepts" is
incompressible text on PostgreSQL 18 through the writers' own statements, found by bisection: a
`matrix` alias of kind `release`, and a `release-group` link with a 40-byte `service_name`. A longer
provider or service name takes that many bytes off, which is the "about" above. The 500 longest URLs
and the 433 matrix values of 200 bytes or more then went through the same statements into the real
schema, and none was refused. The MusicBrainz table is a superset of what the loader sees, because
it also holds URLs no entity links to.

**`external_id` is a measurement, not a bound.** Only 10 of the 14.65M matrix values pass 512 bytes.
Discogs does not cap the field: among the types that mint no alias, one value reaches 3,629 bytes,
which is 19 once its padding collapses, and another holds 1,837 bytes of real text.
The credit list that stopped the first load compressed from 4,159 characters to 2,888 bytes, so
matrix text at that ratio needs about 3,900 characters to reach this key's limit, five times the
longest in the catalogue.

**`url` is bounded upstream, with a small gap.** MusicBrainz declares `CREATE UNIQUE INDEX
url_idx_url ON url (url)`, the same btree limit, so a URL it holds fits a one-column key. That index
refuses an incompressible 3,000-byte URL on PostgreSQL 18, which is why one cannot arrive here, and
it is how the 3,046-byte URL exists: that one compresses to 2,252. This key is four columns wide, so
it takes 2,621 incompressible bytes against the 2,692 the one-column index takes. Only a URL storing
between those two sizes could be held upstream and refused here, and the largest of 22.9M stores 369
bytes short of that.

Reopen either key if an `index row size` error names `idx_provider_aliases_provider_entity_kind_external_id`
or `external_links_mbid_entity_type_service_name_url_key`, if an `external_id` passes 2,000 bytes, or
if a stored URL passes 2,500. These two read-only queries answer that:

```sql
SELECT provider, max(octet_length(external_id)) FROM provider_aliases GROUP BY provider;
SELECT max(pg_column_size(url)) FROM musicbrainz.external_links;
```

Moving a key is not the swap above, because both are named by `ON CONFLICT` targets and a named
target fails outright once its index is gone. Each of these was run against PostgreSQL 18:

- **`provider_aliases`** has two such writers, `common.identity` and `catalog-api`'s `api/reattach.py`.
  Both are `DO NOTHING`, so they can go target-less first, which works on either shape. Every
  deployed writer must be moved before the schema step. That step adds a unique index on
  `(provider, entity_kind, graph.text_key(external_id)) WHERE valid_to IS NULL` and a hash index on
  `external_id`, and drops the old key. `catalog-api`'s `api/projection.py` pages with
  `external_id > %s ORDER BY external_id`, which a hash index cannot serve, so it also needs
  `(entity_kind, external_id) WHERE provider = 'discogs' AND valid_to IS NULL`, whose values are
  numeric.
- **`external_links`** cannot go target-less, because `DO UPDATE` requires a target. The order is
  three steps: add the unique index over `graph.text_key(url)` beside the old key, move
  `musicbrainz-sql-loader` to `ON CONFLICT (mbid, entity_type, service_name, graph.text_key(url))`,
  then drop the old key.

After either move, rolling back to an older writer needs the old index, which cannot be rebuilt once
a long value is stored.

#### Upgrading an existing database

Schema init does it: run the new image once with the loaders stopped. Stop the writers because
`CREATE INDEX` takes a lock that blocks them and the key swap takes `ACCESS EXCLUSIVE`. The swap
is one guarded transaction per relation, so it builds the new indexes, drops the primary key and
its old indexes, and commits or leaves the old key whole. It keys on the primary key's presence,
so a fresh database and a converged one skip it. The heap is not rewritten. The six name and
title indexes are dropped and rebuilt as hash indexes by the same run.

A database on v0.6.0 takes that swap straight to the one-hash credit keys. A database that already
has the two-hash keys, which is v0.6.1 or v0.6.2, needs a second step, because `CREATE UNIQUE INDEX
IF NOT EXISTS` keeps an index of the same name whatever it holds. One guarded transaction per credit
relation builds the new key, drops the old one, renames the new one into place, and drops the
person hash index. It keys on the old key's definition, so any other database skips it, and an
interrupted run leaves the old key whole for the next run to finish. On 1M rows it took 1.6 s on
`credited_on` and 1.8 s on `track_credited_on`, which suggests about 4 minutes at 147M rows; allow
longer once a build outgrows memory. Every pair unique under two hashes is unique under one, so no
row needs cleaning.

Every row already in the table satisfied the stricter old key, so a partly loaded database
migrates without cleaning anything, and the loader resumes where it stopped: a batch refused by
the old key rolled back whole and is still on the queue. On 2M `credited_on` rows the swap and
the category index took 14 s at the default `maintenance_work_mem`, so expect minutes on a
partial load and tens of minutes on the full 147M rows.

Rolling back is a code rollback. The new shape serves the old loaders unchanged, so an older
service image keeps working. An older schema init does not restore the primary keys, because
`CREATE TABLE IF NOT EXISTS` skips an existing table, and it does recreate the btree `_reverse`
indexes, which fails once a long value is stored. Pin schema init to this version or later once
one is.

A schema init from v0.6.1 or v0.6.2 run against the one-hash keys is harmless: `IF NOT EXISTS`
keeps the key, and it recreates the two person hash indexes, which the next v0.6.3 run drops.

#### After the first load: rebuild the credit keys

An index built while rows arrive in random order is left loosely packed, and one built over a
loaded table is not. Once the initial Discogs SQL load has finished (the `extraction_complete`
latch has fired and the loaders have drained), rebuild the two credit keys:

```sql
REINDEX INDEX CONCURRENTLY graph.credited_on_key;
REINDEX INDEX CONCURRENTLY graph.track_credited_on_key;
```

Run each as its own statement on its own connection, in `autocommit`: `CONCURRENTLY` cannot run
inside a transaction block. Do it once after the first full load, and again only after a reload that
rewrote a large share of the rows. Doing it on a partly loaded or empty table gains nothing, since
the rows that arrive afterwards loosen it again.

- **What it saves.** The audit's estimate at 147.5M credit rows is 14.7 GB of key index falling to
  9.6 GB (about 40%). Measured here on PostgreSQL 18, 1.5M `credited_on` rows loaded in random
  order: `credited_on_key` 84.8 B per row to 65.5 B (about 23%). Expect the lux saving between the
  two, and read it off `pg_relation_size` before and after.
- **Lock impact.** `CONCURRENTLY` takes `SHARE UPDATE EXCLUSIVE`: reads and writes continue, and
  only schema changes and vacuum on the table wait. In the measurement 255 writes ran during the
  rebuild, the slowest taking 94 ms, and the unique key still rejected a duplicate afterwards. Plain
  `REINDEX INDEX` blocks every write to the table and also virtually every read of it, not only
  reads that would use the index: the planner takes a lock on every index of a table it reads, so a
  sequential scan and a point read both wait behind the rebuild (both hit `lock_timeout` when
  reproduced). Whoever runs the plain form must stop readers as well as the loaders, or use
  `CONCURRENTLY`.
- **Time and room.** 3.6 s for `credited_on_key` at 1.5M rows. At 51M and 96.5M rows expect
  minutes to tens of minutes, longer once the build outgrows `maintenance_work_mem`; raise it for
  the session, for example `SET maintenance_work_mem = '2GB'`. The new index is built beside the old
  one, so keep free disk for the whole of one new key (about 3 GB for `credited_on_key` and about
  7 GB for `track_credited_on_key` at full scale) and do the two one after the other.
- **If it fails or is cancelled.** The old index stays in service. A leftover `INVALID` index named
  `<index>_ccnew` (the new one, half built) or `<index>_ccold` (the old one, not yet dropped) can
  remain. List them with
  `SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid AND indrelid IN ('graph.credited_on'::regclass, 'graph.track_credited_on'::regclass)`
  and `DROP INDEX CONCURRENTLY` each one before retrying. That query filters on `NOT indisvalid`, so
  a healthy database returns zero rows.
- **Check it.** After the rebuild the query above returns zero rows, and both keys are still
  `indisunique` and `indisvalid` (`SELECT indexrelid::regclass, indisunique, indisvalid FROM pg_index
  WHERE indexrelid IN ('graph.credited_on_key'::regclass, 'graph.track_credited_on_key'::regclass)`).
  Nothing else changes: the rows, the key definition and the `ON CONFLICT` target are the same, so no
  loader change is needed.

`credited_on_role_category` (the generated-column index) was not smaller after the rebuild in the
random-order measurement, so it is not part of this step. The `deployment` runbook should link here
for the step rather than copy it.

### The `graph.issued_on` key order

`graph.issued_on` is keyed `(release_id, source, medium_id)`. It was `(release_id, medium_id, source)`, and on lux
(PostgreSQL 18.6, 21.6M rows, 2026-11-09) that put `source` behind a column with 38 distinct values. `WHERE release_id = $1
AND source = $2` could not be a prefix lookup of that key: it was a skip-scan over every medium, and PostgreSQL costed it
above the same skip-scan on the smaller `issued_on_reverse (medium_id, release_id)`, so the planner chose the latter:
74 index searches, 333 buffers, 13.9 ms cold for one release. This is the per-release delete of
`musicbrainz-sql-loader` (`brainztableinator/_persistence.py`, source `musicbrainz`, 1,898,183 calls at a 3.08 ms mean
on lux); `discogs-sql-loader`'s `release_id = ANY($1) AND source = $2` delete, at 0.39 ms, is the other caller.
With both equality columns leading, the lookup is one search of a few buffers on the key itself. The key columns are
the same set, so every `ON CONFLICT (release_id, medium_id, source)` target still infers it. `credited_to` is not
affected: only `discogs` writes it on lux, and its key ends in `source` behind free-text members.

Upgrade path, in this order (it is a deployment step for the release carrying this change):

1. Before the upgrade, with the loaders still running, build the new key. This must run **outside a
   transaction** (autocommit; `CREATE INDEX CONCURRENTLY` refuses inside one, and so does a schema-init run wrapped in
   one), and needs about **1.6 GB of temporary disk** for the new index, which exists beside the old 1.5 GB key until
   step 3:

   ```sql
   CREATE UNIQUE INDEX CONCURRENTLY issued_on_pkey_new ON graph.issued_on (release_id, source, medium_id);
   ```

   Check it finished: `SELECT indisvalid FROM pg_index WHERE indexrelid = 'graph.issued_on_pkey_new'::regclass` must
   be `t`. A failed build leaves an INVALID index; the initializer drops and rebuilds that one rather than using it.
2. **Stop the loaders**, then run schema-init. Stop them even though the swap is short: it takes ACCESS EXCLUSIVE
   on `graph.issued_on`, and skipping step 1 turns it into a plain `CREATE UNIQUE INDEX`, a write-blocking build of the
   whole 21.6M-row table.
3. The initializer swaps the key with one `ALTER TABLE ... DROP CONSTRAINT issued_on_pkey, ADD CONSTRAINT issued_on_pkey
   PRIMARY KEY USING INDEX issued_on_pkey_new`, a catalog change (254 ms on a 24M-row local table, most of it removing
   the old key's file). Restart the loaders. A second run is a no-op.

Rollback is the same swap with the columns in the old order. `tests/integration/test_issued_on_key_order.py` runs the
blocking path, the pre-built path, the INVALID-leftover path and the rerun against a real PostgreSQL 18, and both
loaders' write shapes.

### Keys over free text

PostgreSQL refuses a btree entry over 2704 bytes after compression, and it refuses the row, not
the index. A Discogs credit whose name compressed to 2888 bytes stopped the first SQL load on
`person_pkey` on 2026-11-04 (gm-database-schema-brim). Discogs bounds neither a credit's name
nor its role, so the release could not be stored at all, and the edge tables keyed on the same
text would have failed next. Truncating would have merged two people, so the whole value stays
in its column and the key no longer stores it.

**`graph.text_key(value)` is SHA-256 of the value's UTF-8 bytes**, 32 bytes whatever the input.
A collision would make `ON CONFLICT DO NOTHING` drop a real credit in silence, which rules out
a 32- or 64-bit hash, and SHA-256 is why that outcome is not a case to handle. Equality is byte
equality, the same as the deterministic collation the btree keys compared under.

**`graph.credit_key(person_name, role)` is `text_key` over the name's length, a colon, the name,
and the role.** The two credit relations key on it, so a credit costs one hash rather than two.
The length is what keeps `('ab', 'c')` and `('a', 'bc')` apart: without it the two would share a
key, and `ON CONFLICT DO NOTHING` would drop the second in silence. The function is one
expression, so the planner inlines it.

| Relation | Unique key (`<relation>_key`) | Hash index (`<relation>_<column>_hash`) | NOT NULL restored by the migration |
| --- | --- | --- | --- |
| `graph.person` | `text_key(name)` | none (retired) | `name` |
| `graph.company` | `text_key(company_id)` | none (retired) | `company_id` |
| `graph.credited_on` | `release_id, credit_key(person_name, role)` | none | none: declared by the table |
| `graph.same_as` | `artist_id, text_key(person_name)` | `person_name` | `person_name` |
| `graph.track_credited_on` | `release_id, track_ordinal, sub_track_ordinal, credit_key(person_name, role)` | none | none: declared by the table |
| `graph.credited_to` | `release_id, text_key(company_id), role, source` | none (retired) | `company_id` |

The natural keys are unchanged: the same rows are the same row and two rows that differed still
do. A primary key cannot hold an expression, so these six relations have a unique index instead.
Each unique index leads with the relation's fixed-size column, so it also serves that direction
and the old `_reverse` index retires into it. Where a consumer walks the other direction, that is
a hash index on the column itself, because `ON same_as.person_name = credited_on.person_name`
names the column. A hash index stores a 32-bit hash per entry and answers that unchanged; a btree
over `text_key` would serve only a query rewritten to hash its parameter.

The two credit relations have no such index, because no repository reads them by person. It would
cost more than a wasted write: a hash insert walks the bucket's overflow chain, so one value
repeated a million times cost 906 µs an insert against a btree's 6.7 µs, and `Traditional` heads
for about 386,000 track credits. `same_as` keeps its index, because the embedding pipeline's join
reads it.

**The person, company and `credited_to` lookups are retired with the PostgreSQL graph read**
(gm-database-schema-ntr5). `person_name_hash`, `company_company_id_hash`, `credited_to_company_id_hash`
and the trigram index `person_name_trgm` were built for a planned PostgreSQL read of person and company.
That read went away when `catalog-api` removed its PostgreSQL graph backend in October 2026 (see
[SQL/PGQ removal](#sqlpgq-removal)): person and company reads, autocomplete included, run on Neo4j. On
lux on 2026-11-16 none of the four had been scanned since the statistics were created, and no repository
reads these columns by `=`, `LIKE` or similarity: the loaders delete `credited_to` by `release_id` and
`source`, which leads the unique key, and every writer's `ON CONFLICT` uses `<relation>_key`. Dropping
them frees 2.12 GB (1.97 GiB) on lux: `credited_to_company_id_hash` 1,405 MB, `person_name_trgm` 357 MB,
`person_name_hash` 306 MB, `company_company_id_hash` 51 MB. Each keeps its statement's place as
`DROP INDEX IF EXISTS` (see [Unread indexes retired](#unread-indexes-retired)). The NOT NULL these columns
lost with the old primary key does not depend on the index: each `_FREE_TEXT_KEYS` entry declares its
lookup index and its NOT NULL restoration separately, so a database upgraded from the primary-key shape
still gets `person.name`, `company.company_id` and `credited_to.company_id` back as NOT NULL, with no
lookup index built.

`credited_on_role_category` moves from `(role_category, person_name)` to
`(role_category, release_id)` for the same reason. The trigram index on `graph.person.name` needed
no change for the key, since `pg_trgm` stores three-byte trigrams, not the value. It is retired with
the person lookup (above).

**Writers change nothing.** Every loader statement names its columns and uses a target-less
`ON CONFLICT DO NOTHING`, which fires on any unique index, so `discogs-sql-loader`'s
`VERTEX_COLUMNS` and `EDGE_COLUMNS` and its `_BOOTSTRAP_COLUMNS` mirror stay exact. An
`ON CONFLICT (name)` with a target would no longer infer an index, and none exists.

**A generated key column was the other candidate, and the measurement ruled it out.** Both were
loaded with 4,965,111 credited rows and 661,775 Zipf-distributed names on PostgreSQL 18, against
the old shape:

| `graph.credited_on` shape | Heap | Indexes | Total | Load |
| --- | --- | --- | --- | --- |
| v0.6.0, btree primary key | 380 MB | 789 MB | 1169 MB | 137 s |
| Stored generated `bytea` key columns | 696 MB | 1361 MB | 2057 MB | 255 s |
| **Expression unique index, as shipped** | 380 MB | 929 MB | 1309 MB | 205 s |

A stored column also has to be added by rewriting the table under `ACCESS EXCLUSIVE`, on a
relation that reaches 147M rows across the two credit tables, to hold a value nothing reads.

**One hash and no person index cut the credit relations by about a third.** v0.6.3 against v0.6.2,
per million rows on PostgreSQL 18, five interleaved pairs on each relation, on a laptop other
containers were using:

| Relation | Key | All indexes | WAL | Load, median | Paired gain |
| --- | --- | --- | --- | --- | --- |
| `credited_on`, v0.6.2 | 168 MB | 256 MB | 609 MB | 47.4 s | |
| `credited_on`, v0.6.3 | 93 MB | 146 MB | 412 MB | 35.7 s | 7.8 s, faster in 4 of 5 |
| `track_credited_on`, v0.6.2 | 194 MB | 315 MB | 674 MB | 46.9 s | |
| `track_credited_on`, v0.6.3 | 140 MB | 227 MB | 489 MB | 34.7 s | 9.6 s, faster in 5 of 5 |

At 51.0M and 96.5M rows that takes all the indexes on the two relations from 42.4 GB to 28.7 GB,
and removes about 27 GB of WAL from a full load. The keys and person indexes alone go from 31.5 GB
to 17.8 GB, or 10.5 GB once rebuilt, because a key built over loaded rows is packed: 56 MB and
82 MB per million rows. Index sizes and WAL were the same on every run.

**The query plans keep their shape.** On the same data, against the v0.6.0 shape:

| Query | v0.6.0 | Now |
| --- | --- | --- |
| Credits of one person | Index Only Scan | Seq Scan: no index leads with the person |
| Credits on one release | Index Scan on `_reverse` | Index Scan on `_key` |
| `same_as` by person | Index Only Scan | Index Scan on the hash index |
| Person to artist credit join | Nested Loop over indexes | Nested Loop over indexes |
| `analytics-engine` credited-artist edges | Seq Scan, Memoize, 6.8 s | Seq Scan, Memoize, 5.2 s |
| Releases of a credit category | Seq Scan, 1.6 s | Seq Scan, 1.5 s |

The one real cost is a person-led read of a credit relation, which is now a sequential scan.
Nothing reads `graph.credited_on` that way today, since the person queries run on Neo4j. If they
move here, add `(graph.text_key(person_name), release_id)` and have that query hash its parameter.

#### What the audit found

Every btree index in the schema with a text member was read from `pg_index` on a real engine.
"Fixed" means the value may now be any length.

| Column | Finding |
| --- | --- |
| `graph.person.name`; `person_name` and `role` on `graph.credited_on` and `graph.track_credited_on`; `graph.same_as.person_name` | **Fixed**, above. Free text with no bound. |
| `graph.company.company_id`, `graph.credited_to.company_id` | **Fixed**, above. A numeric Discogs id, or `name:` plus the folded free-text name when the source has no id. |
| `idx_artists_name`, `idx_labels_name`, `idx_masters_title`, `idx_releases_title`, `idx_mb_artists_name`, `idx_mb_labels_name` | **Fixed**: hash indexes now. The 2026-11-01 masters dump tops out at 352 bytes of title and 242 of artist name, which suggests a field limit, but that dump is one of four and the failing credit shows Discogs text can pass the limit. No query in the organisation orders or ranges on these, so the hash index keeps everything they serve. |
| `graph.credited_to.role` | Safe: Discogs' `entity_type_name`, a closed list `common.company_role_vocabulary` maps. |
| `genre`, `style`, and every `genre_name`, `style_name`, and `insights.*` genre or style column | Safe: Discogs' closed vocabularies. The same dump holds 16 genres of at most 26 bytes and 756 styles of at most 27. |
| `graph.media_family.name`, `graph.medium.medium_id`, `graph.issued_on.medium_id` | Safe: rendered from the media taxonomy, a closed list. |
| Every `*_id`, `graph.vertex_degree.key`, `data_id` | Safe: numeric ids, or the closed vocabularies above for a genre or style vertex. |
| `role_category`, `source`, `relationship_type`, `kind`, `status` | Safe: closed vocabularies or literals this schema or its writers state. |
| `idx_releases_country`, `idx_masters_year`, `idx_releases_year` | Safe: a closed country list and a date fragment. The two year indexes are retired since (gm-database-schema-ntr5). |
| `public.provider_aliases.external_id` | **Measured, and left a btree**: the longest real value is 758 bytes. See [the two keys that stay btrees](#the-two-keys-that-stay-btrees). |
| `musicbrainz.external_links.url` | **Measured, and left a btree**: MusicBrainz's own unique index bounds it, and the largest real URL stores at 2,252 bytes. Same section. |
| `Person.name` in Neo4j | Not this limit. The `person_name` constraint's RANGE index took 8,160 bytes and refused 12,000 on the integration image, against values Neo4j does not compress. |

#### The two keys that stay btrees

gm-database-schema-bmxc measured the two keys the audit left open, across every value in the public
dumps, and left both as they are. Every real value fits its key, and moving them means a strict
release order across three repositories for a value no dump contains. Neither key changed, so no
writer changes and a database needs no upgrade.

| Key | Source | Values | Largest real value | Largest the key accepts |
| --- | --- | --- | --- | --- |
| `external_id`, `matrix` | Discogs 2026-11-01, 19,575,942 releases | 14,654,067 | 758 bytes | 2,677 bytes |
| `external_id`, `catalog_number` | same | 19,402,462 | 138 bytes | about 2,670 bytes |
| `external_id`, `barcode` | same | 6,707,375 | 241 bytes | about 2,670 bytes |
| `external_id`, MusicBrainz barcode and catalogue number | `VARCHAR(255)` upstream | not measured | 1,020 bytes at most, by schema | about 2,670 bytes |
| `url` | MusicBrainz 20261104-002222, `url` table | 22,939,582 | 3,046 bytes raw, 2,252 stored | 2,621 bytes |

Values are sized after the normalization `common.identifiers` applies. "Largest the key accepts" is
incompressible text on PostgreSQL 18 through the writers' own statements, found by bisection: a
`matrix` alias of kind `release`, and a `release-group` link with a 40-byte `service_name`. A longer
provider or service name takes that many bytes off, which is the "about" above. The 500 longest URLs
and the 433 matrix values of 200 bytes or more then went through the same statements into the real
schema, and none was refused. The MusicBrainz table is a superset of what the loader sees, because
it also holds URLs no entity links to.

**`external_id` is a measurement, not a bound.** Only 10 of the 14.65M matrix values pass 512 bytes.
Discogs does not cap the field: among the types that mint no alias, one value reaches 3,629 bytes,
which is 19 once its padding collapses, and another holds 1,837 bytes of real text.
The credit list that stopped the first load compressed from 4,159 characters to 2,888 bytes, so
matrix text at that ratio needs about 3,900 characters to reach this key's limit, five times the
longest in the catalogue.

**`url` is bounded upstream, with a small gap.** MusicBrainz declares `CREATE UNIQUE INDEX
url_idx_url ON url (url)`, the same btree limit, so a URL it holds fits a one-column key. That index
refuses an incompressible 3,000-byte URL on PostgreSQL 18, which is why one cannot arrive here, and
it is how the 3,046-byte URL exists: that one compresses to 2,252. This key is four columns wide, so
it takes 2,621 incompressible bytes against the 2,692 the one-column index takes. Only a URL storing
between those two sizes could be held upstream and refused here, and the largest of 22.9M stores 369
bytes short of that.

Reopen either key if an `index row size` error names `idx_provider_aliases_provider_entity_kind_external_id`
or `external_links_mbid_entity_type_service_name_url_key`, if an `external_id` passes 2,000 bytes, or
if a stored URL passes 2,500. These two read-only queries answer that:

```sql
SELECT provider, max(octet_length(external_id)) FROM provider_aliases GROUP BY provider;
SELECT max(pg_column_size(url)) FROM musicbrainz.external_links;
```

Moving a key is not the swap above, because both are named by `ON CONFLICT` targets and a named
target fails outright once its index is gone. Each of these was run against PostgreSQL 18:

- **`provider_aliases`** has two such writers, `common.identity` and `catalog-api`'s `api/reattach.py`.
  Both are `DO NOTHING`, so they can go target-less first, which works on either shape. Every
  deployed writer must be moved before the schema step. That step adds a unique index on
  `(provider, entity_kind, graph.text_key(external_id)) WHERE valid_to IS NULL` and a hash index on
  `external_id`, and drops the old key. `catalog-api`'s `api/projection.py` pages with
  `external_id > %s ORDER BY external_id`, which a hash index cannot serve, so it also needs
  `(entity_kind, external_id) WHERE provider = 'discogs' AND valid_to IS NULL`, whose values are
  numeric.
- **`external_links`** cannot go target-less, because `DO UPDATE` requires a target. The order is
  three steps: add the unique index over `graph.text_key(url)` beside the old key, move
  `musicbrainz-sql-loader` to `ON CONFLICT (mbid, entity_type, service_name, graph.text_key(url))`,
  then drop the old key.

After either move, rolling back to an older writer needs the old index, which cannot be rebuilt once
a long value is stored.

#### Upgrading an existing database

Schema init does it: run the new image once with the loaders stopped. Stop the writers because
`CREATE INDEX` takes a lock that blocks them and the key swap takes `ACCESS EXCLUSIVE`. The swap
is one guarded transaction per relation, so it builds the new indexes, drops the primary key and
its old indexes, and commits or leaves the old key whole. It keys on the primary key's presence,
so a fresh database and a converged one skip it. The heap is not rewritten. The six name and
title indexes are dropped and rebuilt as hash indexes by the same run.

A database on v0.6.0 takes that swap straight to the one-hash credit keys. A database that already
has the two-hash keys, which is v0.6.1 or v0.6.2, needs a second step, because `CREATE UNIQUE INDEX
IF NOT EXISTS` keeps an index of the same name whatever it holds. One guarded transaction per credit
relation builds the new key, drops the old one, renames the new one into place, and drops the
person hash index. It keys on the old key's definition, so any other database skips it, and an
interrupted run leaves the old key whole for the next run to finish. On 1M rows it took 1.6 s on
`credited_on` and 1.8 s on `track_credited_on`, which suggests about 4 minutes at 147M rows; allow
longer once a build outgrows memory. Every pair unique under two hashes is unique under one, so no
row needs cleaning.

Every row already in the table satisfied the stricter old key, so a partly loaded database
migrates without cleaning anything, and the loader resumes where it stopped: a batch refused by
the old key rolled back whole and is still on the queue. On 2M `credited_on` rows the swap and
the category index took 14 s at the default `maintenance_work_mem`, so expect minutes on a
partial load and tens of minutes on the full 147M rows.

Rolling back is a code rollback. The new shape serves the old loaders unchanged, so an older
service image keeps working. An older schema init does not restore the primary keys, because
`CREATE TABLE IF NOT EXISTS` skips an existing table, and it does recreate the btree `_reverse`
indexes, which fails once a long value is stored. Pin schema init to this version or later once
one is.

A schema init from v0.6.1 or v0.6.2 run against the one-hash keys is harmless: `IF NOT EXISTS`
keeps the key, and it recreates the two person hash indexes, which the next v0.6.3 run drops.

#### After the first load: rebuild the credit keys

An index built while rows arrive in random order is left loosely packed, and one built over a
loaded table is not. Once the initial Discogs SQL load has finished (the `extraction_complete`
latch has fired and the loaders have drained), rebuild the two credit keys:

```sql
REINDEX INDEX CONCURRENTLY graph.credited_on_key;
REINDEX INDEX CONCURRENTLY graph.track_credited_on_key;
```

Run each as its own statement on its own connection, in `autocommit`: `CONCURRENTLY` cannot run
inside a transaction block. Do it once after the first full load, and again only after a reload that
rewrote a large share of the rows. Doing it on a partly loaded or empty table gains nothing, since
the rows that arrive afterwards loosen it again.

- **What it saves.** The audit's estimate at 147.5M credit rows is 14.7 GB of key index falling to
  9.6 GB (about 40%). Measured here on PostgreSQL 18, 1.5M `credited_on` rows loaded in random
  order: `credited_on_key` 84.8 B per row to 65.5 B (about 23%). Expect the lux saving between the
  two, and read it off `pg_relation_size` before and after.
- **Lock impact.** `CONCURRENTLY` takes `SHARE UPDATE EXCLUSIVE`: reads and writes continue, and
  only schema changes and vacuum on the table wait. In the measurement 255 writes ran during the
  rebuild, the slowest taking 94 ms, and the unique key still rejected a duplicate afterwards. Plain
  `REINDEX INDEX` blocks every write to the table and also virtually every read of it, not only
  reads that would use the index: the planner takes a lock on every index of a table it reads, so a
  sequential scan and a point read both wait behind the rebuild (both hit `lock_timeout` when
  reproduced). Whoever runs the plain form must stop readers as well as the loaders, or use
  `CONCURRENTLY`.
- **Time and room.** 3.6 s for `credited_on_key` at 1.5M rows. At 51M and 96.5M rows expect
  minutes to tens of minutes, longer once the build outgrows `maintenance_work_mem`; raise it for
  the session, for example `SET maintenance_work_mem = '2GB'`. The new index is built beside the old
  one, so keep free disk for the whole of one new key (about 3 GB for `credited_on_key` and about
  7 GB for `track_credited_on_key` at full scale) and do the two one after the other.
- **If it fails or is cancelled.** The old index stays in service. A leftover `INVALID` index named
  `<index>_ccnew` (the new one, half built) or `<index>_ccold` (the old one, not yet dropped) can
  remain. List them with
  `SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid AND indrelid IN ('graph.credited_on'::regclass, 'graph.track_credited_on'::regclass)`
  and `DROP INDEX CONCURRENTLY` each one before retrying. That query filters on `NOT indisvalid`, so
  a healthy database returns zero rows.
- **Check it.** After the rebuild the query above returns zero rows, and both keys are still
  `indisunique` and `indisvalid` (`SELECT indexrelid::regclass, indisunique, indisvalid FROM pg_index
  WHERE indexrelid IN ('graph.credited_on_key'::regclass, 'graph.track_credited_on_key'::regclass)`).
  Nothing else changes: the rows, the key definition and the `ON CONFLICT` target are the same, so no
  loader change is needed.

`credited_on_role_category` (the generated-column index) was not smaller after the rebuild in the
random-order measurement, so it is not part of this step. The `deployment` runbook should link here
for the step rather than copy it.

### The `graph.issued_on` key order

`graph.issued_on` is keyed `(release_id, source, medium_id)`. It was `(release_id, medium_id, source)`, and on lux
(PostgreSQL 18.6, 21.6M rows, 2026-11-09) that put `source` behind a column with 38 distinct values. `WHERE release_id = $1
AND source = $2` could not be a prefix lookup of that key: it was a skip-scan over every medium, and PostgreSQL costed it
above the same skip-scan on the smaller `issued_on_reverse (medium_id, release_id)`, so the planner chose the latter:
74 index searches, 333 buffers, 13.9 ms cold for one release. This is the per-release delete of
`musicbrainz-sql-loader` (`brainztableinator/_persistence.py`, source `musicbrainz`, 1,898,183 calls at a 3.08 ms mean
on lux); `discogs-sql-loader`'s `release_id = ANY($1) AND source = $2` delete, at 0.39 ms, is the other caller.
With both equality columns leading, the lookup is one search of a few buffers on the key itself. The key columns are
the same set, so every `ON CONFLICT (release_id, medium_id, source)` target still infers it. `credited_to` is not
affected: only `discogs` writes it on lux, and its key ends in `source` behind free-text members.

Upgrade path. To keep the loaders running, build the new key first, then run the schema initializer:

```sql
CREATE UNIQUE INDEX CONCURRENTLY issued_on_pkey_new ON graph.issued_on (release_id, source, medium_id);
```

The initializer then swaps it in with one `ALTER TABLE ... DROP CONSTRAINT issued_on_pkey, ADD CONSTRAINT issued_on_pkey
PRIMARY KEY USING INDEX issued_on_pkey_new`, a catalog change: 254 ms under ACCESS EXCLUSIVE on a 24M-row local table
(the old 1.5 GB key file's removal is most of it). With no pre-built index the initializer builds it itself under a
write-blocking lock, so stop the loaders first. An INVALID index from a failed concurrent build is dropped and rebuilt.
A second run is a no-op. Rollback is the same swap in the other column order. Needs about 1.6 GB of free disk for the
new index until the old one drops.

### The counter, degree, and aggregate relations

`catalog-api` reads node properties that `graphinator`'s post-import pass writes and that no
phase 0 view carried: the `Genre`, `Style`, and `Label` counters and the two `first_year`
values, plus the artist and release degrees. Re-aggregating them on request would turn a
property read into a traversal over the whole catalog, so the loaders write them into
relations of their own:

| Relation | Replaces | Key | Other indexes |
| --- | --- | --- | --- |
| `graph.genre_stats` | `Genre.release_count`, `.artist_count`, `.label_count`, `.style_count`, `.first_year` | `name` | `(first_year)` |
| `graph.style_stats` | `Style.release_count`, `.artist_count`, `.label_count`, `.genre_count`, `.first_year` | `name` | `(first_year)` |
| `graph.label_stats` | `Label.release_count`, `.artist_count`, `.genre_count` | `label_id` | `(release_count)` |
| `graph.artist_degree` | `size([(a)-[]-() \| 1])`, `COUNT { (a)--() }` | `artist_id` | `(degree DESC)` |
| `graph.release_degree_base` | the catalog half of `COUNT { (r)--() }` | `release_id` | — |
| [`graph.vertex_degree`](#the-per-vertex-degree) | nothing — an expansion-ordering heuristic with no Neo4j counterpart | `(kind, key)` | — |
| `graph.artist_genre` | a two-hop expansion `catalog-api` walks today | `(artist_id, genre_name)` | `(genre_name, artist_id)` |
| `graph.label_genre` | the same for labels | `(label_id, genre_name)` | `(genre_name, label_id)` |

`discogs-sql-loader` refreshes all of them on the `extraction_complete` message it already
handles, the same latch `graphinator` uses to start its own post-import pass.
`graph.vertex_degree` is refreshed on that latch too, but it is not a counter: nothing reads it
as a property, it orders frontier expansion in the path functions, and it has its own rebuild
in `graph.refresh_vertex_degree()`. Every count is a sum over the edge tables rather than a
re-read of a JSONB document.

**Four of them read back beside the rows of the label Neo4j carries them on.**
`graph.genre_vertex`, `graph.style_vertex`, `graph.label_vertex`, and `graph.artist_vertex`
are views that `LEFT JOIN` the storage relation (`graph.genre`, `graph.style`, `graph.label`,
`graph.artist`) to its counter relation (`genre_stats`, `style_stats`, `label_stats`,
`artist_degree`); `graph_schema.counter_properties` in the contract records which label carries
which counters. Each counter relation is unique on the join column, so the planner removes the
join outright for a query that reads no counter. A count reads zero where the loader has not
computed one yet, because every caller does arithmetic on it; `first_year` is deliberately not
defaulted, because an unknown first year must not read as year zero.

**`graph.release_degree` stays a relation of its own.** Release degree as Neo4j computes it
counts `COLLECTED` and `WANTS` edges, which `catalog-api` writes and the loader never sees. So
it is a view summing `graph.release_degree_base` against a live count over `user_collections`
and `user_wantlists`, and that live half is a pair of lateral counts no unique key makes
removable; folding it onto the `release` vertex would make every release read pay for it. It is
the one relation in the edge model split across two owners, `discogs-sql-loader` and
`catalog-api`, and the contract records it as such.

### What Neo4j carries that the relational contract does not

`discogs-graph-enricher` writes three Artist properties, one relationship type, and two node properties
that this schema does not publish. The contract records them under
`graph_schema.neo4j_only`, and `scripts/check-contracts.py` holds that record to the same
standard as the counter parity claim: nothing is both published and Neo4j-only.

**Decision: Neo4j-only.** No relational reader of any of them is known, and publishing the edge
would add a relation of about 5.0 million rows (the distinct label-style pair count from Postgres; lux has no `HAS_STYLE` edges yet) with no reader and no writer.
Publishing later is additive; the table below names the shape each would take.

| Neo4j | Carried as | If published later |
|---|---|---|
| `Artist.release_count`, `label_count`, `primary_genre` | node properties, written by the enricher | `graph.artist_stats` keyed on `artist_id`, joined into `graph.artist_vertex` beside `graph.artist_degree`, `discogs-sql-loader` as writer |
| `(:Label)-[:HAS_STYLE {release_count}]->(:Style)` | one edge per label and style, no cap, derived from `ON` and `IS` by post-import maintenance | a loader-written `graph.label_style` keyed `(label_id, style_name)`, derived from `graph.on_label` and `graph.in_style` |
| `ExtractionCompletion.stats_version` | integer property of the Neo4j `ExtractionCompletion` node, written by the enricher and read by `catalog-api` | none: a Neo4j node property, not a column |
| `MaintenanceCheckpoint.run_key` | property of the Neo4j `MaintenanceCheckpoint` node, now `<version>@stats-<N>` | none: a Neo4j-side checkpoint, distinct from `graph.extraction_latch` |

`counter_properties.labels.artist.properties` stays `["degree"]` on purpose: the check proves
every listed property is a column of `graph.artist_vertex`, and the three above are not.
`HAS_STYLE` is outside the relationship types `graph.find_shortest_path` walks, so that function,
the `graph_path` relations, and `edge_relations` (40) are unchanged. No index or constraint is
added or needed.

### The MEMBER_OF union

`graph.artist_member_of` is the one relation here derived from two others rather than projected
from a document, and it exists because the two stores disagree about how many relations
`MEMBER_OF` is.

In Neo4j it is one. A Discogs band membership, written by `graphinator` from an artist
document's `members` and `groups` blocks, and a MusicBrainz "member of band" assertion, written
by the graph enricher from `musicbrainz.relationships`, are the same relationship type to the
expander, so `shortestPath((a)-[:BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM*..d]-(b))` traverses
both without knowing which is which.

On the relational side it is two relations in two key spaces. `graph.member_of` is Discogs-only
and keyed on Discogs artist ids. The MusicBrainz half lives in `musicbrainz.relationships`,
keyed on MBIDs, and reaches a Discogs id only through `musicbrainz.artists.discogs_artist_id`.

**The half that is missing is the larger half.** Spike gm-database-schema-gkt.1 measured the
split on the production-scale catalog: 22,577 directed rows from Discogs against 36,189 from
MusicBrainz, so 61.6% of the `MEMBER_OF` edge class has MusicBrainz provenance. A path or alias
traversal that reads `graph.member_of` alone does not return the paths the Cypher it replaces
returns — it returns a different, smaller answer, silently. Both spikes reached the same
conclusion independently: gm-database-schema-9c8.3's `augment.sql` prototyped exactly this
union so the two engines would hold the same graph, and gkt.1 records it as "not optional".

So the key-space crossing is resolved once, at build time, into a materialized artist-to-artist
relation, rather than being paid per traversal step. The Discogs half is `graph.member_of`
entire — the relation is the provenance, and filtering it here would make the union disagree
with the relation it unions. The MusicBrainz half reads `graph.mb_rel_artist_artist`, so
"artist-to-artist", "both endpoints are stored", and "the relationship type the enricher would
have written" stay stated once, in that view, rather than restated here. Two filters are the
crossing's own: `DISTINCT`, because several MusicBrainz relationships — two membership spans of
the same band, or two MBIDs mapped to one Discogs artist — collapse to one Discogs pair and the
primary key would reject the second; and a self-membership guard, because two MBIDs resolving
to one Discogs id would otherwise manufacture an edge from an artist to itself that nobody
asserted.

`source` is in the primary key, alongside the pair. The same membership asserted by both
providers is therefore two rows rather than a collision, a consumer can ask what a path is
evidenced by, and a traversal that does not care simply does not read the column. The reverse
index is `(group_artist_id, member_artist_id)`, for the same reason every other edge table
carries one: a walk enters this relation from the group end as often as from the member end.

**It has no Neo4j counterpart.** There is no Neo4j relationship type this union corresponds
to — it is a relation the path functions read directly, and a consumer that wants the Discogs
membership alone goes on reading `graph.member_of`.

`graph.refresh_artist_member_of()` rebuilds it, and the contract records its owner:
**`discogs-sql-loader` calls it on the `extraction_complete` latch it already handles**, the
same latch the counter relations are recomputed on and the same one `graphinator` uses to start
its post-import pass. So the union costs no new scheduler, and it is rebuilt on the pass that
has just finished moving the rows it reads. Nothing in this repository calls it either; this is
a declaration.

```sql
SELECT * FROM graph.refresh_artist_member_of();
```

```
   source    | row_count
-------------+-----------
 discogs     |     22577
 musicbrainz |     36189
```

It is `TRUNCATE` then `INSERT`, for the reason [the bootstrap fill](#the-bootstrap-fill) has it:
the relation is a derivation, so a membership the sources no longer state has to leave, and an
upsert converges upward only. It reports one row per provenance and always both, so a rebuild
that finds no MusicBrainz half — an environment where `musicbrainz-sql-loader` has not run, or
one whose artists carry no `discogs_artist_id` — says so with a zero rather than looking like a
relation that is simply smaller than expected. The body it runs is the same text
`graph.bootstrap_fill()` inlines, so the one-off fill and the refresh cannot disagree about what
a membership is.

### The per-vertex degree

`graph.vertex_degree` is one `bigint` per vertex of the path traversal surface, holding its
undirected degree. It buys exactly two things, and both are ordering decisions rather than
access paths: which side of a bidirectional search to expand next, and which vertex of that
side's frontier to expand first. **Neither changes an answer.**

Spike gm-database-schema-gkt.1 measured it. Expanding the smaller-degree frontier first
removed the distance-5 variance outright — 1,774 ms down to 334 ms — with every path it
returned unchanged. It does not help distance 6 and made it slightly worse, so this is a
variance reducer and must not be sold as a fix. What makes it worth building anyway is the
price. One bigint per vertex is **97 MB** at catalog scale. The dense adjacency copy the
earlier spike gm-database-schema-9c8.3 priced is **1,649 MB**, kept current against a growing
catalog, for 1.3× to 1.4×, and that spike's own verdict did not turn on it. Build the cheap
one.

| Relation | Key | Holds | Indexes |
| --- | --- | --- | --- |
| `graph.vertex_degree` | `(kind, key)` | `degree` | the primary key, and nothing else |

**`kind` is a one-byte discriminator, not a prefix on the key.** The pathfinder's node
identity is the pair `(kind, key)`, and it has to stay a pair: an equality on a concatenated
token — `'a:' || artist_id` — cannot use the text indexes the edge tables carry, so every
frontier step would degrade to a scan. `"char"` is PostgreSQL's one-byte internal type, which
is the whole point of a 97 MB relation: a vertex costs a byte and a bigint rather than a row
of text. The alphabet is the spike's own.

| `kind` | Vertex |
| --- | --- |
| `a` | artist |
| `g` | genre |
| `l` | label |
| `m` | master |
| `r` | release |
| `s` | style |

**It sums both directions of ten relations**, which are the traversal surface and nothing
else: the eight Discogs relations spike gm-database-schema-9c8.1's `materialize.sql` indexes
both ways — `by_artist`, `master_by_artist`, `on_label`, `in_genre`, `in_style`,
`master_in_genre`, `master_in_style`, `derived_from` — plus the two artist-to-artist ones,
`alias_of` and [the MEMBER_OF union](#the-member_of-union). Those are the six relationship
types `_PATH_REL_TYPES` names in `catalog-api`: `BY`, `ON`, `IS`, `ALIAS_OF`, `MEMBER_OF`,
`DERIVED_FROM`. `part_of`, `sublabel_of`, `same_as`, `credited_on`, `credited_to`, and
`issued_on` are deliberately absent — a path query does not traverse them, so an endpoint of
one is not a neighbour an expansion would ever visit and counting it would misorder the
frontier rather than describe it.

Only a vertex that carries an edge gets a row. A genre nothing is filed under is absent
rather than zero, which is what keeps the relation the size of the traversal surface rather
than the size of the catalog; a lookup that misses reads as degree zero, which is what it is.

**A membership both provenances assert counts twice.** `graph.artist_member_of` carries
`source` in its key, so a band membership the Discogs documents and MusicBrainz both state is
two rows, and an expansion of that artist really does scan two rows. The number this relation
holds is therefore the rows an expansion will read, which is the quantity the ordering
decision is comparing; counting the distinct neighbour instead would understate the work by
exactly the rows the scan still has to do. The spike's prototype counts it the same way — its
`pf.edge` unions the Discogs and MusicBrainz halves with `UNION ALL` — so this relation
reproduces the measurement rather than a variant of it. The cost is that a dual-provenance
artist looks marginally busier than it is, which can only make the search expand the other
side first. No answer moves.

That is also the first of the two reasons its artist rows are **not** identical to
`graph.artist_degree`, which counts an artist the way Neo4j's `COUNT { (a)--() }` does. The
second is `same_as`: that counter includes the person-to-artist edge, because a `:Artist` node
carries it, and no path query traverses it. So the two are the same sum with two deliberate
substitutions, and the integration suite states them as arithmetic rather than as prose —
`vertex_degree = artist_degree − same_as + (artist_member_of − member_of)` holds for every
artist on the fixture, and where both substitutions are inert the two relations agree
outright.

**It has no Neo4j counterpart**, like [`graph.artist_member_of`](#the-member_of-union): there
is no Neo4j node property it corresponds to, and nothing but the path functions reads it.

`graph.refresh_vertex_degree()` rebuilds it, and the contract records its owner under
`graph_schema.vertex_degree`: **`discogs-sql-loader` calls it on the `extraction_complete`
latch it already handles**, with the counter relations and after
`graph.refresh_artist_member_of()`, which writes one of the ten relations it sums. It is a sum
over relations a loader writes a row at a time, so no loader can maintain it incrementally,
and running it on that latch costs no new scheduler. Nothing in this repository calls it.

```sql
SELECT * FROM graph.refresh_vertex_degree();
```

```
 kind | row_count
------+-----------
 a    |       …
 g    |      16
 l    |       …
 m    |       …
 r    |       …
 s    |     757
```

It is `TRUNCATE` then `INSERT` in one transaction, for the reason
[the bootstrap fill](#the-bootstrap-fill) has it: a vertex whose last edge was removed has to
lose its row, and an upsert converges upward only — that vertex would go on looking like a hub
and the search would keep expanding the wrong frontier. It reports one row per vertex kind and
always every kind, so a rebuild that finds no masters says so with a zero rather than looking
like a relation that is simply smaller than expected. The body it runs is the same text
`graph.bootstrap_fill()` inlines, so the one-off fill and the refresh cannot disagree about
what a degree counts.

### The shortest path

`graph.find_shortest_path` is the one Cypher call in this graph that cannot be a view:

```cypher
shortestPath((a)-[:BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM*..d]-(b))
```

```sql
graph.find_shortest_path(
    from_kind  "char",      -- a g l m r s, the vertex discriminator
    from_key   text,
    to_kind    "char",
    to_key     text,
    max_depth  int DEFAULT 6   -- clamped server-side to [1, 10]
) RETURNS TABLE (found boolean, depth int, nodes text[], rels text[])
```

It is spike gm-database-schema-gkt.1's prototype, ported with the argument that makes it
correct. It reads the ten relations [the per-vertex degree](#the-per-vertex-degree) sums,
undirected, so MEMBER_OF crosses both provenances through
[the union](#the-member_of-union) and never `graph.member_of` alone. It writes no graph
relation and no persistent relation of any kind.

`(kind, key)` is two arguments rather than one `'a:5665'` token, for the reason the degree is
keyed the same way: an equality on a concatenation cannot use the `text` indexes the edge
tables already carry. `nodes` returns that identity, one `kind:key` entry per vertex from the
source to the target; the key half is exactly what the Cypher returns per node —
`coalesce(node.id, node.name)`, so a Genre or a Style is its name and every other vertex is
its Discogs id — and the pair is what keeps the answer unambiguous, because an Artist and a
Release can hold the same numeric key. `rels` is one entry shorter and carries the
relationship type of each hop, **never the provenance**: Neo4j holds both halves of MEMBER_OF
in one relationship space and reports one type, and projecting `source` would cost a heap
fetch on every backward hop, because the reverse index `(group_artist_id, member_artist_id)`
does not cover it. A search that finds nothing returns one row with `found` false and the
other three columns null, where the Cypher returns no row at all.

#### Why a procedural body

Spike gm-database-schema-9c8.3 measured three level-synchronous searches and concluded that
what separates PostgreSQL from Neo4j here is not storage and not the index but that "Neo4j's
shortest-path expander can stop in the middle of a level and a SQL statement cannot". That is
true of a SQL statement. It is not true of a PL/pgSQL loop.

A level-synchronous expansion is one statement per level: it joins the whole frontier against
the whole edge surface and produces the whole next level. At level 3 out of that spike's seed
artist the frontier is 1,251,839 vertices, the join yields 11,006,163 candidate arrivals, and
1.3% of them are new — while the answer was inside the first fraction of that level and the
statement had no way to say so. Here the unit of work is **one vertex**, and two statements
run for each of them:

- a **touch probe**, a LATERAL subquery carrying its own `LIMIT` so the planner cannot pull it
  up into a join and must probe the seen set's primary key once per candidate neighbour, with
  an outer `LIMIT 1` that stops the scan at the first hit;
- an **expansion**, `INSERT … ON CONFLICT DO NOTHING` of the neighbours neither side has seen.

If the probe hits, the function returns and the rest of the level is never materialised. Both
statements are plain SQL inside PL/pgSQL, so a search that expands 3,000 vertices pays for two
plans rather than six thousand.

#### Why first touch is exact

9c8.3 warns that "stopping the moment the frontiers touch is the version of this algorithm
that is off by one", and it is right about the version it describes — one that compares the
two **frontiers**. This one compares each newly reachable vertex against the whole of the
opposite **seen** set.

Let `df` and `db` be the depths to which the forward and backward searches are **complete**,
and let the invariant be: no path of length `df + db` or shorter exists. Suppose the forward
side expands level `df + 1` and a probe on a frontier vertex finds a neighbour in the backward
seen set at depth `b ≤ db`. That witnesses a walk of length `df + 1 + b`. By the invariant the
true distance is at least `df + db + 1`, and `df + 1 + b ≤ df + 1 + db`. So the witnessed walk
has length exactly `df + db + 1`, which is the true distance. Every touch found anywhere in
that level has the same length, so there is no better one to look for — and, incidentally, the
order within a level is free.

Three things in the body are that argument's preconditions rather than incidental structure:

- **A completed depth advances only after its level finishes.** `df` and `db` are what the
  invariant is stated over; advancing one mid-level would assert a completeness the search has
  not reached.
- **The opposite seen set is frozen for the duration of a level.** The expansion writes rows
  for the side being expanded and no other, so `b ≤ db` holds for every probe in the level
  rather than for the first one only.
- **The distance is derived from the recorded depths**, not from `df + db + 1`. The two are
  equal by the argument above; reading it off the data means a mistake in the argument shows
  up as a disagreement with Neo4j instead of as a silently wrong answer.

#### The seen set

One request-scoped relation, and the spike is emphatic about all three of its properties.

| | |
| --- | --- |
| Relation | `pg_temp.graph_path_seen`, created on the session's first call |
| Shape | `TEMPORARY … ON COMMIT DELETE ROWS` |
| Key | `(side, kind, key)` |
| Secondary index | `(side, depth, kind, key)` |

**`TEMPORARY`, not `UNLOGGED`.** The spike's harness used `UNLOGGED` only so plans could be
captured from a second connection, and it says so; two concurrent path requests against one
unlogged table would corrupt each other's search. A temporary relation is per-session, which
is what makes concurrent searches independent — the integration suite runs two at once in two
sessions and reads back two relations in two temporary schemas.

**`ON COMMIT DELETE ROWS`**, because the spike's per-call `TRUNCATE` was about 4 ms of a 5.2 ms
floor, paid by every call including the ones that expand nothing. The emptying is the commit's
work now. A second call inside the same transaction still clears the relation first, with a
`DELETE` that costs nothing in the ordinary case because there is nothing in it.

**No second frontier relation.** The frontier is `side = s AND depth = d` over the relation
being written anyway, which the secondary index makes an index-only scan of the level. An
earlier revision of the spike's harness kept a separate queue — the obvious shape — and it
cost a second heap insert, a second index insert, and a sequence `nextval` for every vertex
discovered; dropping it cut the worst measured case by about two fifths.

**Not an hstore and not an array.** A PL/pgSQL variable is passed into a SQL statement by value
and re-serialised on every statement, so an hstore seen set is three to six times faster below
a few thousand vertices and does not finish at all above a hundred thousand. The crossover is
inside the range this workload visits, and the spike measured the hstore variant rather than
asserting it.

#### Expansion order

The search expands one vertex of the smaller frontier at a time, in ascending
`graph.vertex_degree` order, and chooses the side whose frontier has the smaller summed
degree. **Neither choice can change an answer** — the order within a level is free, by the
argument above — and both change the cost enormously, because a level here mixes vertices of
degree 4 with Genre vertices of degree ~137,000 and the search pays for whatever it expands
*before* it touches. Expanding cheap vertices first is free insurance: if a cheap vertex
touches, the hub is never expanded at all, and if none does, the hub is expanded exactly as it
would have been. A vertex with no row in the degree relation reads as degree zero, so a degree
relation that has never been refreshed degrades the ordering to arbitrary rather than breaking
the search.

#### The depth cap, and where it diverges from the spike

`[1, 10]` with a default of 6, clamped server-side. That is `MIN_PATH_DEPTH`, `MAX_PATH_DEPTH`,
and `DEFAULT_PATH_DEPTH` in `catalog-api`'s `neo4j_queries.py`, unchanged: the Cypher clamps
because it interpolates the number as a literal and an unbounded value produces an exhaustive
bidirectional search, and this clamps so the replacement cannot be asked for something the
Cypher would have refused.

**This is not the spike's recommendation.** gm-database-schema-gkt.1 recommended a cap of 4,
and called it its strongest single recommendation: at cap 10 a distance-6 pair costs 4.1 s on
its cloud machine against 10.5 ms at cap 4, and nothing in this catalog is answerable at 5 or 6
inside the request budget on either engine. The owner chose 10 anyway, for exact parity with
the Cypher this replaces — a caller that asks for 10 today gets the answer for 10 — and accepts
seconds beyond depth 4 for it. Lowering the default is a change to the callers' contract rather
than to this function, and the spike's argument for making it is on the record.

### The bounded Explore traversal

`graph.explore_traversal` replaces `catalog-api`'s other variable-length Cypher workload. It
starts at one vertex, walks the same ten undirected relations as the shortest-path function,
and returns the nearest discovered Artist, Label, Genre, and Style vertices with the path that
reached each one:

```sql
graph.explore_traversal(
    from_kind  "char",      -- a g l m r s, the vertex discriminator
    from_key   text,
    hops       int DEFAULT 2,   -- clamped server-side to [1, 3]
    row_limit  int DEFAULT 100  -- mandatory: NULL is rejected
) RETURNS TABLE (
    id text, name text, type text, path_names text[], rel_types text[], dist int
)
```

The walk is breadth-first. A newly discovered vertex records its parent and the relationship
used to reach it in the same session-local `pg_temp.graph_path_seen` relation described above;
a recursive walk back through those parent pointers produces `path_names` and `rel_types`.
`dist` is the recorded breadth-first depth, `id` is the Discogs id for Artist and Label or the
name for Genre and Style, and `name` falls back to that id when the graph relation has no name
row. As with `graph.find_shortest_path`, the relationship array reports `BY`, `ON`, `IS`,
`ALIAS_OF`, `MEMBER_OF`, or `DERIVED_FROM`, never the MEMBER_OF provenance.

`hops` is clamped to `[1, 3]`, with a default of 2. The upper bound is intentionally the
product's existing Explore cap: spike gm-database-schema-gkt.1 measured the procedural
`*1..3` walk at 14.9 ms p95 locally and 48.7 ms p95 on its cloud machine, so it did not find a
reason to reduce the supported depth. Raising the cap is a separate performance decision the
spike did not measure.

**The row limit is part of the safety contract, not a presentation option.** The function
defaults it to 100 and rejects `NULL`; a non-negative value is required. The earlier relational
translation took 21.4 seconds at three hops because it materialised the full traversal before
applying the limit. Breadth-first discovery produces vertices in non-decreasing distance order,
so this implementation stops expanding as soon as it has discovered enough qualifying rows,
then applies the requested limit to the deterministic `(dist, kind, key)` order. The spike
measured that bounded form at roughly 15 ms locally — about 1,400 times faster — and records the
limit as the entire reason the three-hop workload passes.

The function creates no second queue and no persistent state. It reuses
`pg_temp.graph_path_seen`, keyed by `(side, kind, key)` and indexed by
`(side, depth, kind, key)`, as both the visited set and the frontier. The relation remains
`TEMPORARY ... ON COMMIT DELETE ROWS`, so concurrent sessions cannot see one another's walk;
each call clears any rows left by an earlier call in the same transaction before inserting its
start vertex.

Both functions depend on loader-refreshed relations whose ownership is explicit rather than
implied. `graph.artist_member_of`, rebuilt by `graph.refresh_artist_member_of()`, supplies the
Discogs-plus-MusicBrainz MEMBER_OF union; `graph.vertex_degree`, rebuilt by
`graph.refresh_vertex_degree()`, orders shortest-path expansion. **`discogs-sql-loader` owns
both refreshes** and calls them on its `extraction_complete` latch, with the degree refresh
after the MEMBER_OF refresh. Explore reads the union but does not read the degree, because a
one-sided breadth-first walk has no choice of search side to optimise.

### The bootstrap fill

`graph.bootstrap_fill()` derives every one of the thirty-one loader-written tables from the
`artists`, `labels`, `masters`, `releases`, and `musicbrainz` documents in one pass — and
[the MEMBER_OF union](#the-member_of-union) from the relations it has just filled. It exists
for one situation: an environment that has the documents but has not run a loader, where a
read rewrite in `catalog-api` would otherwise be blocked waiting for the dual-write. Run it
once and the graph relations are populated.

**It is not authoritative, and the loaders own every relation it touches.**
`discogs-sql-loader` writes an edge in the same transaction as the document it came from and
recomputes the counters on the `extraction_complete` latch it already handles;
`musicbrainz-sql-loader` upserts its half of the shared medium vocabulary. Whatever this fill
wrote is superseded the first time either of them runs, and where the two disagree the loader
is right. Nothing in this repository calls it — applying the schema declares the function and
writes no row — so a fresh database is still empty until somebody asks.

```sql
SELECT * FROM graph.bootstrap_fill();
```

```
      relation       | row_count
---------------------+-----------
 graph.genre         |        16
 graph.style         |       757
 …
```

It returns a row per relation in fill order and raises the same line as a `NOTICE`, so a psql
session watching a long fill sees progress rather than silence.

Three things about how it works are worth stating, because each is a decision rather than a
detail.

**It is the phase 0 projection, by construction.** Twenty of these tables replaced a view that
computed the same rows on every read. Those view bodies are still in `postgres.py`, retained
for the table-versus-view parity comparison, and the fill inlines the same text rather than a
copy of it. So "the fill agrees with the definition the relation published" is not a property
anyone has to check — there is one definition and both read it. The seven counter relations
never had a view; their bodies are the sums over the edge tables that the loaders implement,
and they are shared the same way. So is `graph.artist_member_of`'s, with
`graph.refresh_artist_member_of()` rather than with a retained view.

**Each relation is emptied and refilled, in one transaction.** `TRUNCATE` then `INSERT`, not an
upsert. `ON CONFLICT DO NOTHING` converges upward only: a row the documents no longer justify —
a release whose genre was corrected, a credit that was removed — would survive every re-run, so
the relation would drift away from its own definition rather than toward it. Emptying it first
makes the relation exactly the projection of the documents present, which is what idempotent
has to mean here. The whole fill is one statement, so it either replaces all thirty-one
relations or replaces none; a failure half way through cannot leave edges pointing at vertices
that were truncated and never refilled. The cost is that a row a loader wrote which the
documents do not justify is discarded too, which is a reason to run the bootstrap before the
loaders rather than after them.

**The order is load-bearing.** Vertex tables fill before edge tables, because `part_of` and
`in_family` inner-join the vertex tables and an edge written before its endpoints exist is
silently absent rather than visibly wrong. Edge tables fill before the counters, because every
counter's count is a sum over the edge tables — `genre_stats` and `style_stats` also join
`graph.release` for `first_year`, a document-backed view, but every count column reads no
document — filled first the counts would sum an empty relation and report a converged zero.
`artist_genre` and `label_genre` sit with the counters for the same reason: both join
`by_artist` or `on_label` to `in_genre`.

One known divergence from what the loaders write, recorded in the contract under
`graph_schema.bootstrap`:

- **Company ids for a company with no Discogs id.** The producer's rule keys such a company on
  `name:` followed by the name case-folded with inner whitespace collapsed. This fill folds with
  SQL `lower`, which is only an approximation of Python's `str.casefold` — they disagree on the
  German eszett and a handful of other characters. For those few names the loader's id is the
  right one and the fill's is not; the loader's row wins.

`credited_on.role_category` is never written by the fill either — it is a generated column, so
naming it in an `INSERT` is an error rather than an overwrite — but that is not a second
divergence: the engine computes it from `role`, which is in the key, so the fill produces the
same value the loader would.

The integration suite runs the fill against the real-engine fixture, compares every relation's
row count to the retained phase 0 view — or, for the counters and the union, to an independent
restatement of what the count has to be — runs it a second time and asserts the rows are
identical, then writes a row no document justifies and asserts the next run removes it. The
union gets the same treatment from its own refresh function, against a fixture carrying a
membership only MusicBrainz asserts.

### SQL/PGQ removal

PostgreSQL 19 removed SQL/PGQ before release. The initializer therefore declares no
property graph, has no activation switch, and performs no `pg_propgraph_*` catalog
queries. The ordinary `graph` relations, refresh functions, traversal functions, grants,
and loader contracts above remain supported on PostgreSQL 18 and later. Neo4j remains
the authoritative graph query backend. See [SQL/PGQ removal and recovery](sql-pgq-removal.md)
for the exact recovery commits and rollback procedure.

## Vector embeddings and the embedding pipeline role

[ADR 0013](https://github.com/groovemap-music/design/blob/main/docs/adr/0013-pgvector-catalog-embeddings.md)
adopts pgvector for catalog embeddings, starting with artists — labels and masters are in scope
but get their own tables only when a use for them arrives. Its 2026-09-24 amendment adds the
embedding pipeline's own least-privilege role, because `analytics-engine`'s FastRP pipeline reads
the whole catalog graph and writes embeddings directly rather than through `catalog-api`. The
HNSW index over the embedding column is a later bead; this one is exact-search only.

Both halves — the extension-and-table, and the role — are guarded, on two independent
conditions, so a server missing either one still gets a working schema:

- **pgvector's presence and privilege.** `pg_trgm`'s `.control` file carries `trusted = true`
  and ships in every official PostgreSQL image, so its `CREATE EXTENSION` statement never
  actually fails, and only the trigram indexes built on it check `pg_extension` first (see Graph
  schema above). `vector`'s `.control` file carries no such line, so installing it — not merely
  using it once installed — needs a superuser connection regardless of ordinary schema
  privileges, and a server on the bare official image does not even have it available. Attempting `CREATE EXTENSION` unconditionally and letting either case
  fail would count as a failed schema statement and fail the whole initializer
  (`_schema_succeeded` in `initializer.py`), so `_apply_vector_schema` in
  [`src/groovemap_schema/postgres.py`](../src/groovemap_schema/postgres.py) checks this gate in
  three states, cheapest first: already installed in `pg_extension` (every downstream statement
  runs regardless of privilege — the ordinary `IF NOT EXISTS` case), not installed but available
  in `pg_available_extensions` and the connecting role is a superuser (installs it), or anything
  else (skips the extension and `artist_embeddings` together, with the reason logged).
- **`CREATEROLE`.** The pipeline role and its grants need it, exactly as the extension needs
  superuser; a connecting role without it is a supported, working deployment, not a failure.
  `_apply_vector_schema` checks `pg_roles` for the connecting role's `rolsuper` or
  `rolcreaterole` before attempting `CREATE ROLE`.

The two conditions compose for the one grant that needs both: the pipeline role's access to
`artist_embeddings` needs the role to exist and the table it names, so it is skipped whenever
either guard is closed.

### `public.artist_embeddings`

```sql
CREATE TABLE IF NOT EXISTS public.artist_embeddings (
    artist_id        TEXT NOT NULL,
    model_version    TEXT NOT NULL,
    embedding        halfvec(128) NOT NULL,
    source_dump_id   TEXT NOT NULL,
    source_dump_date DATE NOT NULL,
    computed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (artist_id, model_version)
)
```

`artist_id` matches `graph.artist.artist_id`: the Discogs `data_id`, read as text everywhere the
graph schema keys on it. `model_version` names the method, its parameters, and its projection
seed rule (ADR 0013) and is part of the primary key rather than a plain column, so one artist can
carry one embedding per method without either overwriting the other — a recompute under a new
`model_version` is an insert, not an update, and a superseded version is deleted once its
consumers have moved on. `source_dump_id` and `source_dump_date` are the lineage ADR 0013's
data-rights section requires: embeddings computed from a Discogs or MusicBrainz dump are
provider-derived data under the same quarantine as the dump itself, and these columns are what
let a purge of that dump take its embeddings with it. `idx_artist_embeddings_model_version`
serves the two access patterns keyed on `model_version` alone: a recompute deleting the version it
replaces, and the churn measurement ADR 0013 requires comparing two versions.

Nothing in this repository computes an embedding or writes provider-derived data into this
table; `analytics-engine` owns the FastRP pipeline that does, and its own bead covers the model
version naming scheme in full.

### `embedding_pipeline`

A `NOLOGIN` group role, created and granted by `_PIPELINE_ROLE_STATEMENTS` and
`_EMBEDDINGS_TABLE_GRANT` in `postgres.py`:

| Grant | Scope |
| --- | --- |
| `USAGE` on schema `graph` | Lets the role see the schema at all. |
| `SELECT` on `ALL TABLES IN SCHEMA graph` | Every vertex and edge relation the FastRP pipeline reads — the schema's shorthand reaches both plain tables and views, so a relation added later is covered the next time the initializer runs without this grant list changing. |
| `SELECT, INSERT, UPDATE, DELETE` on `public.artist_embeddings` | The one embedding relation the pipeline writes. No `TRUNCATE`, no DDL, no ownership. |
| `SELECT, INSERT, UPDATE, DELETE` on `public.artist_similar_artists` and `public.artist_embedding_releases` | The similarity relations the monthly batch job fills. Same shape as `artist_embeddings`: no `TRUNCATE`, no DDL, no ownership. |
| `USAGE` on sequence `public.artist_embedding_releases_release_id_seq` | Lets the batch job insert into `artist_embedding_releases`. |
| `SELECT` on `public.loader_extraction_latch` | Read-only. analytics-engine's nightly similar-artists job reads the latch before each run, to skip while a Discogs or MusicBrainz load holds it. Its columns are `loader`, `version`, `signals`, and timestamps only: no catalog data. No write, no `TRUNCATE`. |

Outside the pipeline's own tables (the embedding and similarity relations above), the latch is
the one read-only grant on `public`. The role holds nothing else: no privilege on `public`'s
catalog document tables (`artists`, `labels`, `masters`, `releases`), `insights`, `musicbrainz`,
or any other schema. ADR 0013: "It holds no other privilege." That sentence has this one
exception, the latch grant in the table above, which the job needs to run rather than fail
nightly. The grant is in `_PIPELINE_ROLE_STATEMENTS`, so it is
applied on every schema-init, guarded on the role's existence like the other role grants, and a
rerun is a no-op. The login that is a member of this role is provisioned where
credentials live — `deployment` for development and CI, and the homelab for the shared
production instance — never in this repository.

The `SELECT` grant is schema-wide (`ALL TABLES IN SCHEMA graph`), which is broader than the ADR
amendment's own wording — "`SELECT` on the graph edge and vertex relations it reads" — names.
That is deliberate rather than an over-grant. Every relation the `graph` schema holds today is
either a vertex or edge relation itself, or one of the small set of counter, degree, and
aggregate relations (`graph.vertex_degree`, `graph.artist_degree`, `graph.genre_stats`, and
similar; see [the counter, degree, and aggregate
relations](#the-counter-degree-and-aggregate-relations)) that exist solely to back the same schema's own traversal functions over that graph — nothing
unrelated to the catalog graph lives here (see Graph schema above). Naming every relation
one by one in the grant would restate the schema's own contents rather than narrow it. The grant
also stays exactly as narrow as the ADR intends in practice: a plain `SELECT` grant on a view is
checked against the view's *owner* for the `public`/`musicbrainz` base tables underneath it, not
against the querying role (PostgreSQL's default, non-`security_invoker` view semantics), so
`embedding_pipeline` reaches nothing outside `graph` through the views it can query — it never
needs, and is never granted, direct access to `artists`, `labels`, `musicbrainz.artists`, or any
other base table. And the schema-wide form is what keeps the grant self-maintaining: a graph
relation `_GRAPH_STATEMENTS` adds later is covered the next time the initializer runs, without
this grant changing to name it.

### The artist embeddings HNSW index

```sql
CREATE INDEX IF NOT EXISTS idx_artist_embeddings_embedding_hnsw
ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops)
WITH (m = 16, ef_construction = 64)
```

ADR 0013 selects HNSW over `halfvec_cosine_ops`, at pgvector's own defaults (`m = 16`,
`ef_construction = 64`). The statement is declared as `_ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT`
in `postgres.py`, guarded on the vector extension being installed exactly like
`public.artist_embeddings` itself — a server without pgvector never sees this index attempted.

Unlike every other statement in this module, `create_postgres_schema` never runs this one. The
[footprint spike](https://github.com/groovemap-music/design/blob/main/docs/spikes/gm-design-chw.1-pgvector-shared-footprint.md)
measured the production default `maintenance_work_mem` (512 MB) overflowing an HNSW build at
657,596 rows; past that point the build does not fail, it degrades to a disk-spilling crawl that
can run for hours. The unattended, every-deploy initializer must never risk triggering that on an
empty-to-full transition — a table that was empty the last time it ran and is now fully populated
by the embedding pipeline's monthly recompute. ADR 0013's build-memory precondition is exactly
the fix it requires: "Initial builds and rebuilds raise [`maintenance_work_mem`] to about 2 GB
for that session only and revert it. No standing memory setting changes."

**Sizing note (gm-analytics-engine-ieu.3, 2026-09-26):** ADR 0013's own ~2 GB figure undersizes a
full month's build at today's catalog scale. A live measurement of the full-scale artist HNSW
build (6.87M rows, `halfvec(128)`, `m = 16`, `ef_construction = 64`) at `maintenance_work_mem =
2GB` fell into the disk-spilling slow mode this section describes partway through — around 3.4M
rows, throughput dropping from roughly 50k tuples/minute to roughly 15–18k. Until ieu.3's own
measured numbers land here (a link will follow once that bead publishes them), an operator
building or rebuilding over the full current catalog should raise `maintenance_work_mem` to at
least ~4.5 GB, and size the build host's `/dev/shm` (or Docker's `--shm-size`) to at least that
much — the same reason the integration tier's own `POSTGRES_INTEGRATION_SHM_SIZE`
tracks its own, much smaller, test-only `maintenance_work_mem` below. `build_artist_embeddings_index`
and `build_artist_embeddings_version_index` (both below) keep `2GB` as their code *default*
regardless — that default only ever matches ADR 0013's own documented figure, never a
recommendation for a full-scale build. Passing a larger `maintenance_work_mem` for one is every
caller's own job, exactly what the keyword argument exists to let a caller do in either direction.

#### Building the artist HNSW index

`build_artist_embeddings_index(cursor, *, maintenance_work_mem="2GB", rebuild=False)` in
`postgres.py` is that procedure. An operator runs it explicitly — never as part of a deploy —
after `public.artist_embeddings` exists and the embedding pipeline has populated it:

1. It re-checks the same extension guard as the table (skips, logging why, if `vector` is not
   installed).
2. It refuses to run at all, logging why and returning a failure, unless `maintenance_work_mem`
   is a bare PostgreSQL memory quantity like `2GB` or `64MB` (`_valid_maintenance_work_mem`) —
   `SET`'s value position takes no bind parameter, so this is the only thing standing between a
   caller-supplied string and the `SET` statement's interpolated text.
3. `SET maintenance_work_mem = '2GB'` (ADR 0013's documented value; overridable for a
   resource-bound caller — see below).
4. `CREATE INDEX IF NOT EXISTS idx_artist_embeddings_embedding_hnsw ...` by default — safe to
   re-run, but a no-op once the index exists, so this step alone never rebuilds one. Passing
   `rebuild=True` runs `REINDEX INDEX public.idx_artist_embeddings_embedding_hnsw` instead, which
   does. Plain `REINDEX`, not `REINDEX INDEX CONCURRENTLY`: it holds an `ACCESS EXCLUSIVE` lock on
   the table for its duration, blocking reads and writes through the index, but it is atomic — a
   failed or cancelled `REINDEX` leaves the existing index exactly as it was, never a half-built or
   `INVALID` one. `CONCURRENTLY` avoids that lock, but cannot run inside a transaction block, needs
   two full table scans instead of one, and can abandon an `INVALID` index needing a manual
   `DROP INDEX` if interrupted — fragility this deliberate, operator-invoked, maintenance-window
   procedure does not need to accept. `rebuild=True` before the index exists is a caller error:
   PostgreSQL's own "does not exist" failure surfaces and counts like any other failed statement.
5. `RESET maintenance_work_mem`, in a `finally`, whether or not the build succeeded — the
   setting is never left raised on a connection that outlives the call, and no standing server
   setting is ever touched.

An operator invokes it from a Python shell (or a short script) against a direct, admin
connection — not the connection pool the initializer and application services share, and not a
step in the `database-schema` console entry point, which only ever runs the guarded, automatic
schema pass:

```python
import asyncio
import psycopg
from groovemap_schema.postgres import build_artist_embeddings_index


async def main() -> None:
    async with await psycopg.AsyncConnection.connect(..., autocommit=True) as conn, conn.cursor() as cursor:
        # Initial build, or after "The bulk-recompute load order" below has
        # dropped and re-created the index: rebuild=False (the default).
        # After any other change to already-indexed rows: rebuild=True.
        failures = await build_artist_embeddings_index(cursor)
        assert failures == 0


asyncio.run(main())
```

The `maintenance_work_mem` keyword argument exists so a resource-bound test host can exercise
this exact function — the real `SET` / `CREATE INDEX` (or `REINDEX`) / `RESET` sequence, not a
stand-in — against a small synthetic fixture without requesting a 2 GB ceiling from a shared CI
container; the integration tier does exactly that (see "Integration tiers" above for
the matching `POSTGRES_INTEGRATION_SHM_SIZE`, since a parallel HNSW build needs `/dev/shm` at least
as large as whatever `maintenance_work_mem` it runs with). Every production and operator call
uses the default.

#### Serving kNN through the monthly refresh: per-version partial indexes

**Maintainer decision, 2026-09-25 (gm-database-schema-19g5):** the whole-table index and "The
bulk-recompute load order" below leave `catalog-api`'s kNN retrieval (gm-catalog-api-2zsq, not yet
started) without a usable index for the entire monthly load — a full sequential scan of 1M+
`halfvec` rows, or reads blocked behind whichever the drop/rebuild window happens to be. That gap
is avoidable because `analytics-engine`'s monthly FastRP recompute never overwrites a
`model_version` in place: `stored_model_version(config, dump_id)` there composes the algorithm
version, an edge-set version, and the dump id, so every month's load lands on its own
primary-key values, never the previous month's. Nothing requires the *old* `model_version`'s index
to disappear before the *new* one exists — one **partial** HNSW index per `model_version`
(`... WHERE model_version = '<v>'`) lets both live side by side, and `catalog-api` never sees a
gap. This is the flow the monthly refresh actually runs; "The bulk-recompute load order" below is
kept only for the whole-table index's own, separate use (see there).

The three steps, in order:

1. **Load.** `analytics-engine` inserts the new `model_version`'s rows. No index exists yet for
   this brand-new `model_version`, so this has no effect on the index serving whatever
   `model_version` `catalog-api` is currently reading — unlike the whole-table index, there is
   nothing here for this load to maintain incrementally.
2. **Build the new version's index — an operator step**, via
   `build_artist_embeddings_version_index(cursor, model_version, index_name, *,
   maintenance_work_mem="2GB")` in `postgres.py`. `2GB` is only the code default, matching ADR
   0013's own documented figure — see the "Sizing note" above for why a full-scale monthly build
   needs considerably more. `embedding_pipeline` cannot run this itself —
   see "Why this is an operator step" below — so `analytics-engine`'s pipeline only *logs* the
   statement an operator (human- or automation-driven, on a different, more privileged
   credential) runs after the load's own transaction commits
   (`insights.embedding_pipeline._log_operator_step`, in that repository). The logged statement
   and this function agree on the SQL byte-for-byte:

   ```sql
   CREATE INDEX CONCURRENTLY IF NOT EXISTS <index_name>
   ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops)
   WITH (m = 16, ef_construction = 64)
   WHERE model_version = '<model_version>'
   ```

   `CONCURRENTLY`, unlike the whole-table build's plain `CREATE INDEX`: this index is built
   against a table other `model_version`s are being actively read from, and an `ACCESS EXCLUSIVE`
   lock for the whole build is exactly the read-blocking this per-version scheme exists to avoid.
   That trade means `build_artist_embeddings_version_index` has two failure modes the whole-table
   build does not:
   - **It refuses outright, before touching the database, unless the cursor's connection is
     already `autocommit=True`.** `CREATE INDEX CONCURRENTLY` cannot run inside a transaction
     block at all; an operator invokes this the same way as `build_artist_embeddings_index` — a
     direct admin connection opened with `autocommit=True` — but this function checks for it
     first rather than letting PostgreSQL's own transaction-block error surface after
     `maintenance_work_mem` has already been raised.
   - **A build that fails or is interrupted can leave an `INVALID` index behind under the same
     name.** `CREATE INDEX CONCURRENTLY IF NOT EXISTS` would then treat a retry as "already
     there" and silently skip it forever. On any failure, this function immediately runs
     `DROP INDEX CONCURRENTLY IF EXISTS <index_name>` to remove that leftover before returning,
     so a retry starts clean.

   **Why `index_name` is a parameter, not derived here:** `analytics-engine`'s
   `insights.embedding_pipeline._index_name(stored_version)` computes the name from a slug of the
   dump id and a 12-hex BLAKE2b digest of the full stored `model_version`
   (`idx_artist_embeddings_<dump-id slug>_<digest>_hnsw`, always ≤ 63 bytes — `model_version`
   itself routinely exceeds PostgreSQL's identifier limit on its own). This repository takes that
   name as a caller-supplied argument instead of reimplementing the same slug-and-digest scheme a
   second time: two independently maintained copies of that derivation could drift (a changed
   digest length or slug budget on one side produces a name the other does not recognize), and
   `CREATE INDEX CONCURRENTLY IF NOT EXISTS` would then silently build a *second*, differently
   named index for the same `model_version` rather than reusing the first. Accepting the name
   verbatim makes agreement structural instead of parallel-implemented — whatever name an operator
   copies out of `analytics-engine`'s logged statement is the name used here, with nothing on this
   side to independently derive and drift. `tests/test_postgres_schema.py`'s
   `TestCrossRepoIndexNameAgreement` fixes two real `(model_version, index_name)` pairs computed
   from `analytics-engine`'s own algorithm and asserts this repository's statement matches
   `_log_operator_step`'s logged one byte-for-byte for both.
3. **Switch, then retire — the old version's turn.** Once the new `model_version`'s partial index
   exists, `catalog-api` switches the `model_version` its kNN retrieval filters on (its own bead,
   not covered here). Only *after* that switch does an operator retire the version it replaced,
   via `retire_artist_embeddings_version(cursor, model_version, index_name)`:
   1. `DROP INDEX CONCURRENTLY IF EXISTS <index_name>` — the superseded version's partial index.
   2. `DELETE FROM public.artist_embeddings WHERE model_version = <model_version>` — its rows,
      with `model_version` bound as an ordinary parameter (a `DELETE`'s `WHERE` value, unlike an
      index name in DDL position, has a bind-parameter spelling).

   The index is dropped *before* the rows, the reverse of the shorthand "drop the old version's
   rows and index": with the partial index gone first, the bulk `DELETE` runs with nothing left to
   maintain row-by-row — the same row-by-row maintenance cost "The bulk-recompute load order"
   below exists to avoid for a bulk *insert*, applied here to a bulk *delete*. Both orders are
   equally correct — nothing still queries this `model_version` once `catalog-api` has switched
   away from it — this is a performance choice, not a correctness one. `retire_artist_embeddings_version`
   is never called before the switch, and never for the `model_version` `catalog-api` is actively
   serving.

**Why this is an operator step, both here and for the whole-table build below:** ADR 0013's
2026-09-24 amendment grants `embedding_pipeline` `SELECT, INSERT, UPDATE, DELETE` on
`public.artist_embeddings` and nothing else — no DDL privilege, and critically no ownership of the
table, which is what `CREATE INDEX`, `DROP INDEX`, and `REINDEX` all require regardless of any
grantable privilege. The maintainer's decision is that this asymmetry is intentional: the pipeline
populates the table (and, for the per-version flow, only ever *logs* the DDL its own load implies
— see "Vector embeddings and the embedding pipeline role" above), and a human- or
automation-driven operator step with a different, more privileged credential does every piece of
index or row DDL, for both flows, never the pipeline itself.

#### The bulk-recompute load order (whole-table index only)

`build_artist_embeddings_index` and `ARTIST_EMBEDDINGS_HNSW_INDEX_NAME` above are unchanged and
still supported, for an operator who wants a single index over every `model_version` at once — for
example, a full `REINDEX` after restoring from a backup, or a deployment that only ever carries one
live `model_version` at a time. Nothing about the per-version flow above removes this path or
requires a migration off it: PostgreSQL allows any number of indexes, partial or not, over the same
column, so the two coexist without conflict. **The monthly refresh itself no longer uses this
order** — see "Serving kNN through the monthly refresh" above for the flow it actually runs.

If the whole-table index already exists when a bulk load starts, PostgreSQL maintains it
incrementally, once per row, at whatever `maintenance_work_mem` that connection happens to hold —
almost certainly the server default, since a bulk loader is not the operator procedure above and
has no reason to raise it. That turns one bulk load into millions of individually
memory-constrained index insertions instead of one raised-memory build, which is slower and
reintroduces exactly the memory pressure ADR 0013's precondition exists to bound, just spread
across the load instead of concentrated in a build. The load order that avoids it, for this
whole-table index specifically:

1. **Drop or defer the index** before the load starts. On the very first load there is nothing to
   drop yet; on every load after that, an operator drops it
   (`DROP INDEX IF EXISTS public.idx_artist_embeddings_embedding_hnsw`) first.
2. **Bulk load** the rows with no HNSW index to maintain per row.
3. **Build or rebuild**, via `build_artist_embeddings_index` above — `rebuild=False` here, since
   the index was dropped in step 1 and this is a fresh `CREATE INDEX`.

This order is the same operator-step asymmetry described above: `embedding_pipeline` never runs
this DDL itself.

#### Querying it: iterative index scans for filtered queries

An approximate HNSW index applies a `WHERE` filter *after* the graph scan, so a query that both
filters and orders by distance — for example, restricting to one `model_version` — can return
fewer than `LIMIT k` rows even though enough matching rows exist, if the filter is selective
enough that the unfiltered scan does not happen to visit them. ADR 0013 calls for pgvector's
iterative index scans on exactly this shape of query: a caller (`catalog-api`'s similar-artist
retrieval is the one this repository anticipates) sets

```sql
SET hnsw.iterative_scan = relaxed_order;
```

per session, or `SET LOCAL` within the querying transaction, before a filtered
`ORDER BY embedding <=> $1 LIMIT k` query. `relaxed_order` is the right default here rather than
`strict_order`: it lets the scan return results slightly out of exact distance order in exchange
for visiting less of the index, which is the cheaper trade-off for a "similar artists" list where
approximate ranking is already the premise. This repository does not itself issue any query
against `artist_embeddings` — `catalog-api` owns retrieval — so there is nothing here to set the
GUC around; it is recorded here because the index and its query-time behavior are one design
ADR 0013 makes together.

Downstream services do not track `database-schema` continuously; each pins
`contracts/persistence/v1` to a specific, reviewed `database-schema` commit and promotes to a
later commit deliberately, the same way
[`compatibility.json`](../contracts/persistence/v1/compatibility.json) pins the tested
`groovemap-runtime` commit for that contract version. The Neo4j and PostgreSQL media changes
described above are additive within persistence contract version 1: no rename, removal, type
change, or relationship-semantics change, so a consumer promotes to a commit that includes
them without a migration or a lockstep upgrade across services. See
[the persistence compatibility contract](../contracts/README.md) for the full
additive-versus-destructive policy and the expand/migrate/contract ordering a breaking change
would require.

## Precomputed similar-artist lists (ADR 0013, D serving mode)

**Maintainer decision, 2026-09-29 ("D"):** gm-analytics-engine-8ts measured serving similar
artists straight off the live HNSW index against the maintainer's three thresholds, and it failed
all three — ANN churn 0.7243 (needs ≥ 0.85), a 0.23 gap to exact churn (needs ≤ 0.05), and strict
recall@10 0.8335 at `ef_search = 1000`, pgvector's own maximum. Exact top-K lists, by contrast, are
stable month to month (0.9519). The maintainer's decision is therefore to serve precomputed
monthly exact top-K lists instead of live ANN search over `public.artist_embeddings`.
`public.artist_similar_artists` and `public.artist_embedding_releases` are that storage.

Both tables are declared unconditionally — `_ARTIST_SIMILARITY_STATEMENTS` in `postgres.py` is
yielded from `_schema_statements()`, never gated behind the `vector` extension the way
`public.artist_embeddings` is. The monthly batch job that fills them runs exact nearest-neighbor
search over `artist_embeddings`, which does need pgvector, but neither table's own shape mentions
`vector`/`halfvec` at all: a server without pgvector still gets a fully working similar-artists
feature, it just never gets fresh rows without the extension the batch job itself needs.

### Compact per-artist lists (gm-database-schema-hqjp)

The unreleased gm-database-schema-2xe0 rank-row contract repeated a 148-character
`model_version` in both heap and primary key for every neighbour. Its measured 559 bytes
per neighbour implied approximately 262 GB per monthly release at K=50. The maintainer's
2026-09-29 decision replaces it with one row per artist and a generated release id.
No catalog data is migrated or included in this repository.

```sql
CREATE TABLE IF NOT EXISTS public.artist_embedding_releases (
    release_id       INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_version    TEXT UNIQUE NOT NULL,
    source_dump_id   TEXT NOT NULL,
    source_dump_date DATE NOT NULL,
    k                SMALLINT NOT NULL CHECK (k >= 1),
    artists          BIGINT NOT NULL DEFAULT 0 CHECK (artists >= 0),
    published_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_current       BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS public.artist_similar_artists (
    release_id         INTEGER NOT NULL REFERENCES public.artist_embedding_releases(release_id) ON DELETE CASCADE,
    artist_id          TEXT NOT NULL,
    similar_artist_ids TEXT[] NOT NULL,
    scores             REAL[] NOT NULL,
    PRIMARY KEY (release_id, artist_id),
    CHECK (cardinality(similar_artist_ids) = cardinality(scores))
);
```

Array positions preserve rank order; aligned `scores` are the batch's real-valued neighbour
scores. The primary key serves both per-artist lookups within a release and whole-release
retirement. The old `(model_version, artist_id)` secondary index is unnecessary and removed
from the contract. Artist identifiers remain text without a foreign key to `graph.artist`,
which is a view. The release foreign key cascades deletes to its lists.

The `check_artist_similarity_k` triggers reject lists longer than their release's K and K
updates smaller than stored lists. The artist-write trigger reads the release `FOR SHARE`
to serialize against a concurrent K update. `idx_artist_embedding_releases_is_current`
remains a partial unique index on `is_current WHERE is_current`, enforcing at most one
current release regardless of the caller.

### Creating, publishing, and retiring

`create_artist_embedding_release(cursor, model_version, *, source_dump_id,
source_dump_date, k) -> int | None` creates a non-current release with `artists=0` before
its batch writes any lists, and returns its generated integer id. A retry with identical
lineage and K returns the same id; conflicting lineage or K fails rather than rewriting
a release. Failure logs the cause and returns `None` (creation returns an id rather than
a failure count). Integer ids permit more releases than a smallint while adding only two
bytes per artist row.

After all rows are written, call `publish_artist_embedding_release(cursor,
model_version_or_release_id, *, artists)`. It resolves the existing target, clears the old
current pointer, and publishes the new release in one transaction. A missing target or
failed update rolls back the whole change, preserving the previous current release.
Repeated publication preserves `published_at`. Publication and retirement take the same
`SHARE ROW EXCLUSIVE` table lock before reading/updating the target, serializing simultaneous
operators even when no release is current yet. Readers continue to see the previously
committed pointer until the transaction commits.

`retire_artist_similar_artists_version(cursor, model_version, *, delete_release=False)`
checks the current pointer and deletes within that same transaction and lock. It refuses
the current release. By default it removes lists and retains lineage; `delete_release=True`
deletes the release row and uses its foreign-key cascade to remove lists. Missing versions
are successful no-ops. Publish and retire return a failure count (`0` means success).
All three helpers retain the `_valid_model_version` guard for textual references.

`embedding_pipeline` retains CRUD on both tables and now has `USAGE` on the generated
`artist_embedding_releases_release_id_seq`. Grants require the role, independent of pgvector.
`catalog-api` reads as the table owner, like other public tables.

### Synthetic PostgreSQL 19 storage measurement

On 2026-10-02, `scripts/measure-artist-similarity-storage.py` loaded **1,000,000 synthetic
artists at K=50** into a fresh disposable PostgreSQL **19beta3**, aarch64 Alpine container
(the then-current beta tier's locally built image, with pgvector 0.8.6). Artist and neighbour ids
are seven-digit synthetic strings; scores are `real` arrays. The script vacuums/analyzes
before measuring. No Discogs or MusicBrainz data is read or exported.

| Measurement | Bytes | Bytes per artist |
| --- | ---: | ---: |
| Average `pg_column_size` | — | 884.00 |
| Table including auxiliary storage | 910,516,224 | 910.52 |
| Primary-key index | 31,563,776 | 31.56 |
| Total relation | **942,080,000** | **942.08** |

This is approximately **0.94 GB per million artists**, or approximately **8.8 GB for
9.3 million artists**, roughly 30 times smaller than the prior K=50 rank-row projection.
Sizes include the artist-list table and primary-key index; release metadata is one row per
release and negligible. The estimate does not include replicas, WAL, spare disk, embeddings,
or dead tuples. Actual identifiers and score values can change compression and size.

Reproduce only against a fresh disposable test database, with its DSN supplied through
`SIMILARITY_STORAGE_TEST_DSN` and `PYTHONPATH=src`, then run the script via `uv run python`.
The script refuses an existing similarity schema and prints only scalar measurements.
`just test-integration` exercises generated ids, cardinality/K checks, cascade
retirement, one-current enforcement, and failed-publication rollback. `just check` excludes
integration tests and never applies a schema to a live database.

### Compatibility and rollback

This intentionally breaks the unreleased rank-row contract. There is no production migration:
replace the old definitions and update batch/Catalog API consumers together. For a disposable
scratch database that already has the old tables, an operator may explicitly drop
`public.artist_similar_artists` first and `public.artist_embedding_releases` second, then rerun
the initializer and the synthetic batch. Dropping the old table also removes its old index.
The initializer does not drop existing data or silently reinterpret an old schema.

Rollback requires restoring the prior code and consumers, recreating the prior two table
contracts in a disposable database, and recomputing lists. Do not retain array rows for a
rank-row consumer or apply this reset to live catalog data. Schema application, release
publication, and pushing remain separate maintainer actions; package version stays 0.4.x.

## Unread indexes retired

[`docs/audits/2026-11-14-unread-index-drops.md`](audits/2026-11-14-unread-index-drops.md) holds the evidence for
each of these and for the indexes that stay. Sixteen indexes with no scan on lux and no reader in any consumer
repository are dropped, which frees about 14.6 GiB on lux (15.7 GB):

- the `hash` index on each of the four Discogs entity tables;
- the name and title hash indexes on `artists`, `labels`, `masters` and `releases`, and on the MusicBrainz artists and
  labels (they replace the hash migration above, which now only clears a v0.6.0 btree of the same name);
- the GIN indexes `idx_releases_identifiers`, `idx_releases_companies` and `idx_releases_labels`;
- `insights.idx_release_rarity_gem`, `musicbrainz.idx_mb_links_mbid` (a left prefix of the unique key) and
  `graph.track_by_artist_reverse`.

Each keeps its statement in `src/groovemap_schema/postgres.py`, under the same name and in the same place, as
`DROP INDEX IF EXISTS`: a fresh database never builds the index, an upgraded one loses it on the next schema-init,
and a rerun takes no lock. They are not `CONCURRENTLY`, which cannot run in a transaction block; a plain drop holds
its table lock for milliseconds, within the init's `lock_timeout`. Run schema-init with the loaders stopped.
Rollback is the original `CREATE INDEX` (kept in `tests/integration/test_unread_index_drops.py`) and a rebuild.
`idx_*_gm_item_id` on the entity tables stay: `catalog-api`'s merge recompute probes them.

A second pass (gm-database-schema-ntr5) retires eight more, about 2.35 GB (2.19 GiB) on lux, measured
2026-11-16:

- The free-text key lookups `graph.credited_to_company_id_hash`, `graph.person_name_trgm`,
  `graph.person_name_hash` and `graph.company_company_id_hash`, 2.12 GB. They were built for the PostgreSQL
  read of person and company that went away with `catalog-api`'s PostgreSQL graph backend. The free-text key
  migration still restores those columns' NOT NULL (see [Keys over free text](#keys-over-free-text)).
  `graph.same_as_person_name_hash` stays: the embedding pipeline joins the credits to `same_as` by name.
- The search filter indexes `idx_releases_year`, `idx_masters_year`, `idx_releases_genres` and
  `idx_releases_media_families`, 232 MB (gm-catalog-api-q6fy). `catalog-api`'s release filters read
  `public.release_search`, its year filter casts to `int`, and its master branch filters `master_search`,
  so no query reaches them. `idx_releases_country` stays.
