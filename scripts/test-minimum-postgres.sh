#!/usr/bin/env bash
# The supported minimum: apply the schema twice to the digest-pinned official PostgreSQL 18 Alpine
# image, which has no pgvector, and check the result. `just test-integration-minimum` is the only
# caller. It starts PostgreSQL only (no Neo4j, no pgvector build) and selects the one test file
# marked `minimum_engine`. It is a second required check beside the PostgreSQL 19 tier, not part of it.
#
# POSTGRES_MINIMUM_IMAGE and POSTGRES_MINIMUM_MAJOR change together. They exist so the script can be
# proved on an image already on the machine (`postgres:19-alpine` with major 19). The script reads
# the major version from the running server and fails if it differs from POSTGRES_MINIMUM_MAJOR, and
# the test asserts it again, so a run can never quietly test another version.
set -euo pipefail

suffix="$$"
container="${POSTGRES_MINIMUM_CONTAINER:-groovemap-schema-postgres-minimum-${suffix}}"
image="${POSTGRES_MINIMUM_IMAGE:-postgres:18-alpine@sha256:d3e1620b530c944afa6e887d22eb899824da68e19c52024bf98f5220c88a65b2}"
major="${POSTGRES_MINIMUM_MAJOR:-18}"
password="${SCHEMA_INTEGRATION_PASSWORD:-integration-test-password}"
# `missing` downloads the pinned image the first time (CI); `never` uses only an image already present.
pull_policy="${INTEGRATION_PULL:-missing}"

case "${pull_policy}" in
    missing | never | always) ;;
    *)
        echo "INTEGRATION_PULL: unknown policy '${pull_policy}'; expected missing, never or always" >&2
        exit 2
        ;;
esac
if [[ ! "${major}" =~ ^[0-9]+$ ]]; then
    echo "POSTGRES_MINIMUM_MAJOR must be a whole number, got '${major}'" >&2
    exit 2
fi
if [[ "${pull_policy}" == never ]] && ! docker image inspect "${image}" >/dev/null 2>&1; then
    echo "${image} is not present locally and INTEGRATION_PULL=never forbids downloading it" >&2
    exit 1
fi

cleanup() {
    docker rm --force --volumes "${container}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run --detach --rm \
    --pull "${pull_policy}" \
    --name "${container}" \
    --publish 127.0.0.1::5432 \
    --env POSTGRES_USER=groovemap \
    --env "POSTGRES_PASSWORD=${password}" \
    --env POSTGRES_DB=postgres \
    "${image}" >/dev/null

ready=false
for _attempt in $(seq 1 60); do
    if docker exec "${container}" pg_isready --username groovemap --dbname postgres >/dev/null 2>&1; then
        ready=true
        break
    fi
    sleep 2
done
if [[ "${ready}" != true ]]; then
    docker logs "${container}" >&2
    echo "PostgreSQL did not become ready within 120 seconds" >&2
    exit 1
fi

# pg_isready answers during the image's own start-up pass; wait for the real server's version.
version_num=""
for _attempt in $(seq 1 30); do
    version_num="$(docker exec "${container}" psql --username groovemap --dbname postgres --tuples-only --no-align --command 'SHOW server_version_num' 2>/dev/null || true)"
    if [[ "${version_num}" =~ ^[0-9]+$ ]]; then
        break
    fi
    sleep 1
done
if [[ ! "${version_num}" =~ ^[0-9]+$ ]]; then
    docker logs "${container}" >&2
    echo "could not read server_version_num from ${image}" >&2
    exit 1
fi
actual_major=$((version_num / 10000))
if [[ "${actual_major}" != "${major}" ]]; then
    echo "expected PostgreSQL ${major} but ${image} runs PostgreSQL ${actual_major} (server_version_num ${version_num})" >&2
    exit 1
fi
echo "PostgreSQL ${actual_major} (server_version_num ${version_num}) from ${image}"

published="$(docker port "${container}" 5432/tcp)"

POSTGRES_HOST="127.0.0.1:${published##*:}" \
POSTGRES_DATABASE=groovemap \
POSTGRES_USERNAME=groovemap \
POSTGRES_PASSWORD="${password}" \
POSTGRES_EXPECTED_MAJOR="${major}" \
    uv run pytest -m minimum_engine tests/integration/test_minimum_postgresql.py "$@"
