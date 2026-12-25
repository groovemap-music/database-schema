"""The package classifier and the README must make the same stability claim."""

import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).parent.parent
STABLE = "Development Status :: 5 - Production/Stable"


def _classifiers() -> list[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return [c for c in project["project"]["classifiers"] if c.startswith("Development Status")]


def test_classifier_declares_stable() -> None:
    assert _classifiers() == [STABLE]


def test_readme_states_contract_v1_is_stable() -> None:
    readme = " ".join((ROOT / "README.md").read_text().split())

    assert re.search(r"Contract v1 is stable", readme)
    assert "compatibility promise" in readme
    assert not re.search(r"\b(alpha|beta|experimental|unstable)\b", readme, re.IGNORECASE)
