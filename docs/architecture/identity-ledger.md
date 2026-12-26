# The precomputed Identity Ledger

`catalog-api`'s Identity Ledger works list and density routes used to compute every release
item's event history on each request: a window function over all of `provider_aliases` joined
to `catalog_items`, and only then the filter. gm-catalog-api-278z measured the default works
list at 71.5 s p95 at 50% scale, against a 2 s budget, and no index helps, because each
statement aggregates the whole history before it filters. Four tables in `public` now hold what
those statements compute, and `catalog-api` reads rows from them instead. They are declared in
`_IDENTITY_LEDGER_STATEMENTS` in
[`src/groovemap_schema/pg/ledger.py`](../../src/groovemap_schema/pg/ledger.py), applied after the graph
statements, because the refresh reads `graph.derived_from` as well as `provider_aliases`,
`catalog_items`, `catalog_item_supersessions`, `identity_link_events`, and
`musicbrainz.releases`. Their definitions are `catalog-api`'s route SQL with the filters lifted
out, as its prototype composed them (`_view_statements` in `scripts/ledger_scale.py` at
`catalog-api` `6d744e2`). The integration suite builds that prototype verbatim beside them,
from [`tests/integration/fixtures/identity_ledger_reference.sql`](../../tests/integration/fixtures/identity_ledger_reference.sql),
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

## Maintained per item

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

## Verifying against a full recompute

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

## Upgrading from v0.6.3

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

## Measured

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

## Rolling back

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
[the persistence compatibility contract](../../contracts/persistence/).
