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
