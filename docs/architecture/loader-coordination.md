# Loader coordination

## Loader extraction-latch coordination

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

The table is declared here, in `_OPERATIONS_TABLES` (part of `_USER_TABLES`) in
[`src/groovemap_schema/pg/operations.py`](../../src/groovemap_schema/pg/operations.py), rather than by a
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
`extraction_latch` in [the persistence compatibility contract](../../contracts/persistence/) for
the full column and primary-key record.

`purge_vetoed TEXT[] NOT NULL DEFAULT '{}'` records the entity types whose stale-row purge that
extraction vetoed. Dumps are a month apart, so consecutive vetoes can only be counted from
something that survives a restart. The column is additive: the constant default adds it without
a table rewrite, existing rows read as no veto recorded, and a loader that lists its columns keeps
working unchanged.

`loader_extraction_latch` is storage-only: a plain `public` schema table, not part of the
`graph` schema and not a property-graph element.

## Durable derived-refresh job state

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
