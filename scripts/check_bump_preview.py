"""Validate the next Commitizen bump, including explicit release-boundary states.

A preview that bumps the version must also write something under the new version's changelog
heading. An empty section means the increment came from text that is not a change of this
project's, so the preview fails rather than letting that release be cut.
"""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Sequence


COMMAND = ("cz", "bump", "--dry-run", "--changelog", "--yes", "--check-consistency")
NO_COMMITS_EXIT = 3
NO_COMMITS_MARKERS = ("[NO_COMMITS_FOUND]", "No new commits found.")
RELEASE_GAP_EXIT = 16
RELEASE_GAP_MARKERS = (
    "bump: version ",
    "tag to create: v",
    "increment detected: ",
    "No tag found to do an incremental changelog",
)
NOT_ELIGIBLE_EXIT = 21
NOT_ELIGIBLE_MARKERS = ("[NO_COMMITS_TO_BUMP]", "The commits found are not eligible to be bumped")
RELEASE_HEADING = "## "


def release_section(output: str) -> tuple[str, list[str]] | None:
    """Return the title and body lines of the first release section in a preview, if it has one."""
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(RELEASE_HEADING):
            body: list[str] = []
            for following in lines[index + 1 :]:
                if following.startswith(RELEASE_HEADING):
                    break
                body.append(following)
            return line.removeprefix(RELEASE_HEADING).strip(), body
    return None


def empty_release(output: str) -> str | None:
    """Return the title of the release section the preview would write, when it has no entries."""
    section = release_section(output)
    if section is None:
        return None
    title, body = section
    if any(line.strip() and not line.lstrip().startswith("#") for line in body):
        return None
    return title


def accepted_result(returncode: int, output: str) -> bool:
    """Return whether Commitizen produced a valid explicit preview state."""
    return (
        (returncode == 0 and release_section(output) is not None and empty_release(output) is None)
        or (returncode == NO_COMMITS_EXIT and all(marker in output for marker in NO_COMMITS_MARKERS))
        or (returncode == RELEASE_GAP_EXIT and all(marker in output for marker in RELEASE_GAP_MARKERS))
        or (returncode == NOT_ELIGIBLE_EXIT and all(marker in output for marker in NOT_ELIGIBLE_MARKERS))
    )


def main(command: Sequence[str] = COMMAND) -> int:
    """Run Commitizen and preserve its output and unexpected failure status."""
    result = subprocess.run(command, check=False, capture_output=True, text=True)  # noqa: S603
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    output = f"{result.stdout}\n{result.stderr}"
    if accepted_result(result.returncode, output):
        return 0
    if result.returncode == 0:
        title = empty_release(output)
        if title is None:
            sys.stderr.write("ERROR the bump preview printed no changelog section for the new version\n")
        else:
            sys.stderr.write(
                f"ERROR the bump preview would release {title} with an empty changelog section: no commit subject since the "
                "last tag is a feat, fix, refactor, perf or breaking change, so nothing justifies this version\n"
            )
        return 1
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
