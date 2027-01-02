#!/usr/bin/env python3
"""Credential-free checks for the runnable repository distribution contract."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import tomllib
import unicodedata
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/groovemap-music/database-schema"
PYTHON_LIBRARIES_REVISION = "a81314453ac6d72870d415567d0fac330e5a9278"
# Automation pins are `@<40-lowercase-hex commit> # v<semver>`, so Dependabot can move the SHA
# release by release. The checker validates that shape, not one fixed revision.
AUTOMATION_PIN = re.compile(r"[0-9a-f]{40} # v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def heading_slug(heading: str) -> str:
    """GitHub's anchor for a Markdown heading: lowercase, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^]]*)\]\([^)]*\)", r"\1", text).replace("*", "")
    return "".join("-" if char == " " else char for char in text.lower() if char in " -_" or unicodedata.category(char)[0] in "LMN")


def markdown_anchors(text: str) -> set[str]:
    """Every fragment a link may name in a Markdown file: its headings (a repeat gets -1, -2, ...) and explicit ids."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    fence: str | None = None
    for line in text.splitlines():
        opening = re.match(r"^\s*(```+|~~~+)", line)
        if opening:
            marker = opening.group(1)[0] * 3
            fence = marker if fence is None else (None if line.strip().startswith(fence) else fence)
            continue
        heading = re.match(r"^(#{1,6}) (.+?)\s*#*\s*$", line) if fence is None else None
        if heading:
            slug = heading_slug(heading.group(2))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors | set(re.findall(r'<a (?:id|name)="([^"]+)"', text))


project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
require(project["name"] == "groovemap-database-schema", "package name must match the repository")
require(project["license"] == "MIT", "package license must be MIT")
require(project["license-files"] == ["LICENSE", "NOTICE"], "wheel and sdist must carry LICENSE and NOTICE")
require(project["scripts"] == {"database-schema": "groovemap_schema.initializer:cli"}, "console entry point is incorrect")
require(project["urls"]["Repository"] == REPOSITORY, "package repository URL is incorrect")

for required in (
    "LICENSE",
    "NOTICE",
    "README.md",
    "Dockerfile",
    "src/groovemap_schema/initializer.py",
    "src/groovemap_schema/neo4j.py",
    "src/groovemap_schema/postgres.py",
    "docs/README.md",
    "docs/architecture.md",
    "docs/architecture/inventory.md",
    "docs/runtime-configuration.md",
):
    require((ROOT / required).is_file(), f"required distribution file is missing: {required}")

dockerfile = (ROOT / "Dockerfile").read_text()
for fragment in (
    'org.opencontainers.image.title="database-schema"',
    f'org.opencontainers.image.source="{REPOSITORY}"',
    'org.opencontainers.image.revision="${VCS_REF}"',
    'org.opencontainers.image.licenses="MIT"',
    'RUN python /tmp/validate_vcs_ref.py "${VCS_REF}"',
    'ENTRYPOINT ["/app/.venv/bin/database-schema"]',
    "USER 1000:1000",
):
    require(fragment in dockerfile, f"Dockerfile distribution contract is missing {fragment}")
require("HEALTHCHECK" not in dockerfile and "EXPOSE" not in dockerfile, "one-shot image must use its exit status, not a health endpoint")

revision_validator = ROOT / "scripts/validate_vcs_ref.py"
valid_revision = "0123456789abcdef0123456789abcdef01234567"
require(
    subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned script
        [sys.executable, revision_validator, valid_revision], check=False
    ).returncode
    == 0,
    "VCS_REF validator rejected an exact lowercase 40-hex revision",
)
for invalid_revision in ("", "abc123", "A" * 40, "g" * 40, valid_revision + "0"):
    require(
        subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned script
            [sys.executable, revision_validator, invalid_revision],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        != 0,
        f"VCS_REF validator accepted malformed revision: {invalid_revision!r}",
    )

dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
require("dist" not in dockerignore and ".build" not in dockerignore, "Docker context must include built application and runtime wheels")

build_image = (ROOT / "scripts/build-image.sh").read_text()
for fragment in (
    "bash scripts/check-image-source.sh",
    "BUILD_DATE=${build_date}",
    "BUILD_VERSION=${version}",
    "VCS_REF=${revision}",
    'expect_invalid_revision_rejected ""',
    'expect_invalid_revision_rejected "not-a-commit"',
    "--tag database-schema:local",
    "check-image-metadata.py",
    '"cliPluginsExtraDirs": [sys.argv[2]]',
    "buildx build --load",
):
    require(fragment in build_image, f"local image build does not verify {fragment}")

ci = (ROOT / ".github/workflows/ci.yml").read_text()
release = (ROOT / ".github/workflows/release.yml").read_text()
require("attestations: write" in release, "release.yml must grant the reusable release attestation permission")
for workflow_name, workflow, reusable_name in (
    ("ci.yml", ci, "reusable-ci.yml"),
    ("release.yml", release, "reusable-release.yml"),
):
    callers = re.findall(rf"uses:\s+groovemap-music/automation/\.github/workflows/{reusable_name}@([^\n]*)", workflow)
    require(
        len(callers) == 1 and AUTOMATION_PIN.fullmatch(callers[0].rstrip()) is not None,
        f"{workflow_name} must pin {reusable_name} to a full lowercase commit SHA followed by a '# vX.Y.Z' comment",
    )
    require("groovemap-music/.github/" not in workflow, f"{workflow_name} retains the superseded shared-workflow repository")
    require("secrets: inherit" not in workflow, f"{workflow_name} must pass only the secrets required by its reusable workflow")

for fragment in (
    "pull_request:",
    "schedule:",
    "workflow_dispatch:",
    "language: python",
    "setup-command: just setup",
    "check-command: just check",
    "coverage-command: just coverage",
    "audit-command: just audit",
    "license-command: just license-check",
    "secret-scan-command: just secret-scan",
    "package-command: just build",
    "install-command: just install-check",
    "image-command: just image",
    "coverage-files: coverage.xml",
    "upload-codecov: true",
    "CODECOV_TOKEN: ${{ secrets.CODECOV_TOKEN }}",
):
    require(fragment in ci, f"CI does not execute the full shared validation contract: {fragment}")
for forbidden in ("fallback-command", "github.actor", "dependabot", "if:"):
    require(forbidden not in ci.lower(), f"CI must not reduce or skip checks based on pull-request author: {forbidden}")
for forbidden in (
    "requires-private-library",
    "private-library-client-id",
    "private-library-revision",
    "private_library_private_key",
    "groovemap_ci_app_client_id",
    "groovemap_ci_app_private_key",
):
    require(forbidden not in ci.lower(), f"CI retains obsolete private-library credential configuration: {forbidden}")
ci_jobs = ci.split("jobs:\n", 1)[1]
require(
    re.findall(r"^  ([a-zA-Z0-9_-]+):\s*$", ci_jobs, re.MULTILINE) == ["required", "automation-pin", "postgres-minimum"],
    "CI must expose exactly the required caller job and the caller-owned automation-pin job and the postgres-minimum job: the PostgreSQL 19 tier is the only gate inside the required job and it blocks",
)
require(
    "integration-command: just test-integration\n" in ci_jobs,
    "the required caller job must run the integration tier as its integration gate",
)
# The caller-owned pin check: a plain runs-on job beside the reusable one, never inside it and never
# routed through check-command or setup-command, because the pinned reusable workflow decides
# whether those run. Its code is this repository's own, so a pull request cannot swap it by changing the pin.
pin_job = ci_jobs.split("\n  automation-pin:\n", 1)[1].split("\n  postgres-minimum:\n", 1)[0]
for fragment in (
    "    name: Automation pin\n",
    "    runs-on: ubuntu-24.04\n",
    "    permissions:\n      contents: read\n",
    "          persist-credentials: false\n",
    "        run: python3 -I -B scripts/verify-automation-pin.py --verify\n",
):
    require(fragment in pin_job, f"the automation-pin job is missing {fragment.strip()!r}")
pin_uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S+)", pin_job, re.MULTILINE)
require(
    len(pin_uses) == 1 and re.fullmatch(r"actions/checkout@[0-9a-f]{40}", pin_uses[0]) is not None,
    "the automation-pin job's only action must be actions/checkout pinned to a full commit SHA",
)
for forbidden in ("secrets", "setup-", "check-command", "needs:", "env:", "token:"):
    require(forbidden not in pin_job, f"the automation-pin job must not use {forbidden}")
require("uses: groovemap-music/automation" not in pin_job, "the automation-pin job must be a plain runs-on job, not a reusable workflow call")
require("verify-automation-pin" not in ci_jobs.split("\n  automation-pin:\n", 1)[0], "the pin check must not run inside the reusable job")
require(
    "verify-automation-pin" not in (ROOT / "Justfile").read_text().split("hygiene *args:", 1)[0],
    "the pin check must not be reachable from check-command or setup-command recipes other than hygiene",
)

codeowners = ROOT / ".github/CODEOWNERS"
if codeowners.is_file():
    owned = [line.split()[0] for line in codeowners.read_text().splitlines() if line.strip() and not line.startswith("#")]
    for covered in ("/.github/workflows/", "/scripts/verify-automation-pin.py"):
        require(covered in owned, f"CODEOWNERS must name {covered}, so changing the pin check needs the owners' review")

# Every automation reference, parsed fail-closed and offline. The tag binding is `--verify`, which
# needs the network and runs in `just hygiene --fetch` and the Automation pin CI job.
_verifier_spec = importlib.util.spec_from_file_location("verify_automation_pin", ROOT / "scripts/verify-automation-pin.py")
assert _verifier_spec is not None and _verifier_spec.loader is not None
_verifier = importlib.util.module_from_spec(_verifier_spec)
sys.modules[_verifier_spec.name] = _verifier
_verifier_spec.loader.exec_module(_verifier)
try:
    _verifier.collect_pins(ROOT / ".github/workflows")
except _verifier.PinError as error:
    raise SystemExit(f"automation pin check: {error}") from error
require("continue-on-error" not in ci, "the integration gate must fail the workflow")

justfile = (ROOT / "Justfile").read_text()
integration_script = (ROOT / "scripts/test-integration.sh").read_text()
POSTGRES_BASE_IMAGE = "postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f"
POSTGRES_LOCAL_IMAGE = "database-schema-postgres19-pgvector:local"
require(
    f'postgres_image="${{POSTGRES_INTEGRATION_IMAGE:-{POSTGRES_LOCAL_IMAGE}}}"' in integration_script,
    "the integration tier must default to the locally built pgvector image, never a registry reference",
)
for fragment in (
    'postgres_shm_size="${POSTGRES_INTEGRATION_SHM_SIZE:-256m}"',
    '--shm-size "${postgres_shm_size}"',
):
    require(fragment in integration_script, f"the integration script is missing {fragment}")
test_integration_recipe = (
    "\ntest-integration:\n"
    "    docker build \\\n"
    f"        --build-arg POSTGRES_BASE_IMAGE={POSTGRES_BASE_IMAGE} \\\n"
    "        --file scripts/postgres-pgvector.Dockerfile \\\n"
    f"        --tag {POSTGRES_LOCAL_IMAGE} \\\n"
    "        .\n"
    "    bash scripts/test-integration.sh\n\n"
)
require(
    "\ntest-integration-neo4j *args:\n    INTEGRATION_STORES=neo4j INTEGRATION_PULL=never bash scripts/test-integration.sh {{args}}\n\n" in justfile,
    "just test-integration-neo4j must run the shared script for Neo4j alone, building and pulling nothing",
)
require(
    test_integration_recipe in justfile,
    "just test-integration must build pgvector onto the digest-pinned PostgreSQL 19 image, then run the shared script",
)
pgvector_dockerfile = (ROOT / "scripts/postgres-pgvector.Dockerfile").read_text()
for fragment in (
    f"ARG POSTGRES_BASE_IMAGE={POSTGRES_BASE_IMAGE}",
    "FROM ${POSTGRES_BASE_IMAGE}",
    "ARG PGVECTOR_VERSION=v0.8.7",
    "ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876",
    '--branch "${PGVECTOR_VERSION}"',
    'test "$(git -C /tmp/pgvector rev-parse HEAD)" = "${PGVECTOR_COMMIT}"',
    "https://github.com/pgvector/pgvector.git",
    "apk del .build-deps",
):
    require(fragment in pgvector_dockerfile, f"pgvector test image is missing {fragment}")
for name, text in (("Justfile", justfile), ("ci.yml", ci)):
    require("_INTEGRATION_IMAGE" not in text, f"{name} must not override the integration tier's pinned engine images")
for name, text in (("Justfile", justfile), ("ci.yml", ci), ("test-integration.sh", integration_script)):
    for retired in ("19beta", "test-integration-pg19", "postgres:18"):
        require(retired not in text, f"{name} retains the retired integration tiers: {retired}")
# The one PostgreSQL 18 run is the supported-minimum job, and it uses only this digest-pinned image.
minimum_script = (ROOT / "scripts/test-minimum-postgres.sh").read_text()
require(
    "postgres:18-alpine@sha256:d3e1620b530c944afa6e887d22eb899824da68e19c52024bf98f5220c88a65b2" in minimum_script,
    "the supported-minimum script must run the digest-pinned postgres:18-alpine image",
)
require("test-integration-minimum" in justfile and "just test-integration-minimum" in ci, "CI must run the supported-minimum job")
require(
    "async def test_the_integration_engine_is_postgresql_19_with_pgvector()"
    in (ROOT / "tests/integration/test_real_schema_idempotence.py").read_text(),
    "the integration suite must fail, not skip, on an engine without PostgreSQL 19 and pgvector",
)

require(re.search(r'on:\s*\n  push:\s*\n    tags: \["v\*"\]', release) is not None, "release must be restricted to pushed version tags")
for fragment in (
    "repository-name: database-schema",
    "setup-command: just setup",
    "check-command: just check",
    "release-command: just release-dry-run",
    "dist/*.whl",
    "dist/*.tar.gz",
    "publish-image: true",
    "platforms: linux/amd64,linux/arm64\n",
    "build-context: .",
    "dockerfile: Dockerfile",
    "prepare-image-command: just prepare-image\n",
):
    require(fragment in release, f"release does not execute the full shared release contract: {fragment}")
for forbidden in ("workflow_dispatch:", "schedule:", "branches:", "latest", "secrets: inherit"):
    require(forbidden not in release.lower(), f"release caller contains a forbidden mutable or non-tag path: {forbidden}")
for forbidden in (
    "requires-private-library",
    "private-library-client-id",
    "private-library-revision",
    "private_library_private_key",
    "groovemap_ci_app_client_id",
    "groovemap_ci_app_private_key",
):
    require(forbidden not in release.lower(), f"release retains obsolete private-library credential configuration: {forbidden}")

require(
    "\nprepare-image: build prepare-runtime-wheel\n" in justfile,
    "just prepare-image must stage both the application wheel and the runtime inputs the Dockerfile copies",
)

pyproject_text = (ROOT / "pyproject.toml").read_text()
require("https://github.com/groovemap-music/python-libraries.git" in pyproject_text, "public python-libraries source is missing")
require(PYTHON_LIBRARIES_REVISION in pyproject_text, "python-libraries source is not pinned to the approved revision")

for forbidden_path in (
    ROOT / "renovate.json",
    ROOT / "renovate.json5",
    ROOT / ".github/renovate.json",
    ROOT / ".github/renovate.json5",
):
    require(not forbidden_path.exists(), f"Renovate configuration must not coexist with Dependabot: {forbidden_path.relative_to(ROOT)}")
require(not list((ROOT / ".github/workflows").glob("*claude*")), "legacy Claude workflow must not exist")

readme = (ROOT / "README.md").read_text()
docs_index = (ROOT / "docs/README.md").read_text()
contracts_readme = (ROOT / "contracts/README.md").read_text()
require("docs/README.md" in readme, "README must link the repository documentation index")
require("just test-integration" in readme, "README must name the integration tier")
require(
    "just test-integration-neo4j" in readme and "Alpine package index" in readme and "pinned Neo4j image" in readme,
    "README must say the integration tier needs the network and name the offline Neo4j-only run",
)
require("test-integration-pg19" not in readme, "README must not name the retired PostgreSQL 19 beta tier")
require("architecture.md" in docs_index and "runtime-configuration.md" in docs_index, "documentation index is incomplete")
for stale in ("SimplicityGuy", "schema-init"):
    require(stale not in readme and stale not in docs_index, f"published repository docs retain stale name: {stale}")
for owner in ("discogs-ingestion", "musicbrainz-ingestion", "python-libraries", "deployment"):
    require(owner in contracts_readme, f"persistence contract documentation is missing owner: {owner}")
require(
    "former combined `catalog-ingestion` repository" in contracts_readme,
    "retired combined ingestion ownership must be explicitly historical",
)

# Git conflict markers: <<<<<<< and >>>>>>> open or close a conflict, and ||||||| opens the base section.
# A bare ======= is not matched because it is also a Markdown setext heading underline.
CONFLICT_MARKER = re.compile(r"^(<{7}|>{7}|\|{7})(\s|$)", re.MULTILINE)

for markdown in (ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md")), *sorted((ROOT / "contracts").rglob("*.md"))):
    require(CONFLICT_MARKER.search(markdown.read_text()) is None, f"merge-conflict marker in {markdown.relative_to(ROOT)}")
    for target in re.findall(r"(?<!!)\[[^]]+\]\(([^)]+)\)", markdown.read_text()):
        if target.startswith(("https://", "http://", "mailto:", "#")):
            continue
        relative, _hash, fragment = target.partition("#")
        if relative:
            require((markdown.parent / relative).exists(), f"broken Markdown link in {markdown.relative_to(ROOT)}: {target}")
        destination = markdown.parent / relative if relative else markdown
        if fragment and destination.suffix == ".md" and destination.is_file():
            require(fragment in markdown_anchors(destination.read_text()), f"broken Markdown anchor in {markdown.relative_to(ROOT)}: {target}")

# The persistence contract, which other repositories vendor, names documentation by path and anchor.
for documentation in re.findall(r'"documentation": "([^"]+)"', (ROOT / "contracts/persistence/v1/compatibility.json").read_text()):
    relative, _hash, fragment = documentation.partition("#")
    require((ROOT / relative).is_file(), f"contract documentation is missing: {documentation}")
    require(not fragment or fragment in markdown_anchors((ROOT / relative).read_text()), f"contract documentation anchor is missing: {documentation}")

print("repository distribution contract passed")
