"""Links written to `docs/architecture.md#<section>` before the doc was split still land on that section.

gm-database-schema-i0y7 split the 4,200-line architecture doc into `docs/architecture/<area>.md`.
`docs/architecture.md` is now the index, and every section it used to hold keeps its anchor there as
an explicit `<a id>` on the entry that links to the section's new page. The anchors below are the
ones other repositories and this repository's own contract link to; `scripts/check-repository.py`
checks every anchor a Markdown file in this repository links to.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "docs" / "architecture.md"

# Found with `rg 'architecture\.md#'` across the GrooveMap repositories on 2026-12-24, plus the
# persistence contract's `documentation` field (vendored by five other repositories).
_LINKED_ANCHORS = (
    "declared-columns-and-the-applied-version",
    "graph-schema",
    "integration-tiers",
    "keys-over-free-text",
    "master-title-search-vector",
    "postgresql-media-schema",
    "release-search-facet-and-filter-attributes",
    "release-title-search-vector",
    "reload-seen-lists",
    "the-bootstrap-fill",
    "upgrading-an-existing-database",
)


def _slug(heading: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", heading).replace("*", "")
    return "".join("-" if char == " " else char for char in text.lower() if char in " -_" or unicodedata.category(char)[0] in "LMN")


def _heading_slugs(text: str) -> set[str]:
    slugs: set[str] = set()
    seen: dict[str, int] = {}
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        heading = None if fence else re.match(r"^#{1,6} (.+?)\s*$", line)
        if heading:
            slug = _slug(heading.group(1))
            count = seen.get(slug, 0)
            seen[slug] = count + 1
            slugs.add(slug if count == 0 else f"{slug}-{count}")
    return slugs


@pytest.mark.parametrize("anchor", _LINKED_ANCHORS)
def test_old_anchor_redirects_to_the_section(anchor: str) -> None:
    entry = re.search(
        rf'<a id="{re.escape(anchor)}"></a>(?:<a id="[^"]+"></a>)*\[[^]]+\]\((architecture/[a-z0-9-]+\.md)#([^)]+)\)', INDEX.read_text()
    )
    assert entry, f"docs/architecture.md has no entry keeping #{anchor}"
    page, fragment = entry.group(1), entry.group(2)
    assert fragment in _heading_slugs((INDEX.parent / page).read_text()), f"#{anchor} points at {page}#{fragment}, which is not a heading there"


def test_every_area_page_is_listed_in_the_index() -> None:
    listed = set(re.findall(r"\]\(architecture/([a-z0-9-]+\.md)[)#]", INDEX.read_text()))
    pages = {page.name for page in (ROOT / "docs" / "architecture").glob("*.md")}
    assert pages == listed
