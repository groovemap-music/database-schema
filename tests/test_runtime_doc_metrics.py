"""The metric names docs/runtime-configuration.md lists are the ones the code registers.

The doc's Metrics table is the operator's inventory for dashboards and alerts. This pins it to
the instruments the runtime library and the initializer actually create, with no name repeated.
Nothing here touches a database or the network: instruments are built against a recording
meter, so no OpenTelemetry provider is installed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

from common import runtime_metrics
from common import telemetry as runtime_telemetry

from groovemap_schema import initializer


DOC = Path(__file__).resolve().parents[1] / "docs" / "runtime-configuration.md"

# schema-init never opens a RabbitMQ connection, so the runtime's messaging instruments are
# registered by the library but never emitted by this service, and the doc does not list them.
NOT_EMITTED_PREFIXES = ("messaging.",)


class _RecordingMeter:
    """A meter that remembers the name of every instrument created from it."""

    def __init__(self) -> None:
        self.names: list[str] = []

    def __getattr__(self, method: str) -> Any:
        if not method.startswith("create_"):
            raise AttributeError(method)

        def create(name: str, *_args: Any, **_kwargs: Any) -> object:
            self.names.append(name)
            return object()

        return create


def _section(text: str, heading: str) -> str:
    match = re.search(rf"^###? {re.escape(heading)}\n(.*?)(?=^#{{1,3}} |\Z)", text, re.DOTALL | re.MULTILINE)
    assert match, f"{heading!r} section not found in {DOC.name}"
    return match.group(1)


def _documented_names() -> list[str]:
    """Every metric name in the first column of the Metrics table, in document order."""
    names: list[str] = []
    for line in _section(DOC.read_text(), "Metrics").splitlines():
        if line.startswith("|") and not line.startswith(("| Metric", "| ---")):
            first_cell = line.split("|")[1]
            names.extend(re.findall(r"`([^`]+)`", first_cell))
    return names


def _registered_names() -> list[str]:
    runtime_meter = _RecordingMeter()
    with patch.object(runtime_metrics, "get_meter", return_value=runtime_meter):
        runtime_metrics._build_instruments()

    init_meter = _RecordingMeter()
    with (
        patch.object(initializer, "_METER", init_meter),
        patch.object(initializer, "_schema_init_duration", None),
    ):
        initializer._duration_histogram()

    # The process view is installed by setup_telemetry from this config, as `process.*` and `cpython.gc.*`.
    process_view = {re.sub(r"^(process|cpython\.gc)\..*", r"\1.*", key) for key in runtime_telemetry.RUNTIME_METRICS_CONFIG}
    names = [*init_meter.names, *runtime_meter.names, runtime_telemetry.EVENT_LOOP_LAG, *process_view]
    return [name for name in names if not name.startswith(NOT_EMITTED_PREFIXES)]


def test_documented_metrics_have_no_duplicates() -> None:
    names = _documented_names()
    assert len(names) == len(set(names)), f"repeated in the Metrics table: {sorted({n for n in names if names.count(n) > 1})}"


def test_documented_metrics_are_the_registered_metrics() -> None:
    documented = set(_documented_names())
    registered = set(_registered_names())
    assert documented == registered, f"only documented: {sorted(documented - registered)}; only registered: {sorted(registered - documented)}"


def test_each_metric_is_named_once_in_the_bucket_sentence() -> None:
    """The sentence naming the seconds-scale histograms must not repeat a name."""
    text = DOC.read_text()
    start = text.index("use the runtime's seconds-scale bucket boundaries")
    sentence = text[text.rindex("\n\n", 0, start) :][: start - text.rindex("\n\n", 0, start)]
    names = re.findall(r"`([^`]+)`", sentence)
    assert names, "bucket sentence names no metric"
    assert len(names) == len(set(names)), f"repeated in the bucket sentence: {names}"
    assert set(names) <= set(_registered_names())
