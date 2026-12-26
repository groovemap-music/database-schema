# Initializer architecture

`database-schema` owns the executable Neo4j and PostgreSQL definitions, their compatibility
contract, and the one-shot initializer image. Deployment owns credentials, service ordering,
resource policy, and the released image digest. Schema implementation files do not move into
deployment.

```mermaid
flowchart LR
    DI[discogs-ingestion] -->|owns| DE[Discogs event contract]
    MI[musicbrainz-ingestion] -->|owns| ME[MusicBrainz event contract]
    DS[database-schema] -->|owns| PC[Persistence contract and initializer image]
    RT[python-libraries / groovemap-runtime] -->|owns| CL[Database driver and pool implementations]
    API[catalog-api] -->|owns| AC[Consumer API contract]
    DEP[deployment] -->|owns| OP[Credentials, configuration, ordering, image digest]
    PC -->|declares| PG[(PostgreSQL schema)]
    PC -->|declares| N[(Neo4j schema)]
    PG -->|projects| GV[graph schema: relational tables and views]
    PC -. uses .-> CL
    OP -. runs .-> PC
```

The source-specific ingestion repositories own their event shapes. This repository owns only
the persistence definitions and compatibility metadata; it does not own producer payloads,
consumer API shape, credentials, or rollout orchestration. The former combined
`catalog-ingestion` repository is retired and is not an active owner.


## Contents

Each area has its own page under `architecture/`. The sections below are the ones this page held
before it was split (gm-database-schema-i0y7). Each keeps its anchor here, so a link to
`architecture.md#<section>` lands on the entry that links to where the section lives now.

