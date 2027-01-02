# Title search

## Release title search vector

catalog-api's search ranks every release whose title matches, because exact top results need a
rank for each. Ranking by `ts_rank(to_tsvector('english', COALESCE(data->>'title', '')), q)`
recomputes the vector from the document, which detoasts the whole `releases.data` per match: on
production, 'love' matches 497k of 19.6M releases and costs 16.6 s first and 4.1 s repeated, 2.33M of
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
lock. Nothing else in the change locks `releases` beyond a read's ACCESS SHARE. (the facet change added a fifth trigger and five more columns; see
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
4.79 GB (2.5 KB per row; production has 2.75 KB), and 'love' in 51,144 titles. This is catalog-api's
release branch with its cap of 40:

| | Before (`idx_releases_fts`) | After (`release_search`) |
| --- | --- | --- |
| 'love': ranked-branch buffers | 194,535 (3.80 per match) | 19,327 (0.38 per match), 10.1× fewer |
| 'love': cold / warm | 9.92 s / 0.54 to 1.46 s | 0.74 s / 45 ms |
| 'rock' (9,020 matches): statement buffers, warm | 36,574, 196 ms | 8,083, 30 ms |
| a 66-match term: statement buffers, warm | 1,091, 5.1 ms | 874, 3.0 ms |

The backfill took 65 s for 2M rows with a warm OS cache and 97 s with every cache dropped, which
extrapolates to 11 to 16 minutes for production's 19.6M. Pass 2 took 5 s, about a minute at production scale.
At production scale the side table holds about 1.6 GB of heap, 0.3 GB of GIN and 0.7 GB of primary key.

The triggers add to a 1000-row loader statement about 28 ms for a changed-document upsert (156 to
184 ms), 12 ms for an insert, and 12 ms for the stale-row purge. An `updated_at` refresh shows no
measurable change.

A backfill with loader-shaped writes running alongside it lost and kept nothing it should not.
Those writes were upserts with changed titles, `updated_at` refreshes, deletes and inserts. Drift
afterwards was `(0, 0, 0)`, and no statement failed. The writers' statements took p50 243 ms and at
most 773 ms during it, against 17 ms and 202 ms without it. The scripts, and how to rerun them,
are in [`docs/audits/2026-11-07-release-title-search-vector`](../audits/2026-11-07-release-title-search-vector/README.md).

**Rollout and rollback.** The change is additive: apply the schema, run the backfill, check the
drift, then switch catalog-api's search statements to `release_search`. To roll back, first move
catalog-api back to `idx_releases_fts`, then run `RELEASE_SEARCH_ROLLBACK_STATEMENTS` from
`groovemap_schema.postgres` in order. They drop the triggers (with the same brief lock creating
them took), then the functions, the procedure and the table. No `releases` row is touched.

## Master title search vector

catalog-api's master search branch, its year-filtered form and the masters half of the decade
facet all match with `to_tsvector('english', COALESCE(data->>'title', ''))` over `masters.data`.
Every match then reads the master's heap row, a page of about nine whole documents. On production,
'love' matches 71,692 of 2.6M masters, and the ranked branch reads 69,224 buffers for them (0.97
per match): 118 ms warm and 0.78 s cold. Masters are rarely toasted (188 MB of toast against 2.4
GB of heap), so the cost is the wide heap rather than detoasting.

`public.master_search (master_id VARCHAR PRIMARY KEY, title_tsv TSVECTOR NOT NULL, year TEXT)`
holds one narrow row per master, under the GIN index `idx_master_search_title_tsv`.
`title_tsv` is exactly `MASTER_TITLE_TSVECTOR`, the expression `idx_masters_fts` indexes, so
ranks and their order are unchanged. `year` is `MASTER_YEAR`, `data->>'year'` verbatim, as
text. catalog-api's `(year)::int` filter and its `'^[0-9]{4}$'` decade test therefore apply to
it unchanged, and no document value can make a capture fail, as a cast in a trigger could. It is
NULL only where the document has no year (6.9% of production's masters). `idx_masters_fts` stays until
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

Two engine changes from the facet change hold here too (see [Release search facet and filter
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
2.6M-row sample, about production's size, it took 53 s with every cache dropped and 48 s warm, so expect
about a minute on production. The drift check took 7 s (19 s without parallel workers). The side
table holds 228 MB of heap (91 bytes a row), 41 MB of GIN and 92 MB of primary key.

**Measured.** On PostgreSQL 18.6, against a 2.6M-row masters sample shaped like production's
(`generate.py`): 2.5 GB of heap, stored documents p50 816 / p90 1640 / p99 2347 bytes against
production's 771 / 1559 / 2438, and 'love' in 71,189 titles against production's 71,692. Today's 'love' ranked
branch reads 74,702 buffers on the sample, against 69,224 on production. These are catalog-api's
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
[`docs/audits/2026-11-08-master-title-search-vector`](../audits/2026-11-08-master-title-search-vector/README.md).

**Rollout and rollback.** The change is additive: apply the schema, run the backfill, check the
drift, then switch catalog-api's master statements to `master_search`.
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
each key they read. On production, the genre facet for 'love' reads 49,018 buffers for its 10,000 matches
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
`master_search.year` is, so the two halves of the decade facet stay alike.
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
toast 1.8 GB, 9.5 rows per heap page (production: 9.2), 'love' in 12,704 titles, 'rock' in 2,309,
'paradise' in 1,136. All warm. Production's 'love' has 497k matches, so its capped facets read 10,000.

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

At 0.28 s per batch, production's 2.08M heap pages make about 2,079 batches, about 10 minutes warm. Expect
more cold: fi4a's cold fill ran 1.5 times its warm one. A writer of `release_search` waits at most
one batch per statement. Every existing row gets a new version, so the side table grows by about
its own size (114 MB here, after a v0.11.0 table of 81 MB; production's is 1.6 GB today). A plain VACUUM
makes the old versions reusable. With concurrent loader-shaped writes (changed documents, changed
genres and country, a media backfill, `updated_at` refreshes, deletes, inserts) during the
backfill, no statement failed and drift afterwards was `(0, 0, 0)`. A round of those writes took
p50 1.42 s and at most 1.75 s, against 0.27 s without the backfill.

The triggers' cost per 1000-row loader statement, against the same statement with user triggers
disabled: a changed-document upsert +45 ms (fi4a's title vector alone: +28 ms), an insert +29 ms, a
media backfill that changes the block +24 ms. A media backfill that rewrites the same block, and an
`updated_at` refresh, cost nothing measurable.

The scripts are in
[`docs/audits/2026-11-08-release-search-facets`](../audits/2026-11-08-release-search-facets/README.md).
