# The initializer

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
run builds. Until an earlier fix that was not so. `IF NOT EXISTS` does not cover two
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
EXISTS` skip an object that exists, whatever shape it has now. Until the version record existed a
rerun therefore left a hand-altered column as it was and still exited 0. The ship-readiness judge
made `users.hashed_password` nullable, retyped `users.email` to `text`, dropped
`artists.updated_at`'s default and dropped `extraction_history_source_check`. The rerun reported
`495 succeeded, 0 failed`. The check constraint came back, because its statement probes for it,
but the other three stayed wrong. Nor did the database record which package had applied it.

- **Keys and indexes.** The same read also covers each declared table's
  primary, unique and foreign keys and its indexes, because `CREATE INDEX IF NOT EXISTS` keeps an
  index of the same name whatever it indexes. A key is its kind and columns
  (`FOREIGN KEY (user_id) REFERENCES users(id)`), not its constraint name, `ON DELETE` action or
  deferrability. An index is its name and `pg_get_indexdef` without the name. A missing key, a
  missing (or invalid) index and a changed index are failures; an extra one never is. The snapshot
  records, for each index whose definition uses an operator class an extension provides
  (`gin_trgm_ops`, the pgvector classes), that extension, and the index is expected only while the
  extension is installed, as a relation with `requires_extension` is; `--plan` uses the same rule. An
  installation any release since v0.1.2 built passes after the run: the older differences (a
  missing `graph.issued_on` key, `credited_on_role_category` on another column, indexes added
  since) are repaired by the migrations in the run. The snapshot entries for the tables only a
  pgvector server builds carry no keys or indexes yet, and are not checked for them; regenerating
  the snapshot on such a server fills them in.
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

## Schema init and a running rarity job

The rarity writer holds one transaction open for 1.4-1.8 hours on production.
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
   (`to_regclass` and `pg_attribute`; no lock on any table) and skips the statement if it does. A
   `CREATE OR REPLACE VIEW` or `CREATE OR REPLACE TRIGGER` is skipped the same way when the comment
   stamped on it is the digest of its definition, and `SET (n_distinct = ...)` when the column
   already holds the value. The
   check is made per statement, never from a snapshot taken at the start, because the init itself
   drops indexes (the hash-index and free-text-key migrations retire an index that a later
   `CREATE INDEX IF NOT EXISTS` recreates), and a stale answer would skip that recreate. An
   `ALTER TABLE` with a second clause or any other action is never skipped, a missing object is
   always sent, and a probe that fails means "send it". A re-run against a finished schema takes no
   lock on `insights.release_rarity` or any other table those statements name. The probe reads
   statement text, so every statement in `_schema_statements()` is a plain string, never a
   `psycopg.sql` composition; a composed statement would be sent on every run. Until
   the entity-index change the Discogs `artists`, `labels`, `masters` and `releases` indexes and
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

- *A re-run of an unchanged schema:* nothing. It skips the index and column statements, the graph
  views, the capture triggers and the two `n_distinct` settings, takes no lock on any table or view,
  and finishes while the job, a reader of a graph view, a writer or a manual `ANALYZE` runs. Each
  view and trigger carries a comment with a digest of its definition (`gm-view:` and
  `gm-trigger:`); a database from before that is sent each one once on its first run and stamped.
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
