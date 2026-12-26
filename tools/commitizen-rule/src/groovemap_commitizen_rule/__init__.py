"""Conventional Commits for Commitizen, reading each commit's subject line and nothing else.

Commitizen's `cz_conventional_commits` matches `bump_pattern` against every line of a commit's
subject and body, and parses each body paragraph for changelog entries. A body that quotes other
projects' history, as Dependabot's squash-merge bodies do with upstream release notes, then counts
as this project's own changes: a `chore(deps)` commit quoting `feat(config): ...` bumps the minor
version and releases an empty changelog section. No `bump_pattern` can tell a body line from the
subject, because Commitizen applies it to each line separately, so this rule removes the bodies in
`filter_commits`, the hook Commitizen calls before both the version increment and the changelog.

A breaking change must be marked with `!` in the subject (`feat(postgres)!: ...`): a
`BREAKING CHANGE:` footer alone no longer changes the version.
"""

from __future__ import annotations

from commitizen.cz.conventional_commits import ConventionalCommitsCz
from commitizen.git import GitCommit


__all__ = ["SubjectConventionalCommitsCz"]


class SubjectConventionalCommitsCz(ConventionalCommitsCz):
    """`cz_conventional_commits`, with the version increment and changelog read from subjects only."""

    def filter_commits(self, commits: list[GitCommit]) -> list[GitCommit]:
        return [
            GitCommit(
                rev=commit.rev,
                title=commit.title,
                author=commit.author,
                author_email=commit.author_email,
                parents=list(commit.parents),
            )
            for commit in commits
        ]
