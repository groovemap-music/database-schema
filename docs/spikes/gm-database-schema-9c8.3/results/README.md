# Captured evidence

The measurements behind
[`../../gm-database-schema-9c8.3-variable-length-paths.md`](../../gm-database-schema-9c8.3-variable-length-paths.md),
kept rather than discarded, except the raw plan and profile captures listed under "Removed raw output".
Every figure the spike document draws from them is in the document.

| File | What it is |
| --- | --- |
| `environment.txt` | Host, Docker, PostgreSQL version, image digest and server settings, captured from the running container. |
| `timings-postgres.tsv` | Every **PostgreSQL** run: `variant`, `case`, `depth_cap`, `run`, `ms`. `variant` is `p1-naive-cte` through `p5-traverse`. A `-` in `run` with `over-temp-limit` in `ms` is p1 exceeding `temp_file_limit`, which is p1's result rather than a failure of the harness. Written by `run-postgres.sh`. |
| `timings-neo4j.tsv` | Every **Neo4j** run, same five columns, but `query` in place of `variant` and `shortest-path` / `explore-traversal` in place of the prototype names. Three timed runs per group; the `PROFILE` line and the warm-up are dropped. Written by `run-neo4j.sh`. |
| `answers.csv` | The distance, visited count and per-level frontier sizes each PostgreSQL search returned. This is the cross-check: all three searches agree on every case, and the file reproduced byte for byte across two independent runs. |
| `neo4j-stats-synthetic.txt` | Node and relationship counts by label and type, which is how the two engines' edge sets were checked against each other. |
| `neo4j-import-synthetic.txt`, `neo4j-generate-synthetic.txt` | Bulk import and generator output. |

## Removed raw output

Twenty raw captures (486,439 bytes) are not in the tree: `explain-p1.txt`, `explain-levels.txt`,
`neo4j-shortest-path-*.txt` (15) and `neo4j-explore-traversal-*.txt` (3). They were the
`EXPLAIN (ANALYZE, BUFFERS)` of the naive CTE (caps 3 and 4 end in the `temp_file_limit` error the document
states), the `auto_explain` capture of the per-level expansion, and the Cypher `PROFILE` of each Neo4j case.
The last commit that holds them is `cd6a9c2`; restore with
`git checkout cd6a9c2 -- docs/spikes/gm-database-schema-9c8.3/results`. Nothing in this directory's scripts reads them.
Every database-access total and every plan the document quotes is in the document.

The two timing files are named for their engine, and that is not cosmetic. Both
harnesses previously wrote `timings.tsv`; Neo4j ran second and silently
overwrote the PostgreSQL rows with rows carrying a different header and
different case names, so the retained capture did not hold what this file said
it held.

Timings are from one sitting on the machine `environment.txt` describes, with
each engine measured while the other was removed.
