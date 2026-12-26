# Precomputed similar-artist lists (ADR 0013, D serving mode)

**Maintainer decision, 2026-09-29 ("D"):** gm-analytics-engine-8ts measured serving similar
artists straight off the live HNSW index against the maintainer's three thresholds, and it failed
all three — ANN churn 0.7243 (needs ≥ 0.85), a 0.23 gap to exact churn (needs ≤ 0.05), and strict
recall@10 0.8335 at `ef_search = 1000`, pgvector's own maximum. Exact top-K lists, by contrast, are
stable month to month (0.9519). The maintainer's decision is therefore to serve precomputed
monthly exact top-K lists instead of live ANN search over `public.artist_embeddings`.
`public.artist_similar_artists` and `public.artist_embedding_releases` are that storage.

Both tables are declared unconditionally — `_ARTIST_SIMILARITY_STATEMENTS` in `pg/similarity.py` is
yielded from `_schema_statements()`, never gated behind the `vector` extension the way
`public.artist_embeddings` is. The monthly batch job that fills them runs exact nearest-neighbor
search over `artist_embeddings`, which does need pgvector, but neither table's own shape mentions
`vector`/`halfvec` at all: a server without pgvector still gets a fully working similar-artists
feature, it just never gets fresh rows without the extension the batch job itself needs.

## Compact per-artist lists (gm-database-schema-hqjp)

The unreleased gm-database-schema-2xe0 rank-row contract repeated a 148-character
`model_version` in both heap and primary key for every neighbour. Its measured 559 bytes
per neighbour implied approximately 262 GB per monthly release at K=50. The maintainer's
2026-09-29 decision replaces it with one row per artist and a generated release id.
No catalog data is migrated or included in this repository.

```sql
CREATE TABLE IF NOT EXISTS public.artist_embedding_releases (
    release_id       INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model_version    TEXT UNIQUE NOT NULL,
    source_dump_id   TEXT NOT NULL,
    source_dump_date DATE NOT NULL,
    k                SMALLINT NOT NULL CHECK (k >= 1),
    artists          BIGINT NOT NULL DEFAULT 0 CHECK (artists >= 0),
    published_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_current       BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS public.artist_similar_artists (
    release_id         INTEGER NOT NULL REFERENCES public.artist_embedding_releases(release_id) ON DELETE CASCADE,
    artist_id          TEXT NOT NULL,
    similar_artist_ids TEXT[] NOT NULL,
    scores             REAL[] NOT NULL,
    PRIMARY KEY (release_id, artist_id),
    CHECK (cardinality(similar_artist_ids) = cardinality(scores))
);
```

Array positions preserve rank order; aligned `scores` are the batch's real-valued neighbour
scores. The primary key serves both per-artist lookups within a release and whole-release
retirement. The old `(model_version, artist_id)` secondary index is unnecessary and removed
from the contract. Artist identifiers remain text without a foreign key to `graph.artist`,
which is a view. The release foreign key cascades deletes to its lists.

The `check_artist_similarity_k` triggers reject lists longer than their release's K and K
updates smaller than stored lists. The artist-write trigger reads the release `FOR SHARE`
to serialize against a concurrent K update. `idx_artist_embedding_releases_is_current`
remains a partial unique index on `is_current WHERE is_current`, enforcing at most one
current release regardless of the caller.

## Creating, publishing, and retiring

`create_artist_embedding_release(cursor, model_version, *, source_dump_id,
source_dump_date, k) -> int | None` creates a non-current release with `artists=0` before
its batch writes any lists, and returns its generated integer id. A retry with identical
lineage and K returns the same id; conflicting lineage or K fails rather than rewriting
a release. Failure logs the cause and returns `None` (creation returns an id rather than
a failure count). Integer ids permit more releases than a smallint while adding only two
bytes per artist row.

After all rows are written, call `publish_artist_embedding_release(cursor,
model_version_or_release_id, *, artists)`. It resolves the existing target, clears the old
current pointer, and publishes the new release in one transaction. A missing target or
failed update rolls back the whole change, preserving the previous current release.
Repeated publication preserves `published_at`. Publication and retirement take the same
`SHARE ROW EXCLUSIVE` table lock before reading/updating the target, serializing simultaneous
operators even when no release is current yet. Readers continue to see the previously
committed pointer until the transaction commits.

`retire_artist_similar_artists_version(cursor, model_version, *, delete_release=False)`
checks the current pointer and deletes within that same transaction and lock. It refuses
the current release. By default it removes lists and retains lineage; `delete_release=True`
deletes the release row and uses its foreign-key cascade to remove lists. Missing versions
are successful no-ops. Publish and retire return a failure count (`0` means success).
All three helpers retain the `_valid_model_version` guard for textual references.

`embedding_pipeline` retains CRUD on both tables and now has `USAGE` on the generated
`artist_embedding_releases_release_id_seq`. Grants require the role, independent of pgvector.
`catalog-api` reads as the table owner, like other public tables.

## Synthetic PostgreSQL 19 storage measurement

On 2026-10-02, `scripts/measure-artist-similarity-storage.py` loaded **1,000,000 synthetic
artists at K=50** into a fresh disposable PostgreSQL **19beta3**, aarch64 Alpine container
(the then-current beta tier's locally built image, with pgvector 0.8.6). Artist and neighbour ids
are seven-digit synthetic strings; scores are `real` arrays. The script vacuums/analyzes
before measuring. No Discogs or MusicBrainz data is read or exported.

| Measurement | Bytes | Bytes per artist |
| --- | ---: | ---: |
| Average `pg_column_size` | — | 884.00 |
| Table including auxiliary storage | 910,516,224 | 910.52 |
| Primary-key index | 31,563,776 | 31.56 |
| Total relation | **942,080,000** | **942.08** |

This is approximately **0.94 GB per million artists**, or approximately **8.8 GB for
9.3 million artists**, roughly 30 times smaller than the prior K=50 rank-row projection.
Sizes include the artist-list table and primary-key index; release metadata is one row per
release and negligible. The estimate does not include replicas, WAL, spare disk, embeddings,
or dead tuples. Actual identifiers and score values can change compression and size.

Reproduce only against a fresh disposable test database, with its DSN supplied through
`SIMILARITY_STORAGE_TEST_DSN` and `PYTHONPATH=src`, then run the script via `uv run python`.
The script refuses an existing similarity schema and prints only scalar measurements.
`just test-integration` exercises generated ids, cardinality/K checks, cascade
retirement, one-current enforcement, and failed-publication rollback. `just check` excludes
integration tests and never applies a schema to a live database.

## Compatibility and rollback

This intentionally breaks the unreleased rank-row contract. There is no production migration:
replace the old definitions and update batch/Catalog API consumers together. For a disposable
scratch database that already has the old tables, an operator may explicitly drop
`public.artist_similar_artists` first and `public.artist_embedding_releases` second, then rerun
the initializer and the synthetic batch. Dropping the old table also removes its old index.
The initializer does not drop existing data or silently reinterpret an old schema.

Rollback requires restoring the prior code and consumers, recreating the prior two table
contracts in a disposable database, and recomputing lists. Do not retain array rows for a
rank-row consumer or apply this reset to live catalog data. Schema application, release
publication, and pushing remain separate maintainer actions; package version stays 0.4.x.
