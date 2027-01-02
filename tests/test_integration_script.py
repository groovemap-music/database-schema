"""The integration script's store selection and pull policy, run against stub `docker` and `uv`.

Found by the ship-readiness judge (gm-database-schema-x3u4): the script always started PostgreSQL
from the locally built pgvector image, so the Neo4j half could not run on a machine that held the
pinned Neo4j image but could not build pgvector. These tests run the real script with `docker` and
`uv` replaced by stubs that record their arguments, so they need neither Docker nor a database.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-integration.sh"
BASH = shutil.which("bash")
JUST = shutil.which("just")
NEO4J_IMAGE = "neo4j:2026-community@sha256:dbc377fb9cd8fe8dabc19d3041b197d5ca0ef8bae514cea175b8df265e5b7a76"
POSTGRES_LOCAL_IMAGE = "database-schema-postgres19-pgvector:local"

# Each stub appends one line per call: its name, then its arguments separated by a unit separator.
_DOCKER_STUB = """#!/usr/bin/env bash
printf 'docker\\x1f%s\\n' "$(IFS=$'\\x1f'; echo "$*")" >> "$STUB_LOG"
case "$1" in
    image) [[ " ${STUB_ABSENT_IMAGES:-} " != *" $3 "* ]] ;;
    port) echo "127.0.0.1:4242" ;;
    *) exit 0 ;;
esac
"""
_UV_STUB = """#!/usr/bin/env bash
printf 'uv\\x1f%s\\n' "$(IFS=$'\\x1f'; echo "$*")" >> "$STUB_LOG"
printf 'env\\x1fPOSTGRES_HOST=%s\\x1fNEO4J_HOST=%s\\n' "$POSTGRES_HOST" "$NEO4J_HOST" >> "$STUB_LOG"
"""


def _run(tmp_path: Path, **environment: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    if BASH is None:
        pytest.fail("bash is required to run scripts/test-integration.sh")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("docker", _DOCKER_STUB), ("uv", _UV_STUB)):
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("INTEGRATION_", "POSTGRES_", "NEO4J_")) and not key.endswith("_INTEGRATION_IMAGE")
    }
    env.update(PATH=f"{stubs}{os.pathsep}{env['PATH']}", STUB_LOG=str(log), **environment)
    result = subprocess.run([BASH, str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # noqa: S603 - the repository's own script against stubs
    calls = [line.split("\x1f") for line in log.read_text().splitlines()]
    return result, calls


def _docker_runs(calls: list[list[str]]) -> list[list[str]]:
    return [call[2:] for call in calls if call[:2] == ["docker", "run"]]


def _option(arguments: list[str], option: str) -> str:
    return arguments[arguments.index(option) + 1]


def test_neo4j_only_starts_no_postgresql_pulls_nothing_and_selects_the_neo4j_only_tests(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, INTEGRATION_STORES="neo4j", INTEGRATION_PULL="never")
    assert result.returncode == 0, result.stderr

    runs = _docker_runs(calls)
    assert len(runs) == 1, f"exactly one engine container must start, got {runs}"
    assert runs[0][-1] == NEO4J_IMAGE
    assert _option(runs[0], "--pull") == "never"
    assert not any(POSTGRES_LOCAL_IMAGE in call or "pg_isready" in call for call in calls)
    # With pull never, the script checks the image is present before it starts anything.
    assert ["docker", "image", "inspect", NEO4J_IMAGE] in calls

    pytest_call = next(call for call in calls if call[:3] == ["uv", "run", "pytest"])
    assert _option(pytest_call, "-m") == "integration and neo4j_only"
    environment = next(call for call in calls if call[0] == "env")
    # A PostgreSQL that was never started resolves nowhere, never to whatever listens on localhost.
    assert environment[1] == "POSTGRES_HOST=postgres-not-started.invalid:5432"
    assert environment[2] == "NEO4J_HOST=bolt://127.0.0.1:4242"


def test_the_default_run_is_the_gate_both_engines_and_every_integration_test(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr

    runs = _docker_runs(calls)
    assert [run[-1] for run in runs] == [POSTGRES_LOCAL_IMAGE, NEO4J_IMAGE]
    assert {_option(run, "--pull") for run in runs} == {"missing"}
    assert not any(call[:3] == ["docker", "image", "inspect"] for call in calls)

    pytest_call = next(call for call in calls if call[:3] == ["uv", "run", "pytest"])
    assert _option(pytest_call, "-m") == "integration and not minimum_engine"
    environment = next(call for call in calls if call[0] == "env")
    assert environment[1] == "POSTGRES_HOST=127.0.0.1:4242"


def test_pull_never_fails_before_starting_anything_when_the_pinned_image_is_absent(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, INTEGRATION_STORES="neo4j", INTEGRATION_PULL="never", STUB_ABSENT_IMAGES=NEO4J_IMAGE)

    assert result.returncode == 1
    assert f"{NEO4J_IMAGE} is not present locally" in result.stderr
    assert _docker_runs(calls) == []
    assert not any(call[0] == "uv" for call in calls)


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"INTEGRATION_STORES": "postgres"}, "INTEGRATION_STORES must include neo4j"),
        ({"INTEGRATION_STORES": "neo4j mysql"}, "unknown store 'mysql'"),
        ({"INTEGRATION_PULL": "sometimes"}, "unknown policy 'sometimes'"),
    ],
)
def test_an_unsupported_selection_is_refused_before_any_container_starts(tmp_path: Path, environment: dict[str, str], message: str) -> None:
    result, calls = _run(tmp_path, **environment)

    assert result.returncode == 2
    assert message in result.stderr
    assert calls == []


def test_the_neo4j_recipe_builds_nothing_and_runs_the_shared_script_offline() -> None:
    if JUST is None:
        pytest.fail("just is required to validate the recipe graph")
    result = subprocess.run([JUST, "--dry-run", "test-integration-neo4j"], cwd=ROOT, capture_output=True, text=True, check=True)  # noqa: S603 - dry run only
    commands = [line.strip() for line in result.stderr.splitlines() if line.strip()]

    assert commands == ["INTEGRATION_STORES=neo4j INTEGRATION_PULL=never bash scripts/test-integration.sh"]
