#!/usr/bin/env python3
"""Verify that every groovemap-music/automation pin is the commit its `# vX.Y.Z` comment names.

Nothing in GitHub ties the version comment to the SHA in front of it, and GitHub resolves a
`uses:` SHA across the whole fork network. A pin is therefore trusted only when the SHA equals the
commit that `refs/tags/vX.Y.Z` peels to in groovemap-music/automation's own refs, read with
`git ls-remote`. The SHA itself is never resolved, because that succeeds for fork commits too.

Two modes share one parser:

* offline: parse `.github/workflows/*.yml` and fail closed on anything that is not a plain,
  recognisable pin (`just check` runs this and stays network-free);
* `--verify`: additionally compare each pin with the remote tag (the fetch step and the caller's
  `Automation pin` CI job run this).

Standard library only, no dependency on the runner's setup, and no use of `str.removeprefix` or
newer syntax, so it runs on the runner's preinstalled python3 and on macOS.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


ROOT = Path(__file__).resolve().parents[1]
AUTOMATION_URL = "https://github.com/groovemap-music/automation.git"
AUTOMATION_NAME = "groovemap-music/automation"

SEMVER = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
# The only accepted spelling of an automation reference: a plain `uses:` line, optionally a list
# item, `@<40 lowercase hex>`, one space, `#`, one space, a version tag. Whitespace is `[ \t]`, not
# `\s`, which would also match line separators that YAML does not treat as such.
PIN_LINE = re.compile(
    rf"[ \t]*(?:-[ \t]+)?uses:[ \t]+groovemap-music/automation/\.github/workflows/"
    rf"(?P<workflow>[A-Za-z0-9._-]+\.ya?ml)@(?P<sha>[0-9a-f]{{40}}) # (?P<tag>{SEMVER})[ \t]*"
)
# Any way of writing a `uses` key, including quoted keys and keys inside flow mappings.
USES_KEY = re.compile(r"""(?<![A-Za-z0-9_])["']?uses["']?[ \t]*:""")
# A plain `uses: <value>` line: no quotes, anchors, aliases, tags, flow or block-scalar syntax.
PLAIN_USES_LINE = re.compile(r"""[ \t]*(?:-[ \t]+)?uses:[ \t]+[A-Za-z0-9./_-][^ \t"'&*!{}\[\]|>,`]*(?:[ \t]+#.*)?""")
COMPLEX_KEY = re.compile(r"[ \t]*(?:-[ \t]+)*\?(?:[ \t]|$)")
LEADING_TAB = re.compile(r" *\t")
# Line breaks other than LF that some YAML versions honour, and control characters that hide text.
HIDING_CHARACTERS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029\ufeff\u200b-\u200f\u202a-\u202e]")

LS_REMOTE_LINE = re.compile(r"(?P<sha>[0-9a-f]{40})\t(?P<ref>[^\t]+)")


class PinError(Exception):
    """A pin, or the file holding it, that must not be trusted."""


@dataclass(frozen=True)
class Pin:
    file: str
    line: int
    workflow: str
    sha: str
    tag: str


