set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

setup:
    just hygiene --fetch
    uv sync --dev --frozen

check: format-check lint typecheck coverage contract-check repository-check sdist-check install-check license-check secret-scan bump-preview (hygiene "--base" "origin/main")

format:
    uv run ruff format .
    uv run ruff check --fix .

format-check:
    uv run ruff format --check .

lint:
    uv run ruff check .

typecheck:
    uv run mypy

test:
    uv run pytest -m "not integration" --cov=groovemap_schema --cov-report=term-missing --cov-report=xml

# The one integration tier, and the merge gate. Builds pgvector onto the digest-pinned
# official PostgreSQL 19 Alpine image, then starts and removes disposable Neo4j and
# PostgreSQL containers, the latter from that local, never-published image.
test-integration:
    docker build \
        --build-arg POSTGRES_BASE_IMAGE=postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f \
        --file scripts/postgres-pgvector.Dockerfile \
        --tag database-schema-postgres19-pgvector:local \
        .
    bash scripts/test-integration.sh

# The supported minimum: applies the schema twice to the digest-pinned official PostgreSQL 18 Alpine
# image (no pgvector, no Neo4j) and checks the result. A required CI job of its own, beside the
# PostgreSQL 19 tier above; it pulls the image the first time. scripts/test-minimum-postgres.sh
# documents the two variables that let it run on an image already on the machine.
test-integration-minimum:
    bash scripts/test-minimum-postgres.sh

# The Neo4j half of the tier on its own, for a machine without the pgvector image or the network
# its build needs. Runs the tests marked neo4j_only against the pinned Neo4j image, which must
# already be present: it starts no PostgreSQL, builds nothing and pulls nothing. Not the merge gate.
test-integration-neo4j *args:
    INTEGRATION_STORES=neo4j INTEGRATION_PULL=never bash scripts/test-integration.sh {{args}}

coverage: test

contract-check:
    uv run python scripts/check-contracts.py

repository-check:
    uv run python scripts/check-repository.py

# Build the sdist from the working tree and from a copy of the tracked files with decoy local state,
# in temporary directories, and fail if either ships a file outside pyproject.toml's include list.
sdist-check:
    uv run python scripts/check_sdist.py

build:
    uv build --out-dir dist --clear

prepare-runtime-wheel:
    bash scripts/prepare-runtime-wheel.sh

# Stage everything the Dockerfile copies from the build context. The multi-platform release builds
# each platform in a fresh checkout where only setup and this recipe have run.
prepare-image: build prepare-runtime-wheel

image: prepare-image
    bash scripts/build-image.sh

install-check: build prepare-runtime-wheel
    bash scripts/install-check.sh

license-check:
    uv run python scripts/check-licenses.py
    uv run pip-licenses --fail-on "GPL-2.0-only;GPL-3.0-only;AGPL-3.0-only"

secret-scan:
    gitleaks git --redact --no-banner
    gitleaks dir . --redact --no-banner

audit:
    uv run pip-audit

bump-preview:
    uv run python scripts/check_bump_preview.py

# Update local version metadata and changelog only; do not commit, tag, push, or publish.
# The wrapper keeps a hand-written `## Unreleased` section as `### Release notes` under the new heading.
bump:
    uv run python scripts/bump_keeping_release_notes.py
    uv lock

release-dry-run: check
    bash scripts/release-dry-run.sh

# CI's required publication-hygiene step, at the revision this repository pins reusable-ci.yml to.
hygiene *args:
    #!/usr/bin/env bash
    set -euo pipefail
    set -- {{args}}
    # The verifier parses the workflows fail-closed. On --fetch it also proves, against the automation
    # repository's own tag refs, that every pin is the commit its `# vX.Y.Z` comment names, before
    # anything is fetched. The SHA it prints is that verified pin; nothing else is ever fetched.
    verify=()
    if [[ "${1:-}" == --fetch ]]; then
      verify=(--verify)
    fi
    pin="$(python3 -I -B scripts/verify-automation-pin.py ${verify[@]+"${verify[@]}"} --print-sha reusable-ci.yml)"
    if [[ ! "$pin" =~ ^[0-9a-f]{40}$ ]]; then
      echo "ERROR .github/workflows/*.yml must pin reusable-ci.yml to exactly one full commit SHA" >&2
      exit 2
    fi
    cache="$(git rev-parse --git-common-dir)/publication-hygiene"
    script="$cache/$pin.py"
    if [[ "${1:-}" == --fetch ]]; then
      if [[ ! -s "$script" ]]; then
        mkdir -p "$cache"
        work="$(mktemp -d "$cache/fetch.XXXXXX")"
        trap 'rm -rf "$work"' EXIT
        git init --quiet --bare "$work/source"
        git --git-dir="$work/source" fetch --quiet --depth=1 --no-tags https://github.com/groovemap-music/automation.git "$pin"
        if [[ "$(git --git-dir="$work/source" rev-parse --verify FETCH_HEAD)" != "$pin" ]]; then
          echo "ERROR fetched commit is not the verified pin $pin" >&2
          exit 2
        fi
        git --git-dir="$work/source" show "$pin:scripts/publication-hygiene.py" > "$work/script.py"
        mv "$work/script.py" "$script"
      fi
      exit 0
    fi
    if [[ ! -s "$script" ]]; then
      echo "ERROR publication hygiene for $pin is not fetched; run: just hygiene --fetch" >&2
      exit 2
    fi
    exec python3 -I -B "$script" "$@"
