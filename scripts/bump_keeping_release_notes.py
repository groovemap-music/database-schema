"""Run the Commitizen bump without losing the hand-written `Unreleased` changelog section.

Commitizen regenerates everything under `Unreleased` from commit subjects, so whatever was written
there by hand is gone after `cz bump --changelog`. This wrapper reads that section first, runs the
bump, and puts the section under the new version heading as its `Release notes`. If the bump fails,
or any hand-written line would still be lost, the changelog is restored and the exit status is
nonzero.

Source: groovemap-music/automation, scripts/bump_keeping_release_notes.py. Vendor it unmodified.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence


COMMAND = ("cz", "bump", "--version-files-only", "--changelog", "--yes", "--check-consistency")
CHANGELOG = Path("CHANGELOG.md")
NOTES_HEADING = "### Release notes"
HEADING = re.compile(r"(#{1,6})[ \t]+(.*?)[ \t]*$")
VERSION_TITLE = re.compile(r"\[?v?\d+\.\d+")
FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")


def headings(lines: Sequence[str]) -> Iterator[tuple[int, int, str]]:
    """Yield (index, level, title) for each Markdown heading outside fenced code blocks."""
    fence = ""
    for index, line in enumerate(lines):
        marker = FENCE.match(line)
        if fence:
            if marker and marker.group(1).startswith(fence) and not line[marker.end() :].strip():
                fence = ""
        elif marker:
            fence = marker.group(1)
        elif heading := HEADING.match(line):
            yield index, len(heading.group(1)), heading.group(2)


def trim(lines: list[str]) -> list[str]:
    """Drop leading and trailing blank lines."""
    filled = [index for index, line in enumerate(lines) if line.strip()]
    return lines[filled[0] : filled[-1] + 1] if filled else []


def unreleased_body(lines: Sequence[str]) -> list[str]:
    """Return the body of the `Unreleased` section that precedes the latest version, if any."""
    start = None
    for index, level, title in headings(lines):
        if start is not None and level <= 2:
            return trim(list(lines[start:index]))
        if start is None and level == 2:
            if VERSION_TITLE.match(title):
                break
            if "unreleased" in title.lower():
                start = index + 1
    return trim(list(lines[start:])) if start is not None else []


def release_notes(body: list[str]) -> list[str]:
    """Shape a hand-written body into one `Release notes` subsection.

    Other level-3 headings, such as a hand-written `### Fix`, move one level down so that they stay
    inside the notes and do not repeat the headings Commitizen generates.
    """
    if not body:
        return []
    found = {index: (level, title) for index, level, title in headings(body)}
    own = {index for index, (level, title) in found.items() if level == 3 and title.lower() == "release notes"}
    demote = any(level <= 3 and index not in own for index, (level, _) in found.items())
    notes: list[str] = []
    for index, line in enumerate(body):
        if index in own or (index - 1 in own and not line.strip() and (not notes or not notes[-1].strip())):
            continue
        notes.append(f"#{line}" if demote and index in found and found[index][0] < 6 else line)
    return [NOTES_HEADING, "", *trim(notes)]


def lost_lines(before: Sequence[str], after: Sequence[str]) -> list[str]:
    """Return text lines of `before` that `after` no longer has; headings are free to move level."""

    def text(lines: Sequence[str]) -> list[str]:
        titles = {index for index, _, _ in headings(lines)}
        return [line.rstrip() for index, line in enumerate(lines) if index not in titles and line.strip()]

    return list((Counter(text(before)) - Counter(text(after))).elements())


def keep_release_notes(before: str, after: str) -> str:
    """Return the bumped changelog `after` with the notes written in `before` under the new version."""
    old, new = before.splitlines(), after.splitlines()
    notes = release_notes(unreleased_body(old))
    result = new
    if notes:
        known = {old[index] for index, level, _ in headings(old) if level == 2}
        added = [index for index, level, title in headings(new) if level == 2 and VERSION_TITLE.match(title) and new[index] not in known]
        if len(added) != 1:
            raise ValueError(f"expected the bump to add one version heading, found {len(added)}")
        head = added[0] + 1
        rest = new[head:]
        while rest and not rest[0].strip():
            rest = rest[1:]
        result = [*new[:head], "", *notes, *([""] if rest else []), *rest]
    if missing := lost_lines(old, result):
        raise ValueError("the bump would drop these changelog lines:\n" + "\n".join(missing))
    return "\n".join(result) + "\n" if notes else after


def main(command: Sequence[str] = COMMAND, changelog: Path = CHANGELOG) -> int:
    """Run the bump, then restore the hand-written notes; leave the changelog untouched on failure."""
    original = changelog.read_bytes() if changelog.is_file() else None
    result = subprocess.run(command, check=False)  # noqa: S603
    if original is None:
        return result.returncode
    if result.returncode != 0:
        changelog.write_bytes(original)
        return result.returncode
    updated = changelog.read_bytes()
    if updated == original:
        return 0
    try:
        merged = keep_release_notes(original.decode("utf-8"), updated.decode("utf-8"))
    except ValueError as error:
        changelog.write_bytes(original)
        sys.stderr.write(f"ERROR {changelog} restored: {error}\nVersion files may already be bumped; revert them before retrying.\n")
        return 1
    changelog.write_bytes(merged.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
