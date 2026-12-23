"""Exercise the full source checker with independent CI and release revisions."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
# The current automation release, v0.1.0. Dependabot moves the SHA and its comment together.
PINNED_SHA = "8e00573c94eac5e4f9a5cad6b989b51f6572fde5"
PINNED = f"{PINNED_SHA} # v0.1.0"
# A different full SHA with a newer version comment: a Dependabot bump must keep passing.
BUMPED_SHA = "0123456789abcdef0123456789abcdef01234567"


def indexed_fixture(root: Path) -> None:
    """Copy tracked working-tree source, excluding generated/private directories."""
    result = subprocess.run(  # noqa: S603 - fixed Git read of this repository's tracked source
        ["git", "-C", str(ROOT), "ls-files", "-z"],  # noqa: S607 - trusted test PATH
        check=True,
        capture_output=True,
        text=True,
    )
    for name in result.stdout.split("\0"):
        if not name:
            continue
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    for arguments in (["init", "--quiet"], ["add", "."]):
        subprocess.run(  # noqa: S603 - fixed setup of a disposable source-policy fixture
            ["git", "-C", str(root), *arguments],  # noqa: S607 - trusted test PATH
            check=True,
            capture_output=True,
        )


@pytest.mark.parametrize(
    ("workflow_name", "before", "after", "expected_valid"),
    [
        pytest.param("ci.yml", PINNED, PINNED, True, id="current-pin-accepted"),
        pytest.param("release.yml", PINNED, PINNED, True, id="current-release-pin-accepted"),
        pytest.param("ci.yml", PINNED, f"{BUMPED_SHA} # v0.2.0", True, id="bumped-sha-with-version-comment-accepted"),
        pytest.param("release.yml", PINNED, f"{BUMPED_SHA} # v1.10.3", True, id="bumped-release-sha-accepted"),
        pytest.param("ci.yml", PINNED, PINNED_SHA, False, id="missing-version-comment-rejected"),
        pytest.param("release.yml", PINNED, PINNED_SHA, False, id="missing-version-comment-release-rejected"),
        pytest.param("ci.yml", PINNED, f"{PINNED_SHA[:12]} # v0.1.0", False, id="short-sha-rejected"),
        pytest.param("ci.yml", PINNED, f"{PINNED_SHA.upper()} # v0.1.0", False, id="uppercase-sha-rejected"),
        pytest.param("ci.yml", PINNED, f"{PINNED_SHA} # main", False, id="non-version-comment-rejected"),
        pytest.param("ci.yml", PINNED, f"{PINNED_SHA} # v0.1", False, id="partial-version-comment-rejected"),
        pytest.param("ci.yml", "groovemap-music/automation", "foreign/automation", False, id="foreign-ci-owner-rejected"),
    ],
)
def test_exact_independent_workflow_policy(tmp_path: Path, workflow_name: str, before: str, after: str, expected_valid: bool) -> None:
    indexed_fixture(tmp_path)
    workflow = tmp_path / ".github" / "workflows" / workflow_name
    text = workflow.read_text()
    assert text.count(before) == 1
    workflow.write_text(text.replace(before, after))

    result = subprocess.run(  # noqa: S603 - actual repository-owned checker in an isolated fixture
        [sys.executable, str(tmp_path / "scripts" / "check-repository.py")],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )

    if expected_valid:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "repository distribution contract passed" in result.stdout
    else:
        assert result.returncode != 0
        reusable_name = "reusable-ci.yml" if workflow_name == "ci.yml" else "reusable-release.yml"
        assert f"{workflow_name} must pin {reusable_name} to a full lowercase commit SHA" in result.stderr


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param("      platforms: linux/amd64,linux/arm64\n", "", id="platforms-removed"),
        pytest.param("platforms: linux/amd64,linux/arm64", "platforms: linux/amd64", id="arm64-dropped"),
        pytest.param(
            "prepare-image-command: just prepare-image", "prepare-image-command: just prepare-runtime-wheel", id="application-wheel-unstaged"
        ),
    ],
)
def test_release_must_publish_both_platforms_from_a_complete_context(tmp_path: Path, before: str, after: str) -> None:
    indexed_fixture(tmp_path)
    workflow = tmp_path / ".github" / "workflows" / "release.yml"
    text = workflow.read_text()
    assert text.count(before) == 1
    workflow.write_text(text.replace(before, after))

    result = subprocess.run(  # noqa: S603 - actual repository-owned checker in an isolated fixture
        [sys.executable, str(tmp_path / "scripts" / "check-repository.py")],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "release does not execute the full shared release contract" in result.stderr
