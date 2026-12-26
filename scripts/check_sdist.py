#!/usr/bin/env python3
"""Build the sdist in temporary directories and fail if it ships anything outside its include list.

Hatchling's sdist honours the tracked .gitignore but not .git/info/exclude, so an include list in
pyproject.toml is what keeps local state (the issue tracker under .beads/ and .bh/, 100x runs,
stray notes) out of a locally built package. Three builds, all outside the working tree:

1. The working tree exactly as it is, the scenario of a local `just build`.
2. A copy of the tracked files with decoy local state planted next to them. Its sdist must hold
   exactly the tracked files under the include list plus the files hatchling always adds, and the
   tracked .gitignore on its own (a fresh repository has no .git/info/exclude) must ignore the decoys.
3. A wheel built from that sdist, which proves the include list holds everything the package needs.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# Directories whose tracked contents make up the package (pyproject.toml only-include).
INCLUDED_TREES = ("src", "contracts")
# Files hatchling adds to every sdist (pyproject, the VCS ignore file, readme, license-files) and PKG-INFO.
INCLUDED_FILES = frozenset({"PKG-INFO", "pyproject.toml", ".gitignore", "README.md", "LICENSE", "NOTICE"})
# Local state that must never reach a package, and that the tracked .gitignore must ignore.
LOCAL_STATE_DECOYS = (".beads/issues.jsonl", ".beads/backup/issues.jsonl", ".bh/state.json", ".100x/run.md")
# Untracked files outside the include list that the tracked .gitignore does not cover.
STRAY_DECOYS = ("notes.md", "docs/untracked-draft.md")
WHEEL_REQUIRED = (
    "groovemap_schema/__init__.py",
    "groovemap_schema/postgres.py",
    "groovemap_schema/pg/__init__.py",
    "groovemap_schema/pg/graph.py",
    "groovemap_schema/declared_columns.json",
    "groovemap_schema/contracts/persistence/v1/compatibility.json",
)
# The wheel holds the one package and its metadata, nothing else: no docs (the spikes and audits
# under docs/ among them), tests or scripts.
WHEEL_TREES = ("groovemap_schema/", "groovemap_database_schema-")


def outside_include_list(members: list[str]) -> list[str]:
    """Return the sdist members, relative to the archive's top directory, that the include list does not allow."""
    return sorted(m for m in members if m not in INCLUDED_FILES and not any(m.startswith(f"{tree}/") for tree in INCLUDED_TREES))


def outside_wheel_package(names: list[str]) -> list[str]:
    """Return the wheel members that are neither the package nor its .dist-info metadata."""
    return sorted(name for name in names if not name.startswith(WHEEL_TREES))


def sdist_members(archive: Path) -> list[str]:
    with tarfile.open(archive, "r:gz") as tar:
        names = [member.name for member in tar.getmembers() if not member.isdir()]
    tops = {name.split("/", 1)[0] for name in names}
    if len(tops) != 1 or any("/" not in name for name in names):
        raise SystemExit(f"{archive.name}: expected every member under one top directory, found {sorted(tops)}")
    return [name.split("/", 1)[1] for name in names]


def _run(*command: str, cwd: Path) -> str:
    result = subprocess.run(command, cwd=cwd, check=False, capture_output=True, text=True)  # noqa: S603 - fixed build commands
    if result.returncode != 0:
        raise SystemExit(f"{' '.join(command)} failed in {cwd}:\n{result.stdout}{result.stderr}")
    return result.stdout


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("uv is required to build the sdist")
    return uv


def build(source: Path, out_dir: Path, kind: str) -> Path:
    _run(_uv(), "build", f"--{kind}", "--out-dir", str(out_dir), str(source), cwd=out_dir)
    pattern = "*.tar.gz" if kind == "sdist" else "*.whl"
    built = sorted(out_dir.glob(pattern))
    if len(built) != 1:
        raise SystemExit(f"expected one {kind} in {out_dir}, found {[path.name for path in built]}")
    return built[0]


def tracked_files(root: Path) -> list[str]:
    return [name for name in _run("git", "ls-files", "-z", cwd=root).split("\0") if name]


def stage_tracked_copy(root: Path, destination: Path) -> list[str]:
    """Copy the tracked files into a fresh repository, plant the decoys, and return the tracked names."""
    names = tracked_files(root)
    for name in names:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / name, target)
    # A fresh repository bounds hatchling's .gitignore lookup and has nothing in .git/info/exclude.
    _run("git", "init", "--quiet", cwd=destination)
    for decoy in (*LOCAL_STATE_DECOYS, *STRAY_DECOYS):
        target = destination / decoy
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("decoy: must not be packaged\n")
    return names


def check_tracked_gitignore(staged: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed git command in the staged copy
        ["git", "check-ignore", "--no-index", *LOCAL_STATE_DECOYS],  # noqa: S607 - git from PATH, as in every script here
        cwd=staged,
        check=False,
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.split())
    missing = [decoy for decoy in LOCAL_STATE_DECOYS if decoy not in ignored]
    if missing:
        raise SystemExit(f"the tracked .gitignore does not ignore local state: {missing}")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="check-sdist-") as scratch:
        work = Path(scratch)

        # 1. The working tree as it is.
        tree_out = work / "tree"
        tree_out.mkdir()
        tree_sdist = build(ROOT, tree_out, "sdist")
        stray = outside_include_list(sdist_members(tree_sdist))
        if stray:
            raise SystemExit(f"{tree_sdist.name} from the working tree ships {len(stray)} files outside the include list: {stray[:20]}")

        # 2. Tracked files plus decoys: the sdist must hold exactly the included tracked files.
        staged = work / "source"
        staged.mkdir()
        names = stage_tracked_copy(ROOT, staged)
        check_tracked_gitignore(staged)
        staged_out = work / "staged"
        staged_out.mkdir()
        staged_sdist = build(staged, staged_out, "sdist")
        members = set(sdist_members(staged_sdist))
        expected = {name for name in names if any(name.startswith(f"{tree}/") for tree in INCLUDED_TREES)} | INCLUDED_FILES
        if members != expected:
            raise SystemExit(
                f"{staged_sdist.name} does not match its include list:\n"
                f"  unexpected: {sorted(members - expected)}\n"
                f"  missing:    {sorted(expected - members)}"
            )

        # 3. The sdist alone must build a complete wheel.
        wheel_out = work / "wheel"
        wheel_out.mkdir()
        wheel = build(staged_sdist, wheel_out, "wheel")
        with zipfile.ZipFile(wheel) as archive:
            wheel_names = set(archive.namelist())
        missing = [name for name in WHEEL_REQUIRED if name not in wheel_names]
        if missing:
            raise SystemExit(f"the wheel built from {staged_sdist.name} is missing {missing}")
        stray_in_wheel = outside_wheel_package(sorted(wheel_names))
        if stray_in_wheel:
            raise SystemExit(f"the wheel built from {staged_sdist.name} ships files outside the package: {stray_in_wheel[:20]}")

    print(f"sdist ships only its include list ({len(members)} files); its wheel builds complete")


if __name__ == "__main__":
    sys.exit(main())
