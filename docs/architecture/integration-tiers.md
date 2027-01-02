# Integration tiers

The real-engine proof runs through one script, `scripts/test-integration.sh`. The script
takes its engine images from `POSTGRES_INTEGRATION_IMAGE` and `NEO4J_INTEGRATION_IMAGE`; the
PostgreSQL default is the local image the recipe builds, and the Neo4j default is a
digest-pinned reference. It applies the production initializers twice,
compares the PostgreSQL and Neo4j catalogs across the two passes, asserts that the native
identity tables carry an engine `uuidv7()` default, and proves sentinel rows survive the
second pass.

| Tier | Recipe | PostgreSQL engine | CI status |
| --- | --- | --- | --- |
| Required | `just test-integration` | `postgres:19-alpine` (PostgreSQL 19.0), digest-pinned, with pgvector 0.8.7 built on locally | Blocks merge |

There is one tier and it is the gate: the shared reusable workflow executes it as
`integration-command`. The recipe builds
[`scripts/postgres-pgvector.Dockerfile`](../../scripts/postgres-pgvector.Dockerfile) onto the
digest-pinned official image and runs the script against that local, never-published image.
Because the engine has pgvector, the
[ADR 0013](https://github.com/groovemap-music/design/blob/main/docs/adr/0013-pgvector-catalog-embeddings.md)
scenarios (the `artist_embeddings` table, its grants, and the HNSW builds) run on every change.
`test_the_integration_engine_is_postgresql_19_with_pgvector` fails the suite on an engine
without a released PostgreSQL 19 and pgvector, so those scenarios cannot skip unnoticed.

GrooveMap runs the
[`groovemap-music/postgres`](https://github.com/groovemap-music/postgres) v19.0.0 release,
which is this same base digest with pgvector built from the same tag and commit. The tier does
not pull it because that release is published for `linux/amd64` only. On an arm64 workstation
it runs under emulation, where the suite does not finish within its per-test timeout: the
identity ledger test that races refreshes against writers took 9.7 s on a native arm64
PostgreSQL 19.0 and exceeded the 60 s limit on the emulated release (measured 2026-11-30,
Colima without Rosetta). Building from the same sources runs natively on both architectures.
The cost is that the tier needs the Alpine package index and the pgvector repository to be
reachable, and that the binary it tests is built from production's sources without being
production's binary. CI is `linux/amd64` and could run the release natively, but it builds this
image too, so that CI and workstations test one engine: nothing in this repository runs the
released image.

The suite builds the artist embeddings HNSW index (`build_artist_embeddings_index` in
[`pg/embedding_indexes.py`](../../src/groovemap_schema/pg/embedding_indexes.py)) over a small synthetic fixture, and a
parallel HNSW build needs `/dev/shm` at least as large as the `maintenance_work_mem` it runs
with. The script therefore gives the PostgreSQL container 256 MB of shared memory
(`POSTGRES_INTEGRATION_SHM_SIZE`) instead of Docker's 64 MB default, which covers the modest,
test-only `maintenance_work_mem` that build passes (never the ~2 GB the "Building the artist
HNSW index" procedure below documents for production).

## The supported minimum: PostgreSQL 18 without pgvector

PostgreSQL 18 is the lowest version the schema supports (the built-in `uuidv7()` arrived in 18), and a
server without pgvector skips the vector table and its index. The tier above runs neither, so a separate
CI job, `PostgreSQL 18 minimum`, runs `just test-integration-minimum`. It is a caller-owned job beside the
required one, and it is not part of the PostgreSQL 19 tier: that tier deselects the `minimum_engine` test
file, so the two never run each other's tests.

The recipe runs [`scripts/test-minimum-postgres.sh`](../../scripts/test-minimum-postgres.sh). It starts
one container, the official `postgres:18-alpine` image pinned by digest (the pin `analytics-engine` uses),
with no pgvector and no Neo4j, and it pulls the image the first time. It then reads `server_version_num`
and stops if the major version is not the one it expects, and the test file asserts the same against
`POSTGRES_EXPECTED_MAJOR`, so a run that reaches another version fails and cannot pass as the minimum. The
tests (`tests/integration/test_minimum_postgresql.py`):

- check that the server offers no `vector` extension;
- apply the schema twice with `create_postgres_schema`, expect 0 failures each time, and compare a
  fingerprint of the catalog (relations, columns, index, key, trigger and view definitions, and the
  source of every function the schema owns) after the first and the second run: the second changes nothing;
- compare the tables, columns, keys and indexes the apply built with `declared_columns.json`, minus the
  tables that need pgvector, in the shape `key_shape` and `index_shape` reduce a definition to.

Nothing in the comparison is skipped. If PostgreSQL 18 prints a key or index definition differently from
19 (where the snapshot was made), the fix is to normalise that text in the comparison, never to skip a table.

The script runs on another image already on the machine with `POSTGRES_MINIMUM_IMAGE` and
`POSTGRES_MINIMUM_MAJOR` changed together and `INTEGRATION_PULL=never`, which is how it is proved on a
workstation that holds only `postgres:19-alpine`. **That proves the script and the tests, not PostgreSQL 18.**
The first run on PostgreSQL 18 is CI's. Make `PostgreSQL 18 minimum` a required status check in the
repository ruleset.

## Running the Neo4j half alone

`just test-integration` needs the network twice: `docker run` downloads the pinned Neo4j image
when it is absent, and the pgvector build reaches the Alpine package index (`apk add`) and GitHub
(`git clone`) unless Docker's build cache already holds that step. A machine that already holds
the pinned Neo4j image can still prove the Neo4j half with `just test-integration-neo4j`. The recipe runs the same script with
`INTEGRATION_STORES=neo4j` and `INTEGRATION_PULL=never`, so it:

- starts only the Neo4j container, from the digest-pinned image, and refuses to start if that
  image is absent instead of downloading it;
- builds nothing and starts no PostgreSQL. The PostgreSQL connection points at
  `postgres-not-started.invalid`, which never resolves, so a test that needs PostgreSQL fails
  instead of reaching a server that happens to listen on the machine;
- runs only the tests marked `neo4j_only`. They apply the Neo4j initializer twice and check that
  each declared constraint and index exists with its declared kind, label and property, comes
  online and survives the second pass unchanged. They also check that data written between the
  two passes survives, and that each uniqueness constraint refuses a duplicate.

The full tier runs the `neo4j_only` tests too. The recipe is not the merge gate: the PostgreSQL
and pgvector scenarios, including `artist_embeddings` and the HNSW builds, run only in
`just test-integration`, so a change still needs that tier to pass where the network is reachable.

## Recorded runs

"A rerun of the Neo4j and pgvector statements is safe" rests on two things a reader can open: the
statements themselves and a dated run of the tier that applies them twice. The statements are
additive only: 45 Neo4j statements, all `CREATE ... IF NOT EXISTS`, and the vector statements hold
no `DROP`, `DELETE` or `TRUNCATE`. The tier checks the second pass against the first.

| Date | Commit | Tier | Result | Where |
| --- | --- | --- | --- | --- |
| 2026-12-31 | `b81647d` plus the m7u9 change | the PostgreSQL-only files of `tests/integration` (rerun takes no lock, plan, trigger guard, declared columns, unread index drops) on `postgres:19-alpine`, no pgvector | 32 passed | a throwaway container, removed afterwards |
| 2026-12-31 | `b81647d` | `just test-integration`: PostgreSQL 19 with pgvector, and Neo4j (19:51 to 20:02 Pacific) | 288 passed in 602.57 s | [CI run 53084581068](https://github.com/groovemap-music/database-schema/actions/runs/53084581068) |

The last row is the proof for the Neo4j and pgvector reruns: the full tier, on a commit whose statements
are the ones this document describes, with nothing deselected. The first row was made on a machine that
held neither the pinned Neo4j image nor the pgvector build, so it covers only the PostgreSQL-only files.
A release adds its own row, copied from the CI run for the release commit.

## Upgrade note: the move to PostgreSQL 19 GA

PostgreSQL 19 reached general availability, which was the exit condition of the advisory beta
tier. The two earlier tiers, a required one on `postgres:18-alpine` and an advisory
`test-integration-pg19` one on `postgres:19beta3-alpine` with pgvector built locally, are now
the single required tier above. The `postgres-19-beta` CI job and the `test-integration-pg19`
recipe are gone, and the test-only pgvector Dockerfile moved from the beta base and pgvector
0.8.6 to the released base and pgvector 0.8.7.

This changes what the repository tests, not the schema: no database statement or persistence
contract changed. Which engine a server runs belongs to
[groovemap-music/deployment](https://github.com/groovemap-music/deployment). SQL/PGQ stays
removed (see [the removal note](../sql-pgq-removal.md)): nothing declares a property graph or
queries one on PostgreSQL 19.

To move the engine pin, change the base digest in the `Justfile` and the Dockerfile (and, for a
pgvector release, its tag and commit) together with the guards in
[`scripts/check-repository.py`](../../scripts/check-repository.py) and
`tests/test_container_contract.py`, and run the tier. A new PostgreSQL major or pgvector
version also changes the engine assertion in the integration suite. Keep the pins in step with
the `groovemap-music/postgres` release GrooveMap runs.
