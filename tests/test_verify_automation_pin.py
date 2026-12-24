"""The automation pin is the commit its release tag names, and the parser fails closed.

Everything runs on recorded `git ls-remote` output: no network.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("verify_automation_pin", ROOT / "scripts" / "verify-automation-pin.py")
assert _spec is not None and _spec.loader is not None
verifier = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = verifier
_spec.loader.exec_module(verifier)

PIN_SHA = "8e00573c94eac5e4f9a5cad6b989b51f6572fde5"
TAG_OBJECT = "1111111111111111111111111111111111111111"
FORK_SHA = "2222222222222222222222222222222222222222"
USES = "groovemap-music/automation/.github/workflows/reusable-ci.yml"
GOOD = f"    uses: {USES}@{PIN_SHA} # v0.1.0\n"
HEADER = "jobs:\n  required:\n"

# Recorded `git ls-remote https://github.com/groovemap-music/automation.git refs/tags/v0.1.0 refs/tags/v0.1.0^{}`.
ANNOTATED = f"{TAG_OBJECT}\trefs/tags/v0.1.0\n{PIN_SHA}\trefs/tags/v0.1.0^{{}}\n"
LIGHTWEIGHT = f"{PIN_SHA}\trefs/tags/v0.1.0\n"


def pins_of(text: str) -> list:
    return verifier.parse_workflow("ci.yml", text.encode())


def test_the_current_workflows_parse_to_the_documented_pins() -> None:
    pins = verifier.collect_pins(ROOT / ".github" / "workflows")
    assert {(pin.workflow, pin.sha, pin.tag) for pin in pins} == {
        ("reusable-ci.yml", PIN_SHA, "v0.1.0"),
        ("reusable-release.yml", PIN_SHA, "v0.1.0"),
    }


@pytest.mark.parametrize("recorded", [pytest.param(ANNOTATED, id="annotated"), pytest.param(LIGHTWEIGHT, id="lightweight")])
def test_a_matching_pin_passes_for_annotated_and_lightweight_tags(recorded: str) -> None:
    report = verifier.verify_pins(pins_of(HEADER + GOOD), lambda _tag: recorded)
    assert report == [f"ok ci.yml:3 reusable-ci.yml {PIN_SHA} # v0.1.0"]


def test_the_annotated_commit_is_the_peeled_line_not_the_tag_object() -> None:
    assert verifier.peeled_commit(ANNOTATED, "v0.1.0") == PIN_SHA
    # Pinning the tag object is not pinning the commit.
    pins = pins_of(HEADER + GOOD.replace(PIN_SHA, TAG_OBJECT))
    with pytest.raises(verifier.PinError, match="is not that release"):
        verifier.verify_pins(pins, lambda _tag: ANNOTATED)


def test_a_sha_that_the_tag_does_not_name_fails() -> None:
    with pytest.raises(verifier.PinError, match=f"pinned {FORK_SHA} but v0.1.0 is {PIN_SHA}"):
        verifier.verify_pins(pins_of(HEADER + GOOD.replace(PIN_SHA, FORK_SHA)), lambda _tag: ANNOTATED)


def test_a_missing_tag_fails() -> None:
    with pytest.raises(verifier.PinError, match="does not exist"):
        verifier.verify_pins(pins_of(HEADER + GOOD), lambda _tag: "")


def test_an_older_release_commit_under_a_newer_comment_fails() -> None:
    with pytest.raises(verifier.PinError, match="is not that release"):
        verifier.verify_pins(pins_of(HEADER + GOOD.replace("v0.1.0", "v0.2.0")), lambda tag: f"{FORK_SHA}\trefs/tags/{tag}\n")


@pytest.mark.parametrize(
    "recorded",
    [
        pytest.param(f"{PIN_SHA}\trefs/heads/refs/tags/v0.1.0\n", id="branch-named-like-the-tag"),
        pytest.param(f"{PIN_SHA}\trefs/tags/v0.1.0\n{FORK_SHA}\trefs/tags/v0.1.0\n", id="duplicate-line"),
        pytest.param(f"{PIN_SHA} refs/tags/v0.1.0\n", id="not-tab-separated"),
        pytest.param(f"{PIN_SHA.upper()}\trefs/tags/v0.1.0\n", id="uppercase-sha"),
        pytest.param("fatal: unable to access\n", id="error-text"),
    ],
)
def test_unexpected_ls_remote_output_fails_closed(recorded: str) -> None:
    with pytest.raises(verifier.PinError):
        verifier.peeled_commit(recorded, "v0.1.0")


def test_no_pins_is_a_failure_not_a_pass() -> None:
    with pytest.raises(verifier.PinError, match="no groovemap-music/automation pin"):
        verifier.verify_pins([], lambda _tag: ANNOTATED)


def test_the_ls_remote_asks_for_exactly_the_tag_and_its_peeled_line(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = ANNOTATED
        stderr = ""

    def fake_run(command: list[str], **_: object) -> Done:
        seen.append(command)
        return Done()

    monkeypatch.setattr(verifier.subprocess, "run", fake_run)
    assert verifier.git_ls_remote("v0.1.0") == ANNOTATED
    assert seen == [["git", "ls-remote", "https://github.com/groovemap-music/automation.git", "refs/tags/v0.1.0", "refs/tags/v0.1.0^{}"]]


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"    uses: {USES}@{PIN_SHA}\n", id="no-version-comment"),
        pytest.param(f"    uses: {USES}@{PIN_SHA[:12]} # v0.1.0\n", id="short-sha"),
        pytest.param(f"    uses: {USES}@{PIN_SHA.upper()} # v0.1.0\n", id="uppercase-sha"),
        pytest.param(f"    uses: {USES}@{PIN_SHA} # main\n", id="non-version-comment"),
        pytest.param(f"    uses: {USES}@{PIN_SHA} #  v0.1.0\n", id="two-spaces-before-version"),
        pytest.param(f"    uses: {USES}@{PIN_SHA}  # v0.1.0\n", id="two-spaces-before-hash"),
        pytest.param(f"    uses: {USES}@{PIN_SHA} # v0.1.0 extra\n", id="text-after-version"),
        pytest.param(f"    uses: {USES}@main # v0.1.0\n", id="branch-ref"),
        pytest.param(f"    uses: {USES.upper()}@{PIN_SHA} # v0.1.0\n", id="uppercase-owner-any-case"),
        pytest.param(f"    uses: {USES}@{PIN_SHA}# v0.1.0\n", id="no-space-before-hash"),
        pytest.param(f"    uses:\t{USES}@{PIN_SHA} # v0.1.0 \n".replace("# v0.1.0 ", "#\tv0.1.0"), id="tab-before-version"),
        pytest.param(f"    uses: {USES}@{PIN_SHA} # v0.1.0\n    # was groovemap-music/automation@main\n", id="stray-mention-in-comment"),
        pytest.param(f"    uses: https://github.com/groovemap-music/automation/x@{PIN_SHA} # v0.1.0\n", id="url-form"),
    ],
)
def test_any_line_naming_automation_that_is_not_exactly_a_pin_is_an_error(text: str) -> None:
    with pytest.raises(verifier.PinError):
        pins_of(HEADER + text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(GOOD + "    run: echo a\\\n", "backslash", id="backslash-line-continuation"),
        pytest.param(GOOD.replace("uses:", "uses:\\x20", 1), "backslash", id="backslash-escape"),
        pytest.param(GOOD + "\rfoo\n", "bare carriage return", id="bare-cr-after-lf"),
        pytest.param(GOOD.rstrip("\n") + "\rmore\n", "bare carriage return", id="bare-cr-splits-line"),
        pytest.param("    k: v\r    uses: " + USES + f"@{FORK_SHA} # v0.1.0\n", "bare carriage return", id="cr-hides-a-bad-pin"),
        pytest.param(GOOD + "\u2028x\n", "invisible character", id="unicode-line-separator"),
        pytest.param(GOOD + "\x85x\n", "invisible character", id="next-line"),
        pytest.param(GOOD + "\x0bx\n", "invisible character", id="vertical-tab"),
        pytest.param(f'    "uses": {USES}@{PIN_SHA} # v0.1.0\n', "naming groovemap-music/automation", id="quoted-key-naming-automation"),
        pytest.param(f'    uses: "{USES}@{PIN_SHA}" # v0.1.0\n', "naming groovemap-music/automation", id="quoted-value"),
        pytest.param(f"    uses: '{USES}@{PIN_SHA}'\n", "naming groovemap-music/automation", id="single-quoted-value"),
        pytest.param(f"    {{uses: {USES}@{PIN_SHA}}}\n", "naming groovemap-music/automation", id="flow-mapping"),
        pytest.param(f"    - [{USES}@{PIN_SHA}]\n", "naming groovemap-music/automation", id="flow-sequence"),
        pytest.param(f"    x: &pin {USES}@{PIN_SHA} # v0.1.0\n", "naming groovemap-music/automation", id="anchored-definition"),
        pytest.param("    uses: *pin\n", "plain `uses: <ref>`", id="alias-use"),
        pytest.param("    uses: &pin actions/checkout@abc\n", "plain `uses: <ref>`", id="anchored-use"),
        pytest.param("    uses: !tag actions/checkout@abc\n", "plain `uses: <ref>`", id="tagged-use"),
        pytest.param('    uses: "actions/checkout@abc"\n', "plain `uses: <ref>`", id="quoted-other-action"),
        pytest.param("    uses: |\n      x\n", "plain `uses: <ref>`", id="block-scalar-use"),
        pytest.param("    uses:\n      x\n", "plain `uses: <ref>`", id="value-on-next-line"),
        pytest.param('    "uses": x/y@z\n', "plain `uses: <ref>`", id="quoted-key-other-action"),
        pytest.param("    {uses: x/y@z}\n", "plain `uses: <ref>`", id="flow-mapping-other-action"),
        pytest.param("    ? uses\n    : x/y@z\n", "complex mapping keys", id="complex-key"),
        pytest.param("\tuses: x/y@z\n", "tab indentation", id="tab-indented-uses"),
        pytest.param(GOOD + "  \tuses: x/y@z\n", "tab indentation", id="tab-after-spaces"),
        pytest.param("    run: |2\n        a\n" + GOOD, None, id="indentation-indicator-then-pin-is-still-seen"),
        pytest.param("    run: >+\n      a\n" + GOOD, None, id="keep-folded-then-pin-is-still-seen"),
    ],
)
def test_escape_cr_and_syntax_tricks_are_rejected_or_still_seen(text: str, message: str | None) -> None:
    if message is None:
        # A block scalar header cannot hide a real pin: every line is matched, whatever the YAML nesting.
        assert [pin.sha for pin in pins_of(HEADER + text)] == [PIN_SHA]
        return
    with pytest.raises(verifier.PinError, match=re.escape(message)):
        pins_of(HEADER + text)


def test_a_pin_in_crlf_files_is_still_read() -> None:
    assert [pin.sha for pin in pins_of((HEADER + GOOD).replace("\n", "\r\n"))] == [PIN_SHA]


def test_ordinary_uses_lines_pass() -> None:
    text = HEADER + "    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          x: y\n"
    assert pins_of(text) == []


def test_non_utf8_workflows_are_rejected() -> None:
    with pytest.raises(verifier.PinError, match="UTF-8"):
        verifier.parse_workflow("ci.yml", b"\xff\xfe")


def test_an_empty_workflow_directory_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(verifier.PinError, match="no workflow files"):
        verifier.collect_pins(tmp_path)


def test_a_single_pin_of_a_reusable_workflow_is_selected() -> None:
    pins = verifier.collect_pins(ROOT / ".github" / "workflows")
    assert verifier.single_pin(pins, "reusable-ci.yml").sha == PIN_SHA
    with pytest.raises(verifier.PinError, match="exactly one distinct pin"):
        verifier.single_pin(pins, "reusable-missing.yml")
    other = verifier.Pin("x.yml", 1, "reusable-ci.yml", FORK_SHA, "v0.2.0")
    with pytest.raises(verifier.PinError, match="exactly one distinct pin"):
        verifier.single_pin([*pins, other], "reusable-ci.yml")


def test_the_command_line_is_offline_by_default_and_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "ci.yml").write_text(HEADER + GOOD)
    assert verifier.main(["--workflows", str(tmp_path), "--print-sha", "reusable-ci.yml"]) == 0
    assert capsys.readouterr().out == f"{PIN_SHA}\n"
    (tmp_path / "ci.yml").write_text(HEADER + GOOD.replace("# v0.1.0", ""))
    assert verifier.main(["--workflows", str(tmp_path)]) == 1
    assert "ERROR" in capsys.readouterr().err