- [The initializer](architecture/initializer.md): execution flow, the health and failure contract, initializers started together, declared columns and the applied version, and schema init beside a long-running transaction.
  - <a id="execution-flow"></a>[Execution flow](architecture/initializer.md#execution-flow)
  - <a id="health-and-failure-contract"></a>[Health and failure contract](architecture/initializer.md#health-and-failure-contract)
    - <a id="initializers-started-together"></a>[Initializers started together](architecture/initializer.md#initializers-started-together)
    - <a id="declared-columns-and-the-applied-version"></a>[Declared columns and the applied version](architecture/initializer.md#declared-columns-and-the-applied-version)
    - <a id="schema-init-and-a-running-rarity-job"></a>[Schema init and a running rarity job](architecture/initializer.md#schema-init-and-a-running-rarity-job)
- [Integration tiers](architecture/integration-tiers.md): the real-engine integration tiers, the Neo4j half alone, and the PostgreSQL 19 GA upgrade note.
  - <a id="integration-tiers"></a>[Integration tiers](architecture/integration-tiers.md#integration-tiers)
    - <a id="running-the-neo4j-half-alone"></a>[Running the Neo4j half alone](architecture/integration-tiers.md#running-the-neo4j-half-alone)
    - <a id="upgrade-note-the-move-to-postgresql-19-ga"></a>[Upgrade note: the move to PostgreSQL 19 GA](architecture/integration-tiers.md#upgrade-note-the-move-to-postgresql-19-ga)
- [The Neo4j schema](architecture/neo4j.md): the Neo4j media schema, person credit counts, and the Neo4j identity projection.
  - <a id="neo4j-media-schema"></a>[Neo4j media schema](architecture/neo4j.md#neo4j-media-schema)
    - <a id="person-credit-counts"></a>[Person credit counts](architecture/neo4j.md#person-credit-counts)
  - <a id="neo4j-identity-projection"></a>[Neo4j identity projection](architecture/neo4j.md#neo4j-identity-projection)
- [Identity](architecture/identity.md): native identity (ADR 0009), the Discogs and MusicBrainz dump versions, and superseded catalog items.
  - <a id="identity"></a>[Identity](architecture/identity.md#identity)
    - <a id="discogs-dump-version"></a>[Discogs dump version](architecture/identity.md#discogs-dump-version)
    - <a id="musicbrainz-dump-version"></a>[MusicBrainz dump version](architecture/identity.md#musicbrainz-dump-version)
    - <a id="superseded-catalog-items"></a>[Superseded catalog items](architecture/identity.md#superseded-catalog-items)
- [The precomputed Identity Ledger](architecture/identity-ledger.md): maintained per item, verified against a full recompute, the v0.6.3 upgrade, measurements and rollback.
  - <a id="the-precomputed-identity-ledger"></a>[The precomputed Identity Ledger](architecture/identity-ledger.md#the-precomputed-identity-ledger)
    - <a id="maintained-per-item"></a>[Maintained per item](architecture/identity-ledger.md#maintained-per-item)
    - <a id="verifying-against-a-full-recompute"></a>[Verifying against a full recompute](architecture/identity-ledger.md#verifying-against-a-full-recompute)
    - <a id="upgrading-from-v063"></a>[Upgrading from v0.6.3](architecture/identity-ledger.md#upgrading-from-v063)
    - <a id="measured"></a>[Measured](architecture/identity-ledger.md#measured)
    - <a id="rolling-back"></a>[Rolling back](architecture/identity-ledger.md#rolling-back)
- [Activity](architecture/activity.md): first-party activity (ADR 0010), keyset paging, and event idempotency.
  - <a id="activity"></a>[Activity](architecture/activity.md#activity)
    - <a id="keyset-paging-over-activity-tables"></a>[Keyset paging over activity tables](architecture/activity.md#keyset-paging-over-activity-tables)
    - <a id="event-idempotency-across-partitions"></a>[Event idempotency across partitions](architecture/activity.md#event-idempotency-across-partitions)
- [Insights: release rarity](architecture/insights.md): rarity by label and by artist, and the rarity tier browse and observation indexes.
  - <a id="rarity-by-label-and-by-artist"></a>[Rarity by label and by artist](architecture/insights.md#rarity-by-label-and-by-artist)
  - <a id="rarity-tier-browse-and-observation-indexes"></a>[Rarity tier browse and observation indexes](architecture/insights.md#rarity-tier-browse-and-observation-indexes)
- [The PostgreSQL inventory](architecture/inventory.md): every table by area and the module that declares it, and the migrations the statement lists carry.
- [MusicBrainz relationships](architecture/musicbrainz.md): the retired `source_mbid` index and the relationship hash key.
  - <a id="musicbrainz-relationships-index-retirement"></a>[MusicBrainz relationships: index retirement](architecture/musicbrainz.md#musicbrainz-relationships-index-retirement)
  - <a id="musicbrainz-relationships-the-hash-key"></a>[MusicBrainz relationships: the hash key](architecture/musicbrainz.md#musicbrainz-relationships-the-hash-key)
- [Media, catalog identifiers, and manufacturing credits](architecture/media.md): the PostgreSQL media schema and ADR 0011's identifiers, companies and release country.
  - <a id="postgresql-media-schema"></a>[PostgreSQL media schema](architecture/media.md#postgresql-media-schema)
  - <a id="catalog-identifiers-manufacturing-credits-and-release-country"></a>[Catalog identifiers, manufacturing credits, and release country](architecture/media.md#catalog-identifiers-manufacturing-credits-and-release-country)
- [Loader coordination](architecture/loader-coordination.md): the extraction latch and the durable derived-refresh job state.
  - <a id="loader-extraction-latch-coordination"></a>[Loader extraction-latch coordination](architecture/loader-coordination.md#loader-extraction-latch-coordination)
  - <a id="durable-derived-refresh-job-state"></a>[Durable derived-refresh job state](architecture/loader-coordination.md#durable-derived-refresh-job-state)
- [Reload seen lists](architecture/reload-seen-lists.md): the lists both SQL loaders share for stale-row purges.
  - <a id="reload-seen-lists"></a>[Reload seen lists](architecture/reload-seen-lists.md#reload-seen-lists)
    - <a id="the-lists"></a>[The lists](architecture/reload-seen-lists.md#the-lists)
    - <a id="intact-or-lost-the-registry"></a>[Intact or lost: the registry](architecture/reload-seen-lists.md#intact-or-lost-the-registry)
    - <a id="appending-in-the-batch-path"></a>[Appending in the batch path](architecture/reload-seen-lists.md#appending-in-the-batch-path)
    - <a id="the-purge"></a>[The purge](architecture/reload-seen-lists.md#the-purge)
    - <a id="shadow-mode"></a>[Shadow mode](architecture/reload-seen-lists.md#shadow-mode)
    - <a id="musicbrainz-the-no-op-check"></a>[MusicBrainz: the no-op check](architecture/reload-seen-lists.md#musicbrainz-the-no-op-check)
    - <a id="measured-1"></a>[Measured](architecture/reload-seen-lists.md#measured)
    - <a id="upgrade-rollout-and-rollback"></a>[Upgrade, rollout and rollback](architecture/reload-seen-lists.md#upgrade-rollout-and-rollback)
    - <a id="what-each-loader-implements"></a>[What each loader implements](architecture/reload-seen-lists.md#what-each-loader-implements)
- [Title search](architecture/search.md): the release and master title search vectors and the release search facets and filters.
  - <a id="release-title-search-vector"></a>[Release title search vector](architecture/search.md#release-title-search-vector)
  - <a id="master-title-search-vector"></a>[Master title search vector](architecture/search.md#master-title-search-vector)
  - <a id="release-search-facet-and-filter-attributes"></a>[Release search facet and filter attributes](architecture/search.md#release-search-facet-and-filter-attributes)
- [Graph schema](architecture/graph.md): the `graph` schema: the Neo4j mapping, MusicBrainz edges, credits, companies, media, and the text key rule.
  - <a id="graph-schema"></a>[Graph schema](architecture/graph.md#graph-schema)
    - <a id="neo4j-type-to-relation-mapping"></a>[Neo4j type to relation mapping](architecture/graph.md#neo4j-type-to-relation-mapping)
    - <a id="musicbrainz-relationship-edges"></a>[MusicBrainz relationship edges](architecture/graph.md#musicbrainz-relationship-edges)
    - <a id="credits-companies-and-media"></a>[Credits, companies, and media](architecture/graph.md#credits-companies-and-media)
    - <a id="track-credits-and-track-performers"></a>[Track credits and track performers](architecture/graph.md#track-credits-and-track-performers)
    - <a id="fidelity-notes"></a>[Fidelity notes](architecture/graph.md#fidelity-notes)
    - <a id="the-text-key-rule"></a>[The text key rule](architecture/graph.md#the-text-key-rule)
- [Graph keys](architecture/graph-keys.md): keys over free text and the `graph.issued_on` key order.
  - <a id="keys-over-free-text"></a><a id="keys-over-free-text-1"></a>[Keys over free text](architecture/graph-keys.md#keys-over-free-text)
    - <a id="what-the-audit-found"></a><a id="what-the-audit-found-1"></a>[What the audit found](architecture/graph-keys.md#what-the-audit-found)
    - <a id="the-two-keys-that-stay-btrees"></a><a id="the-two-keys-that-stay-btrees-1"></a>[The two keys that stay btrees](architecture/graph-keys.md#the-two-keys-that-stay-btrees)
    - <a id="upgrading-an-existing-database"></a><a id="upgrading-an-existing-database-1"></a>[Upgrading an existing database](architecture/graph-keys.md#upgrading-an-existing-database)
    - <a id="after-the-first-load-rebuild-the-credit-keys"></a><a id="after-the-first-load-rebuild-the-credit-keys-1"></a>[After the first load: rebuild the credit keys](architecture/graph-keys.md#after-the-first-load-rebuild-the-credit-keys)
  - <a id="the-graphissued_on-key-order"></a><a id="the-graphissued_on-key-order-1"></a>[The `graph.issued_on` key order](architecture/graph-keys.md#the-graphissued_on-key-order)
- [Graph counters, degree, and traversal](architecture/graph-relations.md): the counter and degree relations, `first_year`, the MEMBER_OF union, the shortest path and the Explore traversal.
  - <a id="the-counter-degree-and-aggregate-relations"></a>[The counter, degree, and aggregate relations](architecture/graph-relations.md#the-counter-degree-and-aggregate-relations)
  - <a id="set-based-first_year-and-the-move-ledger-indexes"></a>[Set-based `first_year` and the move-ledger indexes](architecture/graph-relations.md#set-based-first_year-and-the-move-ledger-indexes)
  - <a id="what-neo4j-carries-that-the-relational-contract-does-not"></a>[What Neo4j carries that the relational contract does not](architecture/graph-relations.md#what-neo4j-carries-that-the-relational-contract-does-not)
  - <a id="the-member_of-union"></a>[The MEMBER_OF union](architecture/graph-relations.md#the-member_of-union)
  - <a id="the-per-vertex-degree"></a>[The per-vertex degree](architecture/graph-relations.md#the-per-vertex-degree)
  - <a id="the-shortest-path"></a>[The shortest path](architecture/graph-relations.md#the-shortest-path)
    - <a id="why-a-procedural-body"></a>[Why a procedural body](architecture/graph-relations.md#why-a-procedural-body)
    - <a id="why-first-touch-is-exact"></a>[Why first touch is exact](architecture/graph-relations.md#why-first-touch-is-exact)
    - <a id="the-seen-set"></a>[The seen set](architecture/graph-relations.md#the-seen-set)
    - <a id="expansion-order"></a>[Expansion order](architecture/graph-relations.md#expansion-order)
    - <a id="the-depth-cap-and-where-it-diverges-from-the-spike"></a>[The depth cap, and where it diverges from the spike](architecture/graph-relations.md#the-depth-cap-and-where-it-diverges-from-the-spike)
  - <a id="the-bounded-explore-traversal"></a>[The bounded Explore traversal](architecture/graph-relations.md#the-bounded-explore-traversal)
- [The bootstrap fill and SQL/PGQ removal](architecture/graph-bootstrap.md): the non-authoritative bootstrap fill and the SQL/PGQ removal.
  - <a id="the-bootstrap-fill"></a>[The bootstrap fill](architecture/graph-bootstrap.md#the-bootstrap-fill)
  - <a id="sqlpgq-removal"></a>[SQL/PGQ removal](architecture/graph-bootstrap.md#sqlpgq-removal)
- [Vector embeddings and the embedding pipeline role](architecture/vectors.md): pgvector, `public.artist_embeddings`, the `embedding_pipeline` role, and the HNSW indexes.
  - <a id="vector-embeddings-and-the-embedding-pipeline-role"></a>[Vector embeddings and the embedding pipeline role](architecture/vectors.md#vector-embeddings-and-the-embedding-pipeline-role)
    - <a id="publicartist_embeddings"></a>[`public.artist_embeddings`](architecture/vectors.md#publicartist_embeddings)
    - <a id="embedding_pipeline"></a>[`embedding_pipeline`](architecture/vectors.md#embedding_pipeline)
    - <a id="the-artist-embeddings-hnsw-index"></a>[The artist embeddings HNSW index](architecture/vectors.md#the-artist-embeddings-hnsw-index)
      - <a id="building-the-artist-hnsw-index"></a>[Building the artist HNSW index](architecture/vectors.md#building-the-artist-hnsw-index)
      - <a id="serving-knn-through-the-monthly-refresh-per-version-partial-indexes"></a>[Serving kNN through the monthly refresh: per-version partial indexes](architecture/vectors.md#serving-knn-through-the-monthly-refresh-per-version-partial-indexes)
      - <a id="the-bulk-recompute-load-order-whole-table-index-only"></a>[The bulk-recompute load order (whole-table index only)](architecture/vectors.md#the-bulk-recompute-load-order-whole-table-index-only)
      - <a id="querying-it-iterative-index-scans-for-filtered-queries"></a>[Querying it: iterative index scans for filtered queries](architecture/vectors.md#querying-it-iterative-index-scans-for-filtered-queries)
- [Precomputed similar-artist lists (ADR 0013, D serving mode)](architecture/similar-artists.md): compact per-artist lists, creating, publishing and retiring a release, the storage measurement, and rollback.
  - <a id="precomputed-similar-artist-lists-adr-0013-d-serving-mode"></a>[Precomputed similar-artist lists (ADR 0013, D serving mode)](architecture/similar-artists.md#precomputed-similar-artist-lists-adr-0013-d-serving-mode)
    - <a id="compact-per-artist-lists-gm-database-schema-hqjp"></a>[Compact per-artist lists (gm-database-schema-hqjp)](architecture/similar-artists.md#compact-per-artist-lists-gm-database-schema-hqjp)
    - <a id="creating-publishing-and-retiring"></a>[Creating, publishing, and retiring](architecture/similar-artists.md#creating-publishing-and-retiring)
    - <a id="synthetic-postgresql-19-storage-measurement"></a>[Synthetic PostgreSQL 19 storage measurement](architecture/similar-artists.md#synthetic-postgresql-19-storage-measurement)
    - <a id="compatibility-and-rollback"></a>[Compatibility and rollback](architecture/similar-artists.md#compatibility-and-rollback)
- [Unread indexes retired](architecture/retired-indexes.md): the unread indexes retired on evidence.
  - <a id="unread-indexes-retired"></a>[Unread indexes retired](architecture/retired-indexes.md#unread-indexes-retired)
