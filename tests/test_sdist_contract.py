"""The sdist ships only its include list, whatever local state sits beside the tracked files."""

from __future__ import annotations

import tarfile
import tomllib
from io import BytesIO
from pathlib import Path

import pytest

from scripts import check_sdist


ROOT = Path(__file__).resolve().parents[1]


def test_sdist_include_list_is_explicit() -> None:
    hatch = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"]["targets"]
    assert hatch["sdist"]["only-include"] == list(check_sdist.INCLUDED_TREES)


def test_tracked_gitignore_ignores_local_state() -> None:
    # .git/info/exclude is per clone and hatchling never reads it; the tracked file must carry these.
    lines = (ROOT / ".gitignore").read_text().splitlines()
    for directory in (".beads/", ".bh/", ".100x/"):
        assert directory in lines


def test_just_check_runs_the_sdist_check() -> None:
    justfile = (ROOT / "Justfile").read_text()
    check = next(line for line in justfile.splitlines() if line.startswith("check:"))
    assert "sdist-check" in check.split()
    assert "\nsdist-check:\n    uv run python scripts/check_sdist.py\n" in justfile


def test_members_from_the_reported_local_build_fall_outside_the_include_list() -> None:
    # What the owner's 54.5 MB 0.16.1 sdist held next to the package.
    leaked = [
        ".beads/backup/issues.jsonl",
        ".beads/issues.jsonl",
        ".bh/state.json",
        ".100x/run.md",
        ".github/workflows/ci.yml",
        "docs/spikes/gm-database-schema-bvhb-schema-successor.md",
        "tests/test_initializer.py",
        "scripts/check-repository.py",
        "uv.lock",
    ]
    assert check_sdist.outside_include_list(leaked) == sorted(leaked)


def test_package_members_are_inside_the_include_list() -> None:
    members = [
        "PKG-INFO",
        "pyproject.toml",
        ".gitignore",
        "README.md",
        "LICENSE",
        "NOTICE",
        "src/groovemap_schema/initializer.py",
        "contracts/persistence/v1/compatibility.json",
    ]
    assert check_sdist.outside_include_list(members) == []
    # A prefix match on the directory name alone is not enough.
    assert check_sdist.outside_include_list(["srcx/evil.py", "contracts-old/x.json"]) == ["contracts-old/x.json", "srcx/evil.py"]


def test_spikes_and_audits_stay_out_of_both_distributions() -> None:
    """docs/spikes and docs/audits are tracked evidence, never package data (gm-database-schema-i0y7)."""
    evidence = ["docs/spikes/gm-database-schema-9c8.1-graph-table-performance.md", "docs/audits/2026-11-14-unread-index-drops.md"]
    assert check_sdist.outside_include_list(evidence) == sorted(evidence)
    assert check_sdist.outside_wheel_package(evidence) == sorted(evidence)
    wheel = [
        "groovemap_schema/postgres.py",
        "groovemap_schema/pg/graph.py",
        "groovemap_database_schema-0.17.0.dist-info/METADATA",
    ]
    assert check_sdist.outside_wheel_package(wheel) == []


def _sdist(path: Path, names: list[str]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, BytesIO(b"x"))
    return path


def test_sdist_members_strip_the_top_directory(tmp_path: Path) -> None:
    archive = _sdist(tmp_path / "a.tar.gz", ["pkg-1.0/PKG-INFO", "pkg-1.0/.bh/state.json"])
    assert check_sdist.sdist_members(archive) == ["PKG-INFO", ".bh/state.json"]


def test_sdist_members_reject_more_than_one_top_directory(tmp_path: Path) -> None:
    archive = _sdist(tmp_path / "b.tar.gz", ["pkg-1.0/PKG-INFO", "other/.beads/issues.jsonl"])
    with pytest.raises(SystemExit):
        check_sdist.sdist_members(archive)
