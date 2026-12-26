"""Tests for the retired metrics-history tables (ADR 0018)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from groovemap_schema.postgres import _guard_retired_table_drops, _schema_statements


RETIRED_TABLES = ["queue_metrics", "service_health_metrics"]


def test_retired_tables_are_dropped_idempotently() -> None:
    """Each retired table has one DROP TABLE IF EXISTS step."""
    statements = dict(_schema_statements())
    for table in RETIRED_TABLES:
        assert statements[f"{table} table retired"] == f"DROP TABLE IF EXISTS {table}"


@pytest.mark.parametrize("table", RETIRED_TABLES)
def test_retired_tables_are_never_created(table: str) -> None:
    """No statement creates a retired table or an index on it."""
    for _name, statement in _schema_statements():
        text = str(statement)
        assert f"CREATE TABLE IF NOT EXISTS {table}" not in text
        assert not (text.lstrip().startswith("CREATE") and f"ON {table} " in text)


def _guard_cursor(rows: dict[str, int | None]) -> Any:
    """A cursor fake: `rows[table]` is its row count, or None when the table is absent."""
    cursor = AsyncMock()
    state: dict[str, Any] = {"table": None, "kind": None}

    async def execute(statement: str, params: Any = None) -> None:
        if "to_regclass" in statement:
            state["table"] = params[0].removeprefix("public.")
            state["kind"] = "exists"
        else:
            state["table"] = statement.rsplit(".", 1)[1]
            state["kind"] = "count"

    async def fetchone() -> tuple[Any, ...]:
        count = rows[state["table"]]
        return (count is not None,) if state["kind"] == "exists" else (count,)

    cursor.execute = AsyncMock(side_effect=execute)
    cursor.fetchone = AsyncMock(side_effect=fetchone)
    return cursor


@pytest.mark.asyncio
async def test_a_non_empty_retired_table_is_not_dropped_by_default(caplog: pytest.LogCaptureFixture) -> None:
    """The drop of a retired table holding rows is withheld and counted as a failure."""
    cursor = _guard_cursor({"queue_metrics": 500, "service_health_metrics": 300})
    statements = list(_schema_statements())

    with caplog.at_level("ERROR"):
        kept, refused = await _guard_retired_table_drops(cursor, statements, allow_retired_drop=False)

    names = [name for name, _statement in kept]
    assert refused == 2
    assert "queue_metrics table retired" not in names
    assert "service_health_metrics table retired" not in names
    assert "500 row(s)" in caplog.text
    assert "300 row(s)" in caplog.text


@pytest.mark.asyncio
async def test_the_setting_allows_the_drop_and_logs_the_row_count(caplog: pytest.LogCaptureFixture) -> None:
    """With the setting on, the drop stays and the rows it deletes are logged as a warning."""
    cursor = _guard_cursor({"queue_metrics": 500, "service_health_metrics": 0})
    statements = list(_schema_statements())

    with caplog.at_level("WARNING"):
        kept, refused = await _guard_retired_table_drops(cursor, statements, allow_retired_drop=True)

    assert refused == 0
    assert kept == statements
    assert "500 row(s)" in caplog.text


@pytest.mark.asyncio
async def test_empty_and_absent_retired_tables_drop_as_before() -> None:
    cursor = _guard_cursor({"queue_metrics": 0, "service_health_metrics": None})
    statements = list(_schema_statements())

    kept, refused = await _guard_retired_table_drops(cursor, statements, allow_retired_drop=False)

    assert refused == 0
    assert kept == statements
