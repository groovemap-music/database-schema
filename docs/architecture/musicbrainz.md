# MusicBrainz relationships

## MusicBrainz relationships: index retirement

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
table is empty on production. Rollback is `CREATE INDEX idx_mb_rels_source ON musicbrainz.relationships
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

## MusicBrainz relationships: the hash key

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