def parse_workflow(name: str, data: bytes) -> list[Pin]:
    """Return every automation pin in one workflow file, or raise PinError on anything ambiguous."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PinError(f"{name}: not valid UTF-8, so its references cannot be read reliably ({error})") from error
    if "\\" in text:
        raise PinError(f"{name}: contains a backslash, which can hide a reference from line matching; remove it")
    if "\r" in text.replace("\r\n", ""):
        raise PinError(f"{name}: contains a bare carriage return, which can hide a reference from line matching")
    if (hidden := HIDING_CHARACTERS.search(text)) is not None:
        raise PinError(f"{name}: contains the control or invisible character {hidden.group(0)!r}")

    pins: list[Pin] = []
    for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
        where = f"{name}:{number}"
        if LEADING_TAB.match(line):
            raise PinError(f"{where}: tab indentation is not valid YAML and can hide a reference")
        if COMPLEX_KEY.match(line):
            raise PinError(f"{where}: complex mapping keys (`?`) can hide a `uses:` key")
        names_automation = AUTOMATION_NAME in line.lower()
        if names_automation or USES_KEY.search(line) is not None:
            match = PIN_LINE.fullmatch(line)
            if match is not None:
                pins.append(Pin(name, number, match["workflow"], match["sha"], match["tag"]))
                continue
            if names_automation:
                raise PinError(
                    f"{where}: a line naming {AUTOMATION_NAME} must be exactly "
                    f"'uses: {AUTOMATION_NAME}/.github/workflows/<name>.yml@<40 lowercase hex> # vX.Y.Z': {line.strip()!r}"
                )
            if PLAIN_USES_LINE.fullmatch(line) is None:
                raise PinError(
                    f"{where}: `uses:` must be a plain `uses: <ref>` line; quoted, flow, anchored, aliased "
                    f"or multi-line forms can hide a reference: {line.strip()!r}"
                )
    return pins


def collect_pins(workflows: Path) -> list[Pin]:
    """Parse every workflow under a directory. An absent or empty directory is an error."""
    files = sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")])
    if not files:
        raise PinError(f"{workflows}: no workflow files to check")
    pins: list[Pin] = []
    for file in files:
        pins.extend(parse_workflow(file.name, file.read_bytes()))
    return pins


def peeled_commit(output: str, tag: str) -> str:
    """The commit a tag peels to, from `git ls-remote <repo> refs/tags/<tag> refs/tags/<tag>^{}`.

    An annotated tag prints the tag object on `refs/tags/<tag>` and the commit on the `^{}` line, so
    the `^{}` line wins. A lightweight tag prints only the commit. Any other output is an error: an
    unexpected ref is never skipped.
    """
    direct: str | None = None
    peeled: str | None = None
    for line in output.splitlines():
        match = LS_REMOTE_LINE.fullmatch(line)
        if match is None:
            raise PinError(f"unexpected git ls-remote output for {tag}: {line!r}")
        if match["ref"] == f"refs/tags/{tag}":
            if direct is not None:
                raise PinError(f"git ls-remote listed refs/tags/{tag} twice")
            direct = match["sha"]
        elif match["ref"] == f"refs/tags/{tag}^{{}}":
            if peeled is not None:
                raise PinError(f"git ls-remote listed refs/tags/{tag}^{{}} twice")
            peeled = match["sha"]
        else:
            raise PinError(f"git ls-remote returned a ref that is not the requested tag: {match['ref']!r}")
    commit = peeled if peeled is not None else direct
    if commit is None:
        raise PinError(f"tag {tag} does not exist in {AUTOMATION_NAME}")
    return commit


def git_ls_remote(tag: str) -> str:
    """Ask the automation repository itself, and only its own tag refs, what a tag points at."""
    command = ["git", "ls-remote", AUTOMATION_URL, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"]
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(  # noqa: S603 - fixed git command against a fixed URL; the tag matched SEMVER
            command, check=False, capture_output=True, text=True, timeout=120, env=environment
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PinError(f"could not run git ls-remote for {tag}: {error}") from error
    if result.returncode != 0:
        raise PinError(f"git ls-remote for {tag} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


def verify_pins(pins: Sequence[Pin], ls_remote: Callable[[str], str] = git_ls_remote) -> list[str]:
    """Require every pin to equal its tag's commit. Returns one report line per distinct pin."""
    if not pins:
        raise PinError("no groovemap-music/automation pin found to verify")
    report: list[str] = []
    errors: list[str] = []
    for tag in sorted({pin.tag for pin in pins}):
        try:
            commit = peeled_commit(ls_remote(tag), tag)
        except PinError as error:
            errors.append(f"{tag}: {error}")
            continue
        for pin in (candidate for candidate in pins if candidate.tag == tag):
            if pin.sha == commit:
                report.append(f"ok {pin.file}:{pin.line} {pin.workflow} {pin.sha} # {tag}")
            else:
                errors.append(f"{pin.file}:{pin.line}: pinned {pin.sha} but {tag} is {commit}; the pin is not that release")
    if errors:
        raise PinError("\n".join(errors))
    return report


def single_pin(pins: Sequence[Pin], workflow: str) -> Pin:
    """The one pin of a reusable workflow. Several different SHAs are an error, not a choice."""
    chosen = {(pin.sha, pin.tag) for pin in pins if pin.workflow == workflow}
    if len(chosen) != 1:
        raise PinError(f"expected exactly one distinct pin of {workflow}, found {len(chosen)}")
    sha, tag = next(iter(chosen))
    return next(pin for pin in pins if pin.workflow == workflow and pin.sha == sha and pin.tag == tag)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workflows", type=Path, default=ROOT / ".github" / "workflows", help="workflow directory")
    parser.add_argument("--verify", action="store_true", help="compare every pin with the remote tag (needs network)")
    parser.add_argument("--print-sha", metavar="WORKFLOW", help="print the pinned SHA of this reusable workflow, e.g. reusable-ci.yml")
    arguments = parser.parse_args(argv)
    try:
        pins = collect_pins(arguments.workflows)
        if arguments.verify:
            for line in verify_pins(pins):
                print(line, file=sys.stderr)
        if arguments.print_sha:
            print(single_pin(pins, arguments.print_sha).sha)
        elif not arguments.verify:
            print(f"{len(pins)} automation pin(s) are well formed", file=sys.stderr)
    except PinError as error:
        print(f"ERROR {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
