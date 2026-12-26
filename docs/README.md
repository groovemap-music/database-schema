# Database schema documentation

- [Initializer architecture](architecture.md) — the index of one page per area: repository and
  deployment ownership, source-specific producer boundaries, the
  [executable schema inventory](architecture/inventory.md) (which module declares each table),
  migrations, execution order, failure behavior, the two real-engine
  [integration tiers](architecture/integration-tiers.md#integration-tiers), and the
  [graph schema](architecture/graph.md#graph-schema) with its non-authoritative
  [bootstrap fill](architecture/graph-bootstrap.md#the-bootstrap-fill) and its conditional
  [SQL/PGQ removal and recovery](sql-pgq-removal.md), and the
  [reload seen lists](architecture/reload-seen-lists.md#reload-seen-lists) both SQL loaders share for stale-row purges.
- [Runtime configuration](runtime-configuration.md) — database endpoints, credentials,
  secret files, TLS, logging, image behavior, and the metrics and spans the initializer emits.
- [Automation pin verification](automation-pin.md) — how the `groovemap-music/automation` pin is
  bound to its release tag, the caller-owned `Automation pin` CI job, and the required-check
  setting the operator makes in the repository ruleset.
- [Persistence compatibility contract](../contracts/persistence/) — schema evolution policy
  and the tested runtime-library boundary.
- [Spikes](spikes/) — time-boxed investigations and their verdicts. Each is a record of what
  was measured and decided, not a specification; the schema itself is documented above.
  - [GRAPH_TABLE read performance](spikes/gm-database-schema-9c8.1-graph-table-performance.md)
    — whether the graph views over JSONB can serve the hot read families, measured against
    materialized edge relations and against Neo4j. Superseded by the SQL/PGQ removal.
  - [Cypher coverage and the target relational edge model](spikes/gm-database-schema-9c8.2-cypher-coverage.md)
    — whether every `catalog-api` query has a PostgreSQL spelling, and which loader writes each
    relation.
  - [Variable-length paths](spikes/gm-database-schema-9c8.3-variable-length-paths.md) — recursive
    CTE shortest path and bounded traversal. Superseded by the procedural pathfinder spike.
  - [Procedural pathfinder](spikes/gm-database-schema-gkt.1-procedural-pathfinder.md) — a
    vertex-at-a-time bidirectional shortest path and the bounded Explore traversal.
  - [Full-schema maintenance controls](spikes/gm-database-schema-73xv-schema-maintenance.md) —
    whether the full initializer can be admitted for the MusicBrainz production prerequisite.
  - [Schema successor source and live compatibility](spikes/gm-database-schema-bvhb-schema-successor.md)
    — which source can produce a supported successor release, and whether it is compatible with
    the live stores.
- [Audits](audits/) — dated measurements of the shipped schema.
  - [Index, view and function audit, 2026-11-04](audits/2026-11-04-index-view-function-audit.md)
    — every index with size, scans and verdict, the load-time savings, and the follow-up beads.
  - [Release title search vector, 2026-11-07](audits/2026-11-07-release-title-search-vector/README.md)
    — the scripts behind the side table's buffers-per-match, lock and backfill measurements
    (results in [architecture](architecture/search.md#release-title-search-vector)).
  - [Master title search vector, 2026-11-08](audits/2026-11-08-master-title-search-vector/README.md)
    — the scripts behind the masters side table's buffers-per-match, lock and backfill measurements
    (results in [architecture](architecture/search.md#master-title-search-vector)).
  - [Release search facet and filter attributes, 2026-11-08](audits/2026-11-08-release-search-facets/README.md)
    — the scripts behind the facet and filtered-branch buffers, the upgrade's locks and its backfill
    (results in [architecture](architecture/search.md#release-search-facet-and-filter-attributes)).
  - [Reload seen lists, 2026-11-08](audits/2026-11-08-reload-seen-list/README.md) — the scripts
    behind the touch-against-append WAL and time, the MusicBrainz no-op upserts, and the purge's
    anti-join at scale (the shared design is in [architecture](architecture/reload-seen-lists.md#reload-seen-lists)).
- [Design decisions](design/) — dated decision records.
  - [MusicBrainz relational migration decision](design/gm-database-schema-dgmd-musicbrainz-relational-migration.md)
    and its [research receipt index](design/evidence/gm-database-schema-a704-schema-research-receipts.md).
