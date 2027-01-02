"""The supported-minimum script, run against stub `docker` and `uv`: pinned image, version assertion, selection."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-minimum-postgres.sh"
BASH = shutil.which("bash")
PINNED = "postgres:18-alpine@sha256:d3e1620b530c944afa6e887d22eb899824da68e19c52024bf98f5220c88a65b2"

_DOCKER_STUB = """#!/usr/bin/env bash
printf 'docker\\x1f%s\\n' "$(IFS=$'\\x1f'; echo "$*")" >> "$STUB_LOG"
case "$1" in
    image) [[ -z "${STUB_ABSENT:-}" ]] ;;
    port) echo "127.0.0.1:4242" ;;
    exec) [[ " $* " == *SHOW* ]] && echo "${STUB_VERSION_NUM:-180000}"; exit 0 ;;
    *) exit 0 ;;
esac
"""
_UV_STUB = """#!/usr/bin/env bash
printf 'uv\\x1f%s\\n' "$(IFS=$'\\x1f'; echo "$*")" >> "$STUB_LOG"
printf 'env\\x1fPOSTGRES_HOST=%s\\x1fPOSTGRES_EXPECTED_MAJOR=%s\\n' "$POSTGRES_HOST" "$POSTGRES_EXPECTED_MAJOR" >> "$STUB_LOG"
"""


def _run(tmp_path: Path, **environment: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    if BASH is None:
        pytest.fail("bash is required to run scripts/test-minimum-postgres.sh")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("docker", _DOCKER_STUB), ("uv", _UV_STUB)):
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    env = {key: value for key, value in os.environ.items() if not key.startswith(("INTEGRATION_", "POSTGRES_", "NEO4J_"))}
    env.update(PATH=f"{stubs}{os.pathsep}{env['PATH']}", STUB_LOG=str(log), **environment)
    result = subprocess.run([BASH, str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, check=False)  # noqa: S603 - the repository's own script against stubs
    return result, [line.split("\x1f") for line in log.read_text().splitlines()]


def test_the_default_runs_only_the_pinned_postgresql_18_image_and_the_minimum_tests(tmp_path: Path) -> None:
    result, calls = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    runs = [call[2:] for call in calls if call[:2] == ["docker", "run"]]
    assert len(runs) == 1, f"only PostgreSQL may start, got {runs}"
    assert runs[0][-1] == PINNED
    pytest_call = next(call for call in calls if call[:3] == ["uv", "run", "pytest"])
    assert pytest_call[pytest_call.index("-m") + 1] == "minimum_engine"
    environment = next(call for call in calls if call[0] == "env")
    assert environment[1:] == ["POSTGRES_HOST=127.0.0.1:4242", "POSTGRES_EXPECTED_MAJOR=18"]


def test_a_server_of_another_major_version_fails_before_any_test_runs(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, STUB_VERSION_NUM="190000")

    assert result.returncode == 1
    assert "expected PostgreSQL 18 but" in result.stderr
    assert not any(call[0] == "uv" for call in calls)


def test_pull_never_fails_before_starting_anything_when_the_image_is_absent(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, INTEGRATION_PULL="never", STUB_ABSENT="1")

    assert result.returncode == 1
    assert "is not present locally" in result.stderr
    assert not any(call[:2] == ["docker", "run"] for call in calls)
