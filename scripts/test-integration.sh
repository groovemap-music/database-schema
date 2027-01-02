#!/usr/bin/env bash
set -euo pipefail

suffix="$$"
postgres_container="${POSTGRES_INTEGRATION_CONTAINER:-groovemap-schema-postgres-${suffix}}"
neo4j_container="${NEO4J_INTEGRATION_CONTAINER:-groovemap-schema-neo4j-${suffix}}"
# PostgreSQL 19.0 with pgvector, built locally by `just test-integration` from the
# digest-pinned official image; see scripts/postgres-pgvector.Dockerfile.
postgres_image="${POSTGRES_INTEGRATION_IMAGE:-database-schema-postgres19-pgvector:local}"
neo4j_image="${NEO4J_INTEGRATION_IMAGE:-neo4j:2026-community@sha256:dbc377fb9cd8fe8dabc19d3041b197d5ca0ef8bae514cea175b8df265e5b7a76}"
password="${SCHEMA_INTEGRATION_PASSWORD:-integration-test-password}"
# The suite builds a small synthetic HNSW index (see docs/architecture/vectors.md, "Building the
# artist HNSW index"), and a parallel index build needs /dev/shm at least as large as
# maintenance_work_mem, so this raises Docker's 64 MB default: modestly, to fit the test's
# own maintenance_work_mem, not the ~2 GB ADR 0013 documents for production.
postgres_shm_size="${POSTGRES_INTEGRATION_SHM_SIZE:-256m}"
# Which engines to start. The default, `postgres neo4j`, is the merge gate. `neo4j` alone runs
# the Neo4j half (the tests marked `neo4j_only`) without PostgreSQL, so it needs neither the
# pgvector image nor the network its build reaches; `just test-integration-neo4j` runs it.
stores="${INTEGRATION_STORES:-postgres neo4j}"
# Docker's --pull policy for the engine images. `missing`, the default, downloads the pinned
# Neo4j image the first time; `never` uses only images already present and fails if one is absent.
pull_policy="${INTEGRATION_PULL:-missing}"

start_postgres=false
start_neo4j=false
for store in ${stores}; do
    case "${store}" in
        postgres) start_postgres=true ;;
        neo4j) start_neo4j=true ;;
        *)
            echo "INTEGRATION_STORES: unknown store '${store}'; expected 'postgres neo4j' or 'neo4j'" >&2
            exit 2
            ;;
    esac
done
if [[ "${start_neo4j}" != true ]]; then
    # Nearly every PostgreSQL scenario applies both initializers, so there is no PostgreSQL-only run.
    echo "INTEGRATION_STORES must include neo4j: 'postgres neo4j' (the gate) or 'neo4j'" >&2
    exit 2
fi
case "${pull_policy}" in
    missing | never | always) ;;
    *)
        echo "INTEGRATION_PULL: unknown policy '${pull_policy}'; expected missing, never or always" >&2
        exit 2
        ;;
esac

required_images=("${neo4j_image}")
if [[ "${start_postgres}" == true ]]; then
    required_images=("${postgres_image}" "${neo4j_image}")
fi
if [[ "${pull_policy}" == never ]]; then
    for image in "${required_images[@]}"; do
        if ! docker image inspect "${image}" >/dev/null 2>&1; then
            echo "${image} is not present locally and INTEGRATION_PULL=never forbids downloading it" >&2
            exit 1
        fi
    done
fi

cleanup() {
    docker rm --force --volumes "${postgres_container}" "${neo4j_container}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

if [[ "${start_postgres}" == true ]]; then
    docker run --detach --rm \
        --pull "${pull_policy}" \
        --name "${postgres_container}" \
        --publish 127.0.0.1::5432 \
        --shm-size "${postgres_shm_size}" \
        --env POSTGRES_USER=groovemap \
        --env "POSTGRES_PASSWORD=${password}" \
        --env POSTGRES_DB=postgres \
        "${postgres_image}" >/dev/null
fi

docker run --detach --rm \
    --pull "${pull_policy}" \
    --name "${neo4j_container}" \
    --publish 127.0.0.1::7687 \
    --env "NEO4J_AUTH=neo4j/${password}" \
    --env NEO4J_server_memory_heap_initial__size=256m \
    --env NEO4J_server_memory_heap_max__size=256m \
    "${neo4j_image}" >/dev/null

# A store that is not started counts as ready, so the loop waits only for the ones that are.
postgres_ready=true
if [[ "${start_postgres}" == true ]]; then
    postgres_ready=false
fi
neo4j_ready=false
for _attempt in $(seq 1 60); do
    if [[ "${postgres_ready}" != true ]] && docker exec "${postgres_container}" pg_isready --username groovemap --dbname postgres >/dev/null 2>&1; then
        postgres_ready=true
    fi
    if docker exec "${neo4j_container}" cypher-shell --username neo4j --password "${password}" "RETURN 1" >/dev/null 2>&1; then
        neo4j_ready=true
    fi
    if [[ "${postgres_ready}" == true && "${neo4j_ready}" == true ]]; then
        break
    fi
    sleep 2
done

if [[ "${postgres_ready}" != true ]]; then
    docker logs "${postgres_container}" >&2
    echo "PostgreSQL did not become ready within 120 seconds" >&2
    exit 1
fi
if [[ "${neo4j_ready}" != true ]]; then
    docker logs "${neo4j_container}" >&2
    echo "Neo4j did not become ready within 120 seconds" >&2
    exit 1
fi

neo4j_published="$(docker port "${neo4j_container}" 7687/tcp)"
neo4j_port="${neo4j_published##*:}"

if [[ "${start_postgres}" == true ]]; then
    postgres_published="$(docker port "${postgres_container}" 5432/tcp)"
    postgres_host="127.0.0.1:${postgres_published##*:}"
    markers="integration and not minimum_engine"
else
    # No PostgreSQL was started. Point the initializer at a name that never resolves (RFC 6761
    # .invalid), so a test that does need PostgreSQL fails instead of reaching a server that
    # happens to listen on this machine's default port, and select only the Neo4j-only tests.
    postgres_host="postgres-not-started.invalid:5432"
    markers="integration and neo4j_only"
fi

POSTGRES_HOST="${postgres_host}" \
POSTGRES_DATABASE=groovemap \
POSTGRES_USERNAME=groovemap \
POSTGRES_PASSWORD="${password}" \
NEO4J_HOST="bolt://127.0.0.1:${neo4j_port}" \
NEO4J_USERNAME=neo4j \
NEO4J_PASSWORD="${password}" \
    uv run pytest -m "${markers}" ${INTEGRATION_TESTS:-tests/integration} "$@"
