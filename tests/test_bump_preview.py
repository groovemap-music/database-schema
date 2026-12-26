from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

from scripts import check_bump_preview


ROOT = Path(__file__).resolve().parents[1]
SUBJECT_RULE = "cz_subject_conventional_commits"


def test_accepts_valid_preview() -> None:
    output = "bump: version 0.1.0 -> 0.2.0\n\n## v0.2.0 (2026-12-13)\n\n### Feat\n\n- **postgres**: add a table\n"
    assert check_bump_preview.accepted_result(0, output)


def test_accepts_only_the_explicit_no_commits_result() -> None:
    output = "[NO_COMMITS_FOUND]\nNo new commits found."
    assert check_bump_preview.accepted_result(3, output)
    assert not check_bump_preview.accepted_result(4, output)
    assert not check_bump_preview.accepted_result(3, "No new commits found.")


def test_accepts_only_the_explicit_release_gap_result() -> None:
    output = """bump: version 0.1.1 → 0.2.0
tag to create: v0.2.0
increment detected: MINOR
No tag found to do an incremental changelog
"""
    assert check_bump_preview.accepted_result(16, output)
    assert not check_bump_preview.accepted_result(15, output)
    assert not check_bump_preview.accepted_result(16, "No tag found to do an incremental changelog")


def test_accepts_only_the_explicit_not_eligible_result() -> None:
    output = """bump: version 0.2.1 -> 0.2.1
tag to create: v0.2.1

[NO_COMMITS_TO_BUMP]
The commits found are not eligible to be bumped
"""
    assert check_bump_preview.accepted_result(21, output)
    assert not check_bump_preview.accepted_result(20, output)
    assert not check_bump_preview.accepted_result(21, "The commits found are not eligible to be bumped")
    assert not check_bump_preview.accepted_result(21, "[NO_COMMITS_TO_BUMP]")


def test_propagates_unexpected_commitizen_failure(monkeypatch) -> None:
    result = subprocess.CompletedProcess(check_bump_preview.COMMAND, 7, stdout="", stderr="invalid config\n")
    monkeypatch.setattr(check_bump_preview.subprocess, "run", lambda *_args, **_kwargs: result)

    assert check_bump_preview.main() == 7


EMPTY_RELEASE_PREVIEW = """bump: version 0.17.0 → 0.18.0
tag to create: v0.18.0
increment detected: MINOR

## v0.18.0 (2026-12-13)

"""


def test_rejects_a_bump_whose_changelog_section_is_empty() -> None:
    assert check_bump_preview.empty_release(EMPTY_RELEASE_PREVIEW) == "v0.18.0 (2026-12-13)"
    assert not check_bump_preview.accepted_result(0, EMPTY_RELEASE_PREVIEW)
    assert not check_bump_preview.accepted_result(0, EMPTY_RELEASE_PREVIEW + "### Feat\n\n")
    assert not check_bump_preview.accepted_result(0, "bump: version 0.1.0 -> 0.2.0\n")


def test_reads_only_the_new_release_section() -> None:
    later_section = "## v0.17.0 (2026-12-01)\n\n### Fix\n\n- **postgres**: an older entry\n"
    assert check_bump_preview.empty_release(EMPTY_RELEASE_PREVIEW + later_section) == "v0.18.0 (2026-12-13)"


def test_main_fails_an_empty_release_that_commitizen_reports_as_success(monkeypatch, capsys) -> None:
    result = subprocess.CompletedProcess(check_bump_preview.COMMAND, 0, stdout=EMPTY_RELEASE_PREVIEW, stderr="")
    monkeypatch.setattr(check_bump_preview.subprocess, "run", lambda *_args, **_kwargs: result)

    assert check_bump_preview.main() == 1
    assert "would release v0.18.0 (2026-12-13) with an empty changelog section" in capsys.readouterr().err


