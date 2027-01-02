"""The Justfile recipe surface and the publication-hygiene wiring (automation docs/justfile-contract.md)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
JUST = shutil.which("just")
if JUST is None:
    raise RuntimeError("just is required to validate the recipe graph")

# The shared capability vocabulary from automation docs/justfile-contract.md.
SHARED_RECIPES = {
    "audit",
    "bump",
    "bump-preview",
    "build",
    "check",
    "coverage",
    "default",
    "format",
    "format-check",
    "image",
    "install-check",
    "license-check",
    "lint",
    "release-dry-run",
    "secret-scan",
    "setup",
    "test",
    "typecheck",
}
# Recipes beyond the shared vocabulary, declared as repository extensions.
REPOSITORY_EXTENSIONS = {
    "contract-check",
    "hygiene",
    "prepare-image",
    "prepare-runtime-wheel",
    "repository-check",
    "sdist-check",
    "test-integration",
    "test-integration-minimum",
    "test-integration-neo4j",
}


def _just(*arguments: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed recipe runner against this repository's Justfile
        [JUST, *arguments],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _dry_run(*recipes: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed recipe runner, dry run only
        [JUST, "--dry-run", *recipes],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stderr


def test_public_recipe_surface_matches_the_declared_extensions() -> None:
    assert not SHARED_RECIPES & REPOSITORY_EXTENSIONS
    assert set(_just("--summary").split()) == SHARED_RECIPES | REPOSITORY_EXTENSIONS


def test_setup_fetches_the_pinned_hygiene_script_and_check_runs_it_against_origin_main() -> None:
    # Match whole command lines: the recipe's own error message also mentions the fetch command.
    def command_lines(recipes: tuple[str, ...]) -> list[str]:
        return [line.strip() for line in _dry_run(*recipes).splitlines()]

    assert "just hygiene --fetch" in command_lines(("setup",))
    check = _dry_run("check")
    assert "just hygiene --fetch" not in command_lines(("check",))
    assert "set -- --base origin/main" in check
    assert 'exec python3 -I -B "$script" "$@"' in check


def test_hygiene_recipe_is_the_documented_pinned_sha_recipe() -> None:
    justfile = (ROOT / "Justfile").read_text()
    assert "\nhygiene *args:\n    #!/usr/bin/env bash\n" in justfile
    assert "scripts/verify-automation-pin.py" in justfile
    assert "--print-sha reusable-ci.yml" in justfile
    assert 'show "$pin:scripts/publication-hygiene.py"' in justfile


def test_fetch_verifies_the_pin_against_its_tag_before_fetching_and_check_stays_offline() -> None:
    justfile = (ROOT / "Justfile").read_text()
    recipe = justfile.split("\nhygiene *args:\n", 1)[1]
    # --verify (network) is requested only for --fetch, and runs before the fetch command.
    assert recipe.index("verify=(--verify)") < recipe.index("verify-automation-pin.py") < recipe.index("fetch --quiet")
    assert 'rev-parse --verify FETCH_HEAD)" != "$pin"' in recipe
    # Only --fetch selects the network mode; the offline `just check` run only parses.
    assert 'if [[ "${1:-}" == --fetch ]]; then\n      verify=(--verify)' in recipe
