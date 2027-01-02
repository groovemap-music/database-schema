# Insights: release rarity

## Rarity by label and by artist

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
and the GIN indexes are `CREATE INDEX IF NOT EXISTS` on a table that is empty on production, so the change is instant and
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

## Rarity tier browse and observation indexes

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
empty on production and the build is instant. On a populated database, build them first by hand with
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