# A Dependabot squash merge shaped like a04d55b: the subject is a chore, and the body quotes upstream
# commit subjects inside HTML, wrapped so that each of them starts a line.
DEPENDABOT_SUBJECT = "chore(deps-dev): bump commitizen from 4.19.4 to 4.20.1 in the pip-version group (#44)"
DEPENDABOT_BODY = """Bumps the pip-version group with 1 update:
[commitizen](https://github.com/commitizen-tools/commitizen).

<details>
<summary>Commits</summary>
<ul>
<li><a
href="https://github.com/commitizen-tools/commitizen/commit/98e3644"><code>98e3644</code></a>
feat(config): add the commit_encoding setting for commit message
files</li>
<li><a
href="https://github.com/commitizen-tools/commitizen/commit/6ecdf08"><code>6ecdf08</code></a>
fix(init): read pyproject.toml as UTF-8</li>
<li><a
href="https://github.com/commitizen-tools/commitizen/commit/aaaaaaa"><code>aaaaaaa</code></a>
feat(environment)!: add Python runtime component</li>
</ul>
</details>"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(("git", *args), cwd=repo, check=True, capture_output=True)  # noqa: S603, S607


def commit(repo: Path, subject: str, body: str = "") -> None:
    (repo / "history.txt").write_text(f"{(repo / 'history.txt').read_text()}{subject}\n")
    git(repo, "add", "history.txt")
    git(repo, "commit", "--quiet", "--message", subject, *(("--message", body) if body else ()))


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Return a function that makes a git repo released at v0.1.0 under the named Commitizen rule."""
    home = tmp_path / "home"
    home.mkdir()
    for name, value in {
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }.items():
        monkeypatch.setenv(name, value)

    def make(rule: str) -> Path:
        repo = tmp_path / rule
        repo.mkdir()
        git(repo, "init", "--quiet", "--initial-branch=main")
        (repo / "pyproject.toml").write_text(
            f"""[tool.commitizen]
name = "{rule}"
version_provider = "commitizen"
version = "0.1.0"
version_scheme = "pep440"
major_version_zero = true
tag_format = "v$version"
update_changelog_on_bump = true
changelog_file = "CHANGELOG.md"
"""
        )
        (repo / "CHANGELOG.md").write_text("## v0.1.0 (2026-12-01)\n\n### Feat\n\n- the first release\n")
        (repo / "history.txt").write_text("")
        git(repo, "add", ".")
        commit(repo, "feat: the first release")
        git(repo, "tag", "--annotate", "v0.1.0", "--message", "v0.1.0")
        monkeypatch.chdir(repo)
        return repo

    return make


def preview(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    returncode = check_bump_preview.main((sys.executable, "-m", "commitizen", *check_bump_preview.COMMAND[1:]))
    captured = capsys.readouterr()
    return returncode, captured.out, captured.err


def test_repository_reads_commit_subjects_only() -> None:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["commitizen"]
    assert settings["name"] == SUBJECT_RULE
    # Read the registration Commitizen discovers without importing Commitizen, whose import disables
    # every logger configured before it and would break the caplog tests that run after this one.
    rules = {entry.name: entry.value for entry in metadata.entry_points(group="commitizen.plugin")}
    assert rules[SUBJECT_RULE] == "groovemap_commitizen_rule:SubjectConventionalCommitsCz"


def test_a_feat_quoted_in_a_chore_body_does_not_bump(release_repo, capsys) -> None:
    release_repo(SUBJECT_RULE)
    commit(Path.cwd(), DEPENDABOT_SUBJECT, DEPENDABOT_BODY)
    commit(Path.cwd(), "ci: pin the reusable workflows")

    returncode, out, err = preview(capsys)

    assert returncode == 0
    assert all(marker in f"{out}{err}" for marker in check_bump_preview.NOT_ELIGIBLE_MARKERS)
    assert "increment detected" not in out


def test_the_stock_rule_cuts_an_empty_release_and_the_preview_rejects_it(release_repo, capsys) -> None:
    release_repo("cz_conventional_commits")
    commit(Path.cwd(), DEPENDABOT_SUBJECT, DEPENDABOT_BODY)

    returncode, out, err = preview(capsys)

    assert "increment detected: MINOR" in out
    assert returncode == 1
    assert "with an empty changelog section" in err


def test_a_feat_subject_still_bumps_and_lists_only_subjects(release_repo, capsys) -> None:
    release_repo(SUBJECT_RULE)
    commit(Path.cwd(), DEPENDABOT_SUBJECT, DEPENDABOT_BODY)
    commit(Path.cwd(), "fix(postgres): keep the dump version on reload", "feat: a paragraph of the body, not a change")
    commit(Path.cwd(), "feat(postgres): add dump_version to the Discogs entity tables")

    returncode, out, _err = preview(capsys)

    assert returncode == 0
    assert "bump: version 0.1.0 → 0.2.0" in out
    assert "increment detected: MINOR" in out
    section = check_bump_preview.release_section(out)
    assert section is not None
    entries = [line for line in section[1] if line.startswith("- ")]
    assert entries == [
        "- **postgres**: add dump_version to the Discogs entity tables",
        "- **postgres**: keep the dump version on reload",
    ]


def test_a_fix_subject_quoting_feat_in_its_body_bumps_only_the_patch(release_repo, capsys) -> None:
    release_repo(SUBJECT_RULE)
    commit(Path.cwd(), "fix(postgres): keep the dump version on reload", "feat: quoted in a fix body\n\nBREAKING CHANGE: quoted too")

    returncode, out, _err = preview(capsys)

    assert returncode == 0
    assert "increment detected: PATCH" in out


def test_a_breaking_change_marked_in_the_subject_still_counts(release_repo, capsys) -> None:
    release_repo(SUBJECT_RULE)
    commit(Path.cwd(), "fix(postgres)!: retire the natural-key constraint")

    returncode, out, _err = preview(capsys)

    assert returncode == 0
    assert "increment detected: MINOR" in out
    assert "- **postgres**: retire the natural-key constraint" in out
