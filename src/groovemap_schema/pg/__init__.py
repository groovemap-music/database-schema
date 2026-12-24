"""The PostgreSQL schema, one module per area.

`groovemap_schema.postgres` is the entry point and the only import path other repositories use:
it re-exports every name defined here and applies the statements in the order its
`_schema_statements()` gives. A module here holds one area's definitions; to change a table,
index, view or function, edit the module for its area:

- `entities`: the four Discogs entity tables and their JSONB indexes.
- `users`: accounts, tokens, app config, collections and wantlists.
- `identity`: native identity (ADR 0009): catalog items, artifacts, owned copies, provider
  aliases, supersessions, moves and identity link events.
- `operations`: sync history, the admin audit log, the loader latches and refresh jobs.
- `users`, `identity` and `operations` together are `_USER_TABLES`, in that order.
- `insights`: the analytics-engine output tables.
- `activity`: the activity feed and its consent tables.
- `musicbrainz`: the `musicbrainz` schema's tables and indexes.
- `retired_indexes`: indexes a decision retired, and the guarded drops that remove them.
- `graph_views`, `graph_vocabulary`, `graph_tables`, `graph_keys`, `graph_degree`,
  `graph_bootstrap`, `graph_paths`: the `graph` schema, and `graph` for its ordered statement list.
- `ledger_events`, `ledger`: the precomputed Identity Ledger.
- `search`: the release and master title search side tables.
- `seen_lists`: the loaders' reload seen lists.
- `similarity`, `vector_schema`, `embedding_indexes`: precomputed similar artists, pgvector, the
  artist embeddings and their HNSW indexes, and the embedding pipeline role.
- `execute`: how a list of statements runs, and the tally of a schema run.
- `_sql`: SQL rendering helpers more than one area uses.
"""
