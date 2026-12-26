# Graph schema

The `graph` schema re-presents the catalog as relational vertex and edge projections matching
the graph the Neo4j enrichers build. Sixty-eight relations, declared in
the `graph_*` modules of [`src/groovemap_schema/pg/`](../../src/groovemap_schema/pg/__init__.py), in order in
[`pg/graph.py`](../../src/groovemap_schema/pg/graph.py): thirty-one loader-written tables and thirty-seven read-only views over tables
declared elsewhere in the same package. The schema is additive within persistence contract v1:
[the persistence compatibility contract](../../contracts/persistence/) records every relation
with its shape and its owner, and the text key rule as additive objects of
version 1.

**This repository declares every relation and writes rows into none of them.** An empty table
on a fresh database is the expected state, not a fault. `discogs-sql-loader` owns most of
them, `musicbrainz-sql-loader` owns the MusicBrainz half and co-owns the shared medium
vocabulary, `catalog-api` owns the personal-collection views, and
[`graph.release_degree`](graph-relations.md#the-counter-degree-and-aggregate-relations) is the one relation
split across two owners. The contract names the owner of each. The schema also declares
[`graph.bootstrap_fill()`](graph-bootstrap.md#the-bootstrap-fill), which can write those rows on request, but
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
[cross-provenance MEMBER_OF union](graph-relations.md#the-member_of-union), and the twenty-ninth is
`graph.vertex_degree`, [the per-vertex degree](graph-relations.md#the-per-vertex-degree) that orders frontier
expansion. Both are derived from the relations above them rather than from a document, and
both exist for [the shortest-path function](graph-relations.md#the-shortest-path) that reads them. The thirtieth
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

## Neo4j type to relation mapping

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
[the counter relations](graph-relations.md#the-counter-degree-and-aggregate-relations).

| Neo4j label | Relation | Shape | Key column | Other columns |
| --- | --- | --- | --- | --- |
| `:Artist` | `graph.artist` | view | `artist_id` | `name`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Label` | `graph.label` | view | `label_id` | `name`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Master` | `graph.master` | view | `master_id` | `title`, `year`, `genres`, `styles`, `gm_item_id`, `hash`, `updated_at`, `gm_id` |
| `:Release` | `graph.release` | view | `release_id` | `title`, `year`, `country`, `genres`, `styles`, `media_families`, `gm_item_id`, `hash`, `updated_at`, `formats`, `catalog_number`, `gm_id` |
| `:Genre` | `graph.genre` | **table** | `name` | — |
| `:Style` | `graph.style` | **table** | `name` | — |
| `:Person` | `graph.person` | **table** | `name` (hashed, see [Keys over free text](graph-keys.md#keys-over-free-text)) | — |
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
[Keys over free text](graph-keys.md#keys-over-free-text)). The extension is created by the initializer and each index is guarded on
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
[Keys over free text](graph-keys.md#keys-over-free-text) sets out.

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

## MusicBrainz relationship edges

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

## Credits, companies, and media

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
[Keys over free text](graph-keys.md#keys-over-free-text). `graph.person` reads both
`releases.data->'extraartists'` and `->'tracklist'[].extraartists` (and their `sub_tracks`,
gm-database-schema-ug3v) so a person credited only on a track, never on the release itself,
is still a `:Person` row rather than a `graph.track_credited_on` edge referencing a vertex this
relation never publishes.

## Track credits and track performers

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
[the bootstrap fill](graph-bootstrap.md#the-bootstrap-fill)).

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
built for this shape: see its docstring in `src/groovemap_schema/pg/graph_views.py` for the four cases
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
`track_credited_on_key` unique index itself; see [Keys over free text](graph-keys.md#keys-over-free-text).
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
[`embedding_pipeline`](vectors.md#embedding_pipeline)) already covers both relations on the initializer's
next run — no grant list to update, which is the whole reason that grant is schema-wide rather
than an enumerated relation list.

## Fidelity notes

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

## The text key rule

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
