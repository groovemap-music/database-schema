# Unread indexes retired

[`docs/audits/2026-11-14-unread-index-drops.md`](../audits/2026-11-14-unread-index-drops.md) holds the evidence for
each of these and for the indexes that stay. Sixteen indexes with no scan on lux and no reader in any consumer
repository are dropped, which frees about 14.6 GiB on lux (15.7 GB):

- the `hash` index on each of the four Discogs entity tables;
- the name and title hash indexes on `artists`, `labels`, `masters` and `releases`, and on the MusicBrainz artists and
  labels (they replace the hash migration above, which now only clears a v0.6.0 btree of the same name);
- the GIN indexes `idx_releases_identifiers`, `idx_releases_companies` and `idx_releases_labels`;
- `insights.idx_release_rarity_gem`, `musicbrainz.idx_mb_links_mbid` (a left prefix of the unique key) and
  `graph.track_by_artist_reverse`.

Each keeps its statement in `src/groovemap_schema/pg/`, under the same name and in the same place, as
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
  migration still restores those columns' NOT NULL (see [Keys over free text](graph-keys.md#keys-over-free-text)).
  `graph.same_as_person_name_hash` stays: the embedding pipeline joins the credits to `same_as` by name.
- The search filter indexes `idx_releases_year`, `idx_masters_year`, `idx_releases_genres` and
  `idx_releases_media_families`, 232 MB (gm-catalog-api-q6fy). `catalog-api`'s release filters read
  `public.release_search`, its year filter casts to `int`, and its master branch filters `master_search`,
  so no query reaches them. `idx_releases_country` stays.
