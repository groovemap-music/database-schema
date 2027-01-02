# Graph counters, degree, and traversal

## The counter, degree, and aggregate relations

`catalog-api` reads node properties that `graphinator`'s post-import pass writes and that no
phase 0 view carried: the `Genre`, `Style`, and `Label` counters and the two `first_year`
values, plus the artist and release degrees. Re-aggregating them on request would turn a
property read into a traversal over the whole catalog, so the loaders write them into
relations of their own:

| Relation | Replaces | Key | Other indexes |
| --- | --- | --- | --- |
| `graph.genre_stats` | `Genre.release_count`, `.artist_count`, `.label_count`, `.style_count`, `.first_year` | `name` | `(first_year)` |
| `graph.style_stats` | `Style.release_count`, `.artist_count`, `.label_count`, `.genre_count`, `.first_year` | `name` | `(first_year)` |
| `graph.label_stats` | `Label.release_count`, `.artist_count`, `.genre_count` | `label_id` | `(release_count)` |
| `graph.artist_degree` | `size([(a)-[]-() \| 1])`, `COUNT { (a)--() }` | `artist_id` | `(degree DESC)` |
| `graph.release_degree_base` | the catalog half of `COUNT { (r)--() }` | `release_id` | — |
| [`graph.vertex_degree`](#the-per-vertex-degree) | nothing — an expansion-ordering heuristic with no Neo4j counterpart | `(kind, key)` | — |
| `graph.artist_genre` | a two-hop expansion `catalog-api` walks today | `(artist_id, genre_name)` | `(genre_name, artist_id)` |
| `graph.label_genre` | the same for labels | `(label_id, genre_name)` | `(genre_name, label_id)` |

`discogs-sql-loader` refreshes all of them on the `extraction_complete` message it already
handles, the same latch `graphinator` uses to start its own post-import pass.
`graph.vertex_degree` is refreshed on that latch too, but it is not a counter: nothing reads it
as a property, it orders frontier expansion in the path functions, and it has its own rebuild
in `graph.refresh_vertex_degree()`. Every count is a sum over the edge tables rather than a
re-read of a JSONB document.

**Four of them read back beside the rows of the label Neo4j carries them on.**
`graph.genre_vertex`, `graph.style_vertex`, `graph.label_vertex`, and `graph.artist_vertex`
are views that `LEFT JOIN` the storage relation (`graph.genre`, `graph.style`, `graph.label`,
`graph.artist`) to its counter relation (`genre_stats`, `style_stats`, `label_stats`,
`artist_degree`); `graph_schema.counter_properties` in the contract records which label carries
which counters. Each counter relation is unique on the join column, so the planner removes the
join outright for a query that reads no counter. A count reads zero where the loader has not
computed one yet, because every caller does arithmetic on it; `first_year` is deliberately not
defaulted, because an unknown first year must not read as year zero.

**`graph.release_degree` stays a relation of its own.** Release degree as Neo4j computes it
counts `COLLECTED` and `WANTS` edges, which `catalog-api` writes and the loader never sees. So
it is a view summing `graph.release_degree_base` against a live count over `user_collections`
and `user_wantlists`, and that live half is a pair of lateral counts no unique key makes
removable; folding it onto the `release` vertex would make every release read pay for it. It is
the one relation in the edge model split across two owners, `discogs-sql-loader` and
`catalog-api`, and the contract records it as such.

## Set-based `first_year` and the move-ledger indexes

`graph.genre_stats` and `graph.style_stats` fill `first_year` in one pass (`_first_year_by_tag` in
`pg/graph_bootstrap.py`): read each release's `year` once from `public.releases`, keep the positive decimal
years, and `min()` them per tag through the tag edge, `LEFT JOIN`ed to the vertex so a tag with no
dated release still gets `NULL`. The old form was a correlated subquery per tag over the
`graph.release` view, which re-read a release's document once for each tag it carries and probed
`provider_aliases` for a `gm_id` the counter never uses. The year test is unchanged: `^[0-9]+$` and
`> 0`, so `0`, `0000`, empty, padded and text years behave as before; the integration test runs both
bodies on the same malformed years and requires identical rows. On PostgreSQL 18 with 120,000
releases carrying one to three genres and styles: genre 1,041 ms to 135 ms, style 2,738 ms to 80 ms
(about 8 times and 34 times). The audit measured over 120 s against 33.7 s on production at 3.97M releases;
the production acceptance (35 s or less, identical values) is not reproduced here.

**Upgrade path.** Function and loader text only, no table change. The loader's `COUNTER_BODIES` in
`discogs-sql-loader` (`tableinator/graph_counters.py`) holds the same two bodies and must take the
same SQL; either side can deploy first because the two produce identical rows, and until the loader
changes it keeps its correlated form. Rollback is restoring the previous text.

`idx_catalog_item_moves_from_item_id` and `idx_catalog_item_moves_to_item_id` index the two foreign
keys to `catalog_items`. `common.identity` deletes orphaned `catalog_items`, and each such delete
checks both columns for a ledger row that still names the item; without an index the check scans the
ledger once per deleted item. With 150,000 ledger rows, deleting 150 orphaned items took 2,356 ms
without the indexes and 25 ms with them. Both are `CREATE INDEX IF NOT EXISTS` on a table that is
small or empty, additive, and safe to apply twice; rollback is `DROP INDEX`.

The other three keys the audit listed are deliberately not indexed. `users` rows are soft-erased and
never deleted, which is why `artifacts.created_by` and `extraction_history.triggered_by` see no
delete; no code path deletes `artifacts`, so `owned_copies.artifact_id` sees none either. Revisit if
one of those starts to delete. `observations.owned_copy_id` is indexed under the rarity and
observation index change.

## What Neo4j carries that the relational contract does not

`discogs-graph-enricher` writes three Artist properties, one relationship type, and two node properties
that this schema does not publish. The contract records them under
`graph_schema.neo4j_only`, and `scripts/check-contracts.py` holds that record to the same
standard as the counter parity claim: nothing is both published and Neo4j-only.

**Decision: Neo4j-only.** No relational reader of any of them is known, and publishing the edge
would add a relation of about 5.0 million rows (the distinct label-style pair count from Postgres; production has no `HAS_STYLE` edges yet) with no reader and no writer.
Publishing later is additive; the table below names the shape each would take.

| Neo4j | Carried as | If published later |
|---|---|---|
| `Artist.release_count`, `label_count`, `primary_genre` | node properties, written by the enricher | `graph.artist_stats` keyed on `artist_id`, joined into `graph.artist_vertex` beside `graph.artist_degree`, `discogs-sql-loader` as writer |
| `(:Label)-[:HAS_STYLE {release_count}]->(:Style)` | one edge per label and style, no cap, derived from `ON` and `IS` by post-import maintenance | a loader-written `graph.label_style` keyed `(label_id, style_name)`, derived from `graph.on_label` and `graph.in_style` |
| `ExtractionCompletion.stats_version` | integer property of the Neo4j `ExtractionCompletion` node, written by the enricher and read by `catalog-api` | none: a Neo4j node property, not a column |
| `MaintenanceCheckpoint.run_key` | property of the Neo4j `MaintenanceCheckpoint` node, now `<version>@stats-<N>` | none: a Neo4j-side checkpoint, distinct from `graph.extraction_latch` |

`counter_properties.labels.artist.properties` stays `["degree"]` on purpose: the check proves
every listed property is a column of `graph.artist_vertex`, and the three above are not.
`HAS_STYLE` is outside the relationship types `graph.find_shortest_path` walks, so that function,
the `graph_path` relations, and `edge_relations` (40) are unchanged. No index or constraint is
added or needed.

## The MEMBER_OF union

`graph.artist_member_of` is the one relation here derived from two others rather than projected
from a document, and it exists because the two stores disagree about how many relations
`MEMBER_OF` is.

In Neo4j it is one. A Discogs band membership, written by `graphinator` from an artist
document's `members` and `groups` blocks, and a MusicBrainz "member of band" assertion, written
by the graph enricher from `musicbrainz.relationships`, are the same relationship type to the
expander, so `shortestPath((a)-[:BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM*..d]-(b))` traverses
both without knowing which is which.

On the relational side it is two relations in two key spaces. `graph.member_of` is Discogs-only
and keyed on Discogs artist ids. The MusicBrainz half lives in `musicbrainz.relationships`,
keyed on MBIDs, and reaches a Discogs id only through `musicbrainz.artists.discogs_artist_id`.

**The half that is missing is the larger half.** The procedural pathfinder spike measured the
split on the production-scale catalog: 22,577 directed rows from Discogs against 36,189 from
MusicBrainz, so 61.6% of the `MEMBER_OF` edge class has MusicBrainz provenance. A path or alias
traversal that reads `graph.member_of` alone does not return the paths the Cypher it replaces
returns — it returns a different, smaller answer, silently. Both spikes reached the same
conclusion independently: the variable-length paths spike's `augment.sql` prototyped exactly this
union so the two engines would hold the same graph, and gkt.1 records it as "not optional".

So the key-space crossing is resolved once, at build time, into a materialized artist-to-artist
relation, rather than being paid per traversal step. The Discogs half is `graph.member_of`
entire — the relation is the provenance, and filtering it here would make the union disagree
with the relation it unions. The MusicBrainz half reads `graph.mb_rel_artist_artist`, so
"artist-to-artist", "both endpoints are stored", and "the relationship type the enricher would
have written" stay stated once, in that view, rather than restated here. Two filters are the
crossing's own: `DISTINCT`, because several MusicBrainz relationships — two membership spans of
the same band, or two MBIDs mapped to one Discogs artist — collapse to one Discogs pair and the
primary key would reject the second; and a self-membership guard, because two MBIDs resolving
to one Discogs id would otherwise manufacture an edge from an artist to itself that nobody
asserted.

`source` is in the primary key, alongside the pair. The same membership asserted by both
providers is therefore two rows rather than a collision, a consumer can ask what a path is
evidenced by, and a traversal that does not care simply does not read the column. The reverse
index is `(group_artist_id, member_artist_id)`, for the same reason every other edge table
carries one: a walk enters this relation from the group end as often as from the member end.

**It has no Neo4j counterpart.** There is no Neo4j relationship type this union corresponds
to — it is a relation the path functions read directly, and a consumer that wants the Discogs
membership alone goes on reading `graph.member_of`.

`graph.refresh_artist_member_of()` rebuilds it, and the contract records its owner:
**`discogs-sql-loader` calls it on the `extraction_complete` latch it already handles**, the
same latch the counter relations are recomputed on and the same one `graphinator` uses to start
its post-import pass. So the union costs no new scheduler, and it is rebuilt on the pass that
has just finished moving the rows it reads. Nothing in this repository calls it either; this is
a declaration.

```sql
SELECT * FROM graph.refresh_artist_member_of();
```

```
   source    | row_count
-------------+-----------
 discogs     |     22577
 musicbrainz |     36189
```

It is `TRUNCATE` then `INSERT`, for the reason [the bootstrap fill](graph-bootstrap.md#the-bootstrap-fill) has it:
the relation is a derivation, so a membership the sources no longer state has to leave, and an
upsert converges upward only. It reports one row per provenance and always both, so a rebuild
that finds no MusicBrainz half — an environment where `musicbrainz-sql-loader` has not run, or
one whose artists carry no `discogs_artist_id` — says so with a zero rather than looking like a
relation that is simply smaller than expected. The body it runs is the same text
`graph.bootstrap_fill()` inlines, so the one-off fill and the refresh cannot disagree about what
a membership is.

## The per-vertex degree

`graph.vertex_degree` is one `bigint` per vertex of the path traversal surface, holding its
undirected degree. It buys exactly two things, and both are ordering decisions rather than
access paths: which side of a bidirectional search to expand next, and which vertex of that
side's frontier to expand first. **Neither changes an answer.**

The procedural pathfinder spike measured it. Expanding the smaller-degree frontier first
removed the distance-5 variance outright — 1,774 ms down to 334 ms — with every path it
returned unchanged. It does not help distance 6 and made it slightly worse, so this is a
variance reducer and must not be sold as a fix. What makes it worth building anyway is the
price. One bigint per vertex is **97 MB** at catalog scale. The dense adjacency copy the
the earlier variable-length paths spike priced is **1,649 MB**, kept current against a growing
catalog, for 1.3× to 1.4×, and that spike's own verdict did not turn on it. Build the cheap
one.

| Relation | Key | Holds | Indexes |
| --- | --- | --- | --- |
| `graph.vertex_degree` | `(kind, key)` | `degree` | the primary key, and nothing else |

**`kind` is a one-byte discriminator, not a prefix on the key.** The pathfinder's node
identity is the pair `(kind, key)`, and it has to stay a pair: an equality on a concatenated
token — `'a:' || artist_id` — cannot use the text indexes the edge tables carry, so every
frontier step would degrade to a scan. `"char"` is PostgreSQL's one-byte internal type, which
is the whole point of a 97 MB relation: a vertex costs a byte and a bigint rather than a row
of text. The alphabet is the spike's own.

| `kind` | Vertex |
| --- | --- |
| `a` | artist |
| `g` | genre |
| `l` | label |
| `m` | master |
| `r` | release |
| `s` | style |

**It sums both directions of ten relations**, which are the traversal surface and nothing
else: the eight Discogs relations that the graph-table performance spike's `materialize.sql` indexes
both ways — `by_artist`, `master_by_artist`, `on_label`, `in_genre`, `in_style`,
`master_in_genre`, `master_in_style`, `derived_from` — plus the two artist-to-artist ones,
`alias_of` and [the MEMBER_OF union](#the-member_of-union). Those are the six relationship
types `_PATH_REL_TYPES` names in `catalog-api`: `BY`, `ON`, `IS`, `ALIAS_OF`, `MEMBER_OF`,
`DERIVED_FROM`. `part_of`, `sublabel_of`, `same_as`, `credited_on`, `credited_to`, and
`issued_on` are deliberately absent — a path query does not traverse them, so an endpoint of
one is not a neighbour an expansion would ever visit and counting it would misorder the
frontier rather than describe it.

Only a vertex that carries an edge gets a row. A genre nothing is filed under is absent
rather than zero, which is what keeps the relation the size of the traversal surface rather
than the size of the catalog; a lookup that misses reads as degree zero, which is what it is.

**A membership both provenances assert counts twice.** `graph.artist_member_of` carries
`source` in its key, so a band membership the Discogs documents and MusicBrainz both state is
two rows, and an expansion of that artist really does scan two rows. The number this relation
holds is therefore the rows an expansion will read, which is the quantity the ordering
decision is comparing; counting the distinct neighbour instead would understate the work by
exactly the rows the scan still has to do. The spike's prototype counts it the same way — its
`pf.edge` unions the Discogs and MusicBrainz halves with `UNION ALL` — so this relation
reproduces the measurement rather than a variant of it. The cost is that a dual-provenance
artist looks marginally busier than it is, which can only make the search expand the other
side first. No answer moves.

That is also the first of the two reasons its artist rows are **not** identical to
`graph.artist_degree`, which counts an artist the way Neo4j's `COUNT { (a)--() }` does. The
second is `same_as`: that counter includes the person-to-artist edge, because a `:Artist` node
carries it, and no path query traverses it. So the two are the same sum with two deliberate
substitutions, and the integration suite states them as arithmetic rather than as prose —
`vertex_degree = artist_degree − same_as + (artist_member_of − member_of)` holds for every
artist on the fixture, and where both substitutions are inert the two relations agree
outright.

**It has no Neo4j counterpart**, like [`graph.artist_member_of`](#the-member_of-union): there
is no Neo4j node property it corresponds to, and nothing but the path functions reads it.

`graph.refresh_vertex_degree()` rebuilds it, and the contract records its owner under
`graph_schema.vertex_degree`: **`discogs-sql-loader` calls it on the `extraction_complete`
latch it already handles**, with the counter relations and after
`graph.refresh_artist_member_of()`, which writes one of the ten relations it sums. It is a sum
over relations a loader writes a row at a time, so no loader can maintain it incrementally,
and running it on that latch costs no new scheduler. Nothing in this repository calls it.

```sql
SELECT * FROM graph.refresh_vertex_degree();
```

```
 kind | row_count
------+-----------
 a    |       …
 g    |      16
 l    |       …
 m    |       …
 r    |       …
 s    |     757
```

It is `TRUNCATE` then `INSERT` in one transaction, for the reason
[the bootstrap fill](graph-bootstrap.md#the-bootstrap-fill) has it: a vertex whose last edge was removed has to
lose its row, and an upsert converges upward only — that vertex would go on looking like a hub
and the search would keep expanding the wrong frontier. It reports one row per vertex kind and
always every kind, so a rebuild that finds no masters says so with a zero rather than looking
like a relation that is simply smaller than expected. The body it runs is the same text
`graph.bootstrap_fill()` inlines, so the one-off fill and the refresh cannot disagree about
what a degree counts.

## The shortest path

`graph.find_shortest_path` is the one Cypher call in this graph that cannot be a view:

```cypher
shortestPath((a)-[:BY|ON|IS|ALIAS_OF|MEMBER_OF|DERIVED_FROM*..d]-(b))
```

```sql
graph.find_shortest_path(
    from_kind  "char",      -- a g l m r s, the vertex discriminator
    from_key   text,
    to_kind    "char",
    to_key     text,
    max_depth  int DEFAULT 6   -- clamped server-side to [1, 10]
) RETURNS TABLE (found boolean, depth int, nodes text[], rels text[])
```

It is the procedural pathfinder spike's prototype, ported with the argument that makes it
correct. It reads the ten relations [the per-vertex degree](#the-per-vertex-degree) sums,
undirected, so MEMBER_OF crosses both provenances through
[the union](#the-member_of-union) and never `graph.member_of` alone. It writes no graph
relation and no persistent relation of any kind.

`(kind, key)` is two arguments rather than one `'a:5665'` token, for the reason the degree is
keyed the same way: an equality on a concatenation cannot use the `text` indexes the edge
tables already carry. `nodes` returns that identity, one `kind:key` entry per vertex from the
source to the target; the key half is exactly what the Cypher returns per node —
`coalesce(node.id, node.name)`, so a Genre or a Style is its name and every other vertex is
its Discogs id — and the pair is what keeps the answer unambiguous, because an Artist and a
Release can hold the same numeric key. `rels` is one entry shorter and carries the
relationship type of each hop, **never the provenance**: Neo4j holds both halves of MEMBER_OF
in one relationship space and reports one type, and projecting `source` would cost a heap
fetch on every backward hop, because the reverse index `(group_artist_id, member_artist_id)`
does not cover it. A search that finds nothing returns one row with `found` false and the
other three columns null, where the Cypher returns no row at all.

### Why a procedural body

The variable-length paths spike measured three level-synchronous searches and concluded that
what separates PostgreSQL from Neo4j here is not storage and not the index but that "Neo4j's
shortest-path expander can stop in the middle of a level and a SQL statement cannot". That is
true of a SQL statement. It is not true of a PL/pgSQL loop.

A level-synchronous expansion is one statement per level: it joins the whole frontier against
the whole edge surface and produces the whole next level. At level 3 out of that spike's seed
artist the frontier is 1,251,839 vertices, the join yields 11,006,163 candidate arrivals, and
1.3% of them are new — while the answer was inside the first fraction of that level and the
statement had no way to say so. Here the unit of work is **one vertex**, and two statements
run for each of them:

- a **touch probe**, a LATERAL subquery carrying its own `LIMIT` so the planner cannot pull it
  up into a join and must probe the seen set's primary key once per candidate neighbour, with
  an outer `LIMIT 1` that stops the scan at the first hit;
- an **expansion**, `INSERT … ON CONFLICT DO NOTHING` of the neighbours neither side has seen.

If the probe hits, the function returns and the rest of the level is never materialised. Both
statements are plain SQL inside PL/pgSQL, so a search that expands 3,000 vertices pays for two
plans rather than six thousand.

### Why first touch is exact

9c8.3 warns that "stopping the moment the frontiers touch is the version of this algorithm
that is off by one", and it is right about the version it describes — one that compares the
two **frontiers**. This one compares each newly reachable vertex against the whole of the
opposite **seen** set.

Let `df` and `db` be the depths to which the forward and backward searches are **complete**,
and let the invariant be: no path of length `df + db` or shorter exists. Suppose the forward
side expands level `df + 1` and a probe on a frontier vertex finds a neighbour in the backward
seen set at depth `b ≤ db`. That witnesses a walk of length `df + 1 + b`. By the invariant the
true distance is at least `df + db + 1`, and `df + 1 + b ≤ df + 1 + db`. So the witnessed walk
has length exactly `df + db + 1`, which is the true distance. Every touch found anywhere in
that level has the same length, so there is no better one to look for — and, incidentally, the
order within a level is free.

Three things in the body are that argument's preconditions rather than incidental structure:

- **A completed depth advances only after its level finishes.** `df` and `db` are what the
  invariant is stated over; advancing one mid-level would assert a completeness the search has
  not reached.
- **The opposite seen set is frozen for the duration of a level.** The expansion writes rows
  for the side being expanded and no other, so `b ≤ db` holds for every probe in the level
  rather than for the first one only.
- **The distance is derived from the recorded depths**, not from `df + db + 1`. The two are
  equal by the argument above; reading it off the data means a mistake in the argument shows
  up as a disagreement with Neo4j instead of as a silently wrong answer.

### The seen set

One request-scoped relation, and the spike is emphatic about all three of its properties.

| | |
| --- | --- |
| Relation | `pg_temp.graph_path_seen`, created on the session's first call |
| Shape | `TEMPORARY … ON COMMIT DELETE ROWS` |
| Key | `(side, kind, key)` |
| Secondary index | `(side, depth, kind, key)` |

**`TEMPORARY`, not `UNLOGGED`.** The spike's harness used `UNLOGGED` only so plans could be
captured from a second connection, and it says so; two concurrent path requests against one
unlogged table would corrupt each other's search. A temporary relation is per-session, which
is what makes concurrent searches independent — the integration suite runs two at once in two
sessions and reads back two relations in two temporary schemas.

**`ON COMMIT DELETE ROWS`**, because the spike's per-call `TRUNCATE` was about 4 ms of a 5.2 ms
floor, paid by every call including the ones that expand nothing. The emptying is the commit's
work now. A second call inside the same transaction still clears the relation first, with a
`DELETE` that costs nothing in the ordinary case because there is nothing in it.

**No second frontier relation.** The frontier is `side = s AND depth = d` over the relation
being written anyway, which the secondary index makes an index-only scan of the level. An
earlier revision of the spike's harness kept a separate queue — the obvious shape — and it
cost a second heap insert, a second index insert, and a sequence `nextval` for every vertex
discovered; dropping it cut the worst measured case by about two fifths.

**Not an hstore and not an array.** A PL/pgSQL variable is passed into a SQL statement by value
and re-serialised on every statement, so an hstore seen set is three to six times faster below
a few thousand vertices and does not finish at all above a hundred thousand. The crossover is
inside the range this workload visits, and the spike measured the hstore variant rather than
asserting it.

### Expansion order

The search expands one vertex of the smaller frontier at a time, in ascending
`graph.vertex_degree` order, and chooses the side whose frontier has the smaller summed
degree. **Neither choice can change an answer** — the order within a level is free, by the
argument above — and both change the cost enormously, because a level here mixes vertices of
degree 4 with Genre vertices of degree ~137,000 and the search pays for whatever it expands
*before* it touches. Expanding cheap vertices first is free insurance: if a cheap vertex
touches, the hub is never expanded at all, and if none does, the hub is expanded exactly as it
would have been. A vertex with no row in the degree relation reads as degree zero, so a degree
relation that has never been refreshed degrades the ordering to arbitrary rather than breaking
the search.

### The depth cap, and where it diverges from the spike

`[1, 10]` with a default of 6, clamped server-side. That is `MIN_PATH_DEPTH`, `MAX_PATH_DEPTH`,
and `DEFAULT_PATH_DEPTH` in `catalog-api`'s `neo4j_queries.py`, unchanged: the Cypher clamps
because it interpolates the number as a literal and an unbounded value produces an exhaustive
bidirectional search, and this clamps so the replacement cannot be asked for something the
Cypher would have refused.

**This is not the spike's recommendation.** The procedural pathfinder spike recommended a cap of 4,
and called it its strongest single recommendation: at cap 10 a distance-6 pair costs 4.1 s on
its cloud machine against 10.5 ms at cap 4, and nothing in this catalog is answerable at 5 or 6
inside the request budget on either engine. The owner chose 10 anyway, for exact parity with
The Cypher this replaces — a caller that asks for 10 today gets the answer for 10 — and accepts
seconds beyond depth 4 for it. Lowering the default is a change to the callers' contract rather
than to this function, and the spike's argument for making it is on the record.

## The bounded Explore traversal

`graph.explore_traversal` replaces `catalog-api`'s other variable-length Cypher workload. It
starts at one vertex, walks the same ten undirected relations as the shortest-path function,
and returns the nearest discovered Artist, Label, Genre, and Style vertices with the path that
reached each one:

```sql
graph.explore_traversal(
    from_kind  "char",      -- a g l m r s, the vertex discriminator
    from_key   text,
    hops       int DEFAULT 2,   -- clamped server-side to [1, 3]
    row_limit  int DEFAULT 100  -- mandatory: NULL is rejected
) RETURNS TABLE (
    id text, name text, type text, path_names text[], rel_types text[], dist int
)
```

The walk is breadth-first. A newly discovered vertex records its parent and the relationship
used to reach it in the same session-local `pg_temp.graph_path_seen` relation described above;
a recursive walk back through those parent pointers produces `path_names` and `rel_types`.
`dist` is the recorded breadth-first depth, `id` is the Discogs id for Artist and Label or the
name for Genre and Style, and `name` falls back to that id when the graph relation has no name
row. As with `graph.find_shortest_path`, the relationship array reports `BY`, `ON`, `IS`,
`ALIAS_OF`, `MEMBER_OF`, or `DERIVED_FROM`, never the MEMBER_OF provenance.

`hops` is clamped to `[1, 3]`, with a default of 2. The upper bound is intentionally the
product's existing Explore cap: the procedural pathfinder spike measured the procedural
`*1..3` walk at 14.9 ms p95 locally and 48.7 ms p95 on its cloud machine, so it did not find a
reason to reduce the supported depth. Raising the cap is a separate performance decision the
spike did not measure.

**The row limit is part of the safety contract, not a presentation option.** The function
defaults it to 100 and rejects `NULL`; a non-negative value is required. The earlier relational
translation took 21.4 seconds at three hops because it materialised the full traversal before
applying the limit. Breadth-first discovery produces vertices in non-decreasing distance order,
so this implementation stops expanding as soon as it has discovered enough qualifying rows,
then applies the requested limit to the deterministic `(dist, kind, key)` order. The spike
measured that bounded form at roughly 15 ms locally — about 1,400 times faster — and records the
limit as the entire reason the three-hop workload passes.

The function creates no second queue and no persistent state. It reuses
`pg_temp.graph_path_seen`, keyed by `(side, kind, key)` and indexed by
`(side, depth, kind, key)`, as both the visited set and the frontier. The relation remains
`TEMPORARY ... ON COMMIT DELETE ROWS`, so concurrent sessions cannot see one another's walk;
each call clears any rows left by an earlier call in the same transaction before inserting its
start vertex.

Both functions depend on loader-refreshed relations whose ownership is explicit rather than
implied. `graph.artist_member_of`, rebuilt by `graph.refresh_artist_member_of()`, supplies the
Discogs-plus-MusicBrainz MEMBER_OF union; `graph.vertex_degree`, rebuilt by
`graph.refresh_vertex_degree()`, orders shortest-path expansion. **`discogs-sql-loader` owns
both refreshes** and calls them on its `extraction_complete` latch, with the degree refresh
after the MEMBER_OF refresh. Explore reads the union but does not read the degree, because a
one-sided breadth-first walk has no choice of search side to optimise.
