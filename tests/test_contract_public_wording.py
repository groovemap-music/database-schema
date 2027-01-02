"""The published persistence contract names no private ticket id and no private host."""

import json
import re
from pathlib import Path


CONTRACT = Path(__file__).resolve().parents[1] / "contracts" / "persistence" / "v1" / "compatibility.json"

# Private tracker ids look like gm-<repo>-<id> (optionally with a .n suffix); "lux" is a private host.
TICKET_ID = re.compile(r"\bgm-[a-z0-9]+(?:-[a-z0-9]+)*-[a-z0-9]{3,4}(?:\.\d+)?\b")
PRIVATE_HOST = re.compile(r"\blux\b", re.IGNORECASE)


def _strings(node: object, path: str = "$"):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key, f"{path}.<key>")
            yield from _strings(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")


def test_contract_has_no_private_ticket_ids_or_hosts() -> None:
    contract = json.loads(CONTRACT.read_text())
    offenders = [
        (path, match.group(0)) for path, text in _strings(contract) for pattern in (TICKET_ID, PRIVATE_HOST) for match in pattern.finditer(text)
    ]
    assert not offenders, f"private identifiers in the published contract: {offenders}"


def test_pattern_catches_known_ids() -> None:
    for sample in ("gm-catalog-api-gz4r", "gm-database-schema-9dcd", "gm-catalog-api-l7ek.3", "gm-database-schema-gkt.1"):
        assert TICKET_ID.search(f"see {sample}.")


ROOT = Path(__file__).resolve().parents[1]

# The public tree: the shipped package, the README and changelog, and the reference pages. The dated
# research under docs/spikes, docs/audits and docs/design is a record of past work, and its file
# names carry tracker ids, so it is not scanned; neither are tests, which are not shipped.
_PUBLIC_FILES = sorted(
    [
        *ROOT.joinpath("src").rglob("*.py"),
        ROOT / "README.md",
        ROOT / "CHANGELOG.md",
        *ROOT.joinpath("docs").glob("*.md"),
        *ROOT.joinpath("docs", "architecture").glob("*.md"),
    ]
)

# An id that is part of a path, a link target or an anchor (`docs/spikes/gm-...md`) names a file, not a ticket.
_TICKET_OUTSIDE_PATHS = re.compile(r"(?<![/#\w-])" + TICKET_ID.pattern)


def test_public_tree_names_no_private_ticket_id_or_host() -> None:
    assert _PUBLIC_FILES
    offenders = []
    for file in _PUBLIC_FILES:
        for number, line in enumerate(file.read_text().splitlines(), 1):
            if _TICKET_OUTSIDE_PATHS.search(line) or PRIVATE_HOST.search(line):
                offenders.append(f"{file.relative_to(ROOT)}:{number}")
    assert not offenders, f"private identifiers in the public tree: {offenders}"


def test_the_lock_error_points_at_a_page_and_heading_that_exist() -> None:
    source = (ROOT / "src" / "groovemap_schema" / "pg" / "execute.py").read_text()
    match = re.search(r"see (docs/[\w/.-]+\.md), '([^']+)'", source)
    assert match, "the lock error no longer names a doc page"
    page = ROOT / match.group(1)
    assert page.is_file(), f"{match.group(1)} does not exist"
    assert f"\n## {match.group(2)}\n" in page.read_text()
