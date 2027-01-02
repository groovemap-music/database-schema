# GrooveMap database schema

Versioned Neo4j and PostgreSQL schema initialization for GrooveMap. This repository owns
the schema definitions, runnable initializer, compatibility contracts, and
`ghcr.io/groovemap-music/database-schema` image. Deployment owns credentials and service
orchestration.

## Who this is for

- **Schema contributors** change the Neo4j or PostgreSQL definitions here.
- **Service developers** (`catalog-api`, the loaders, `analytics-engine`) read the
  [compatibility contract](contracts/persistence/v1/compatibility.json) to see what they may rely on.
- **Operators** run the image once per deployment. See the
  [runtime configuration](docs/runtime-configuration.md).

## Where the PostgreSQL schema lives

Each area of the PostgreSQL schema has its own module under
[`src/groovemap_schema/pg/`](src/groovemap_schema/pg/__init__.py): `entities`, `users`, `identity`,
`operations`, `insights`, `activity`, `musicbrainz`, the `graph_*` modules, `ledger`, `search`,
`seen_lists`, and the vector modules. The package docstring says what each one holds. To add a
column or an index, edit the module for its table's area. Other repositories import from
[`groovemap_schema.postgres`](src/groovemap_schema/postgres.py), which re-exports every definition
and applies them in the order its `_schema_statements()` gives. A new statement list joins that
order there. `tests/test_postgres_statement_identity.py` pins the bytes and order of every
statement the initializer sends, so a change that moves a digest is a schema change and has to
say so.

## Quick start

```bash
mise install          # pins python, uv, just, and gitleaks
just setup            # installs dependencies from the lockfile
just check            # the full gate; never touches a live database
just test-integration # needs Docker and the network; real PostgreSQL 19 and Neo4j
```

`just test-integration` needs the network. It downloads the pinned Neo4j image the first time,
and it builds pgvector from source: the build's `apk add` reaches the Alpine package index and its
`git clone` fetches pgvector from GitHub, unless Docker's build cache already holds that step. On
a machine without that access but with the pinned Neo4j image already present,
`just test-integration-neo4j` runs the Neo4j half on its own. It pulls and builds nothing, and
starts no PostgreSQL. The PostgreSQL and pgvector half runs only in `just test-integration`.

The installed command has a local-only help and version surface that does not contact a
database:

```bash
database-schema --help
database-schema --version
```

Running `database-schema` without an informational option applies the schemas. It acts only on
a target you name: it refuses to start unless `POSTGRES_HOST` and `NEO4J_HOST` are set, and it
refuses the built-in `groovemap` passwords unless you set `POSTGRES_PASSWORD` and `NEO4J_PASSWORD`
(or `GROOVEMAP_ALLOW_DEFAULT_PASSWORDS=1`, for a throwaway local development database only):

```bash
POSTGRES_HOST=localhost NEO4J_HOST=localhost GROOVEMAP_ALLOW_DEFAULT_PASSWORDS=1 database-schema
```

 It returns zero
