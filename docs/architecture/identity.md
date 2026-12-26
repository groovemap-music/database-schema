# Identity

[ADR 0009](https://github.com/groovemap-music/design/blob/main/docs/adr/0009-native-identity-and-provider-aliases.md)
adds GrooveMap-minted UUIDv7 identity for five entities in PostgreSQL, so every catalog row
and physical copy has an id that does not depend on any one provider staying alive or
consistent. Six new tables carry this, declared in `_IDENTITY_TABLES` in
[`src/groovemap_schema/pg/identity.py`](../../src/groovemap_schema/pg/identity.py), part of `_USER_TABLES` after `users`,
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

## Discogs dump version

The four Discogs entity tables (`artists`, `labels`, `masters`, `releases`) carry an additive,
nullable `dump_version TEXT` column: the version of the dump a row was last written from, as the
producer stamps it on every record. `discogs-sql-loader` guards each upsert with it, so a late event
from an older dump cannot overwrite a newer row. There is no default and no backfill, so a row
written before the column reads NULL (version unknown). This repository declares the column only;
apply the schema before deploying a loader that names it.

## MusicBrainz dump version

The four `musicbrainz.*` entity tables (`artists`, `labels`, `releases`, `release_groups`) carry an
additive, nullable `dump_version TEXT` column: the version of the dump a row was last written from,
as the producer stamps it on every record. `musicbrainz-sql-loader` guards each upsert with it, so a
late event from an older dump cannot overwrite a newer row. There is no default and no backfill, so a
row written before the column reads NULL (version unknown). This repository declares the column
only; apply the schema before deploying a loader that names it.

## Superseded catalog items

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
