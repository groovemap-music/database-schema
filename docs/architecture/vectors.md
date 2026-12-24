# Vector embeddings and the embedding pipeline role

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
  [`src/groovemap_schema/pg/vector_schema.py`](../../src/groovemap_schema/pg/vector_schema.py) checks this gate in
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

## `public.artist_embeddings`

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

## `embedding_pipeline`

A `NOLOGIN` group role, created and granted by `_PIPELINE_ROLE_STATEMENTS` and
`_EMBEDDINGS_TABLE_GRANT` in `pg/vector_schema.py`:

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
relations](graph-relations.md#the-counter-degree-and-aggregate-relations)) that exist solely to back the same schema's own traversal functions over that graph — nothing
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

## The artist embeddings HNSW index

```sql
CREATE INDEX IF NOT EXISTS idx_artist_embeddings_embedding_hnsw
ON public.artist_embeddings USING hnsw (embedding halfvec_cosine_ops)
WITH (m = 16, ef_construction = 64)
```

ADR 0013 selects HNSW over `halfvec_cosine_ops`, at pgvector's own defaults (`m = 16`,
`ef_construction = 64`). The statement is declared as `_ARTIST_EMBEDDINGS_HNSW_INDEX_STATEMENT`
in `pg/embedding_indexes.py`, guarded on the vector extension being installed exactly like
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

### Building the artist HNSW index

`build_artist_embeddings_index(cursor, *, maintenance_work_mem="2GB", rebuild=False)` in
`pg/embedding_indexes.py` (imported from `groovemap_schema.postgres`) is that procedure. An operator runs it explicitly — never as part of a deploy —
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

### Serving kNN through the monthly refresh: per-version partial indexes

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
   maintenance_work_mem="2GB")` in `pg/embedding_indexes.py`. `2GB` is only the code default, matching ADR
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

### The bulk-recompute load order (whole-table index only)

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

### Querying it: iterative index scans for filtered queries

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
[`compatibility.json`](../../contracts/persistence/v1/compatibility.json) pins the tested
`groovemap-runtime` commit for that contract version. The Neo4j and PostgreSQL media changes
described above are additive within persistence contract version 1: no rename, removal, type
change, or relationship-semantics change, so a consumer promotes to a commit that includes
them without a migration or a lockstep upgrade across services. See
[the persistence compatibility contract](../../contracts/README.md) for the full
additive-versus-destructive policy and the expand/migrate/contract ordering a breaking change
would require.