only after PostgreSQL and Neo4j both succeed; deployment uses that exit status as its readiness
dependency. On PostgreSQL, success also means every declared table column has its declared type,
nullability and default, and every declared key and index is present, once the statements have run
([what exit 0 does not cover](docs/runtime-configuration.md)), and the package version is then recorded in
`public.database_schema_version`. See [declared columns](docs/architecture/initializer.md#declared-columns-and-the-applied-version).

## Upgrading with `--plan`

Before running a new version against a database that holds data, ask what it would do:

```bash
database-schema --plan
```

`--plan` needs `POSTGRES_HOST` (and no password override, since it only reads). It connects to PostgreSQL with the same `POSTGRES_*` settings as a run, but inside a
read-only transaction: the server itself refuses any write, so nothing can change even by mistake.
It creates no database, role or extension, and starts no Neo4j connection or telemetry. It asks the
catalog the same "already present" questions a run asks, then prints, in order, every statement the
run would send, and a summary:

```text
   1. [!! DROP] idx_artists_hash
        DROP INDEX IF EXISTS public.idx_artists_hash
        (present, would be dropped)
   2. [   add] graph.new_table table
        CREATE TABLE IF NOT EXISTS graph.new_table (...)
        (missing, would be created)
summary: 2 statement(s) would be sent: 1 drop(s), 0 blocked, 1 other; 372 already present; ...
exit status 3: the plan drops 1 object(s)
```

| Exit status | Meaning |
| --- | --- |
| `0` | The plan drops nothing. Either nothing would be sent (the database is up to date) or it only adds |
| `3` | The plan drops something: a `DROP`, or a migration block that contains one and whose guard finds work to do. Read the `!! DROP` lines before you run the upgrade. A trigger the plan only drops to create again is shown as `replace` and is not counted |
| `1` | The plan could not be made (the database is unreachable, or does not exist yet: the first real run creates it), or the run would fail on column drift: a column whose type, nullability or default differs from the declaration. The plan lists each one |

A script can gate on it: `database-schema --plan; [ $? -ne 3 ] || exit 1`. A retired table that still
holds rows is shown as `BLOCKED`: a run refuses to drop it unless `POSTGRES_ALLOW_RETIRED_DROP=true`,
and the plan does not count it as a drop. `POSTGRES_PREPROVISIONED` is honoured, so the plan leaves out
the extension statements a run would leave out too.

What the plan does not tell you:

- `CREATE OR REPLACE` functions and triggers, grants and similar re-declarations have no probe and are
  re-sent on every run whether or not they changed anything. The summary counts them and does not list them.
- Every probe reads the catalog as it is now, so a statement is judged as if the earlier ones had not
  run. That is exact for a database that is up to date or one release behind, and a lower bound for a
  database several releases behind. A migration block that fails because it reads a table an earlier
  statement would create is listed as depending on it, and never counted as a drop.
- A migration block that contains a `DROP` is counted as dropping whenever its guard would run it, even if
  it would only drop on one branch. The plan errs toward exit status `3`.
- It covers PostgreSQL only. The Neo4j schema is additive. The pgvector and `pg_stat_statements` steps that run after the schema statements are not part of the plan.

## Checks and tests

| Command | What it does |
| --- | --- |
| `just check` | Formatting, lint, type checking, coverage, compatibility and repository checks, package/install verification, license checks, secret scanning, and a non-mutating version-bump preview |
| `just test`, `just build`, `just install-check` | Individual pieces of `just check` |
| `just test-integration` | Required tier. Starts disposable, loopback-only PostgreSQL 19 (with pgvector) and Neo4j containers. Needs the network: pulls the pinned Neo4j image if absent and builds pgvector from source |
| `just test-integration-neo4j` | The Neo4j half alone, offline: the `neo4j_only` tests against the pinned Neo4j image already present. Not the merge gate |
| `just image` | Builds and verifies the local one-shot image |
| `just release-dry-run` | `just check` plus release-artifact validation |
| `just audit` | Network vulnerability audit; outside the fast gate on purpose |

`just check` validates both schema families with in-memory fakes and static compatibility
rules. It never connects to or mutates a live database. Schema application, version changes
(`just bump`), tagging, and publishing are separate operations.

The integration tier applies both production schema initializers twice, compares the schema
catalogs after each pass, and proves sentinel data survives. The containers and their volumes
are removed on exit. It must pass for a change to merge, and CI runs it through the shared
reusable workflow. See the [integration tiers](docs/architecture/integration-tiers.md#integration-tiers) for the
engine it pins and what it proves.

## What the initializer builds

The built `groovemap-database-schema` wheel contains the initializer, Python definitions, and
the versioned JSON compatibility contract. The container creates the configured PostgreSQL
database when needed and applies both schema families. See the
[runtime configuration](docs/runtime-configuration.md) for its environment and secret-file
interface, and its [telemetry section](docs/runtime-configuration.md#telemetry) for the
metrics and spans it emits: a `groovemap.schema_init.duration` measurement and a root
`schema_init {store}` span per store, the database spans and process metrics the shared runtime
contributes, and the event-loop lag histogram. Both signals export over OTLP/HTTP and are
flushed before the one-shot process exits.

### The `graph` schema

The PostgreSQL schema includes a `graph` schema: sixty-eight relations re-presenting the
catalog as the vertex and edge relations the Neo4j enrichers build. Thirty-one are tables the
ingestion loaders write and thirty-seven are read-only views. This repository declares all of
them and writes rows into none. Every relation is applied on every supported PostgreSQL engine.

| Owner | Relations |
| --- | --- |
| `discogs-sql-loader` | 38 |
| `musicbrainz-sql-loader` | 20 (the MusicBrainz half) |
| `discogs-sql-loader` and `musicbrainz-sql-loader` | 4, co-owned (the shared medium vocabulary) |
| `catalog-api` | 5 (the personal-collection views) |
| `discogs-sql-loader` and `catalog-api` | 1: `graph.release_degree`, split |

The contract names the owner of each relation individually. See the
[graph schema](docs/architecture/graph.md#graph-schema) and the
[SQL/PGQ removal notes](docs/sql-pgq-removal.md).

## Compatibility and runtime boundary

**Stability.** Contract v1 is stable, and it is the compatibility promise this package makes:
other services may rely on it. It covers the schemas and relations recorded in
[`compatibility.json`](contracts/persistence/v1/compatibility.json). The rules below say what may
change within it. The `0.x` package version is a release-numbering choice and does not limit the
contract.

Additive changes may remain within a contract version. Renames, removals, type changes,
constraint changes, or changed relationship semantics require a new major contract and an
explicit migration. Rollouts follow expand, migrate consumers, then contract.

One exception: a *retirement* may land within a major contract once every consumer has stopped
using the relation (the `retired_relations` entry records who and when). Even then the initializer
never silently deletes data: it refuses to drop a retired table that still holds rows, exits
nonzero, and logs the row count. Back the table up, then set `POSTGRES_ALLOW_RETIRED_DROP=true`
to let the drop run.

[`contracts/persistence/v1/compatibility.json`](contracts/persistence/v1/compatibility.json)
records the tested `groovemap-runtime` version and source revision, and records the `graph`
schema and its relations as additive objects of contract version 1. The lockfile is the
machine-readable dependency authority. A deployment repository owns rollout and rollback.

## Versioning and release safety

PEP 621 metadata is the version authority. Commitizen uses annotated `v$version` tags.
`just bump-preview` is non-mutating, while `just bump` changes local version/changelog files
only. The version and changelog come from commit subjects alone (the `cz_subject_conventional_commits`
rule in `tools/commitizen-rule`), so text quoted in a commit body, such as the upstream release
notes in a Dependabot squash merge, cannot bump the version. Mark a breaking change with `!` in
the subject; a `BREAKING CHANGE:` footer alone does not change the version. `just bump-preview`
fails if the release it would cut has an empty changelog section. An approved `v*` tag publishes a provenance-attested, SBOM-enabled image to
`ghcr.io/groovemap-music/database-schema`; branch and scheduled runs never publish.

## License and history

The current tree is licensed under the [MIT License](LICENSE). The accompanying
[NOTICE](NOTICE) records the prior-license boundary. See the
[documentation index](docs/README.md) for architecture, runtime ownership, and configuration.
