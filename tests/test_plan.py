"""Unit tests for the schema plan's classification and rendering. The real-engine proof is in tests/integration/test_plan.py."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest

from groovemap_schema import plan as plan_module
from groovemap_schema.plan import (
    PLAN_EXIT_DROPS,
    PlannedStatement,
    SchemaPlan,
    _statement_at,
    _would_send_probe,
    destructive_keyword,
    plan_postgres_schema,
    render_plan,
)
from groovemap_schema.postgres import _noop_probe, _schema_statements


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("DROP INDEX IF EXISTS public.idx_a", "DROP"),
        ("  drop table if exists t", "DROP"),
        ("TRUNCATE public.t", "TRUNCATE"),
        ("DELETE FROM public.t", "DELETE"),
        ("ALTER TABLE t DROP COLUMN c", "DROP"),
        ("ALTER TABLE t ADD COLUMN IF NOT EXISTS c int", None),
        ("DO $x$ BEGIN DROP VIEW v; END $x$", "DROP"),
        # A trigger dropped only to be created again loses nothing; any other drop in the block still counts.
        ("DO $x$ BEGIN DROP TRIGGER IF EXISTS t ON public.x; CREATE TRIGGER t AFTER INSERT ON public.x EXECUTE FUNCTION f(); END $x$", None),
        ("DO $x$ BEGIN CREATE TRIGGER t AFTER TRUNCATE ON public.x FOR EACH STATEMENT EXECUTE FUNCTION f(); END $x$", None),
        ("DO $x$ BEGIN DROP TRIGGER IF EXISTS t ON public.x; END $x$", "DROP"),
        ("DO $x$ BEGIN DROP TRIGGER IF EXISTS t ON x; CREATE TRIGGER t AFTER INSERT ON x EXECUTE FUNCTION f(); DROP TABLE y; END $x$", "DROP"),
        ("DO $x$ BEGIN DELETE FROM t; END $x$", "DELETE"),
        ("DO $x$ BEGIN CREATE INDEX i ON t (c); END $x$", None),
        ("DO $x$ BEGIN -- DROP is only a comment\n NULL; END $x$", None),
        # Defining a function runs nothing, whatever its body says.
        ("CREATE OR REPLACE FUNCTION f() RETURNS void AS $$ BEGIN DELETE FROM t; END $$ LANGUAGE plpgsql", None),
        ("CREATE INDEX IF NOT EXISTS i ON t (c)", None),
        ("", None),
    ],
)
def test_destructive_keyword(statement: str, expected: str | None) -> None:
    assert destructive_keyword(statement) == expected


@pytest.mark.parametrize(
    ("statement", "send_when"),
    [
        ("CREATE INDEX IF NOT EXISTS i ON public.t (c)", False),
        ("ALTER TABLE public.t ADD COLUMN IF NOT EXISTS c int", False),
        ("CREATE TABLE IF NOT EXISTS Public.T (id int)", False),
        ("CREATE SCHEMA IF NOT EXISTS graph", False),
        ("CREATE EXTENSION IF NOT EXISTS pg_trgm", False),
        ("DROP INDEX IF EXISTS public.idx_a", True),
        ("DROP TABLE IF EXISTS queue_metrics", True),
        ("DROP MATERIALIZED VIEW IF EXISTS insights.v CASCADE", True),
    ],
)
def test_probe_says_when_a_statement_is_sent(statement: str, send_when: bool) -> None:
    probe = _would_send_probe(statement)
    assert probe is not None
    assert probe[2] is send_when


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE IF EXISTS a, b",
        "DROP INDEX public.idx_a",
        "CREATE OR REPLACE FUNCTION f() RETURNS void AS $$ SELECT 1 $$ LANGUAGE sql",
        "ALTER TABLE t ADD COLUMN IF NOT EXISTS c int, DROP COLUMN d",
    ],
)
def test_statements_without_a_probe_have_none(statement: str) -> None:
    assert _would_send_probe(statement) is None


def test_the_trigram_block_is_planned_as_a_guarded_block() -> None:
    # The apply path skips the block when its index exists (gm-database-schema-zi7z), but the plan
    # must run it under its own guard: without pg_trgm the block creates nothing, so it is not listed.
    statements = dict(_schema_statements())
    block = statements["graph.genre_name_trgm index"]
    assert _noop_probe(block) is not None
    assert _would_send_probe(block) is None


@pytest.mark.asyncio
async def test_a_trigram_block_whose_guard_finds_nothing_is_not_listed() -> None:
    statements = [("graph.genre_name_trgm index", dict(_schema_statements())["graph.genre_name_trgm index"])]
    plan = await plan_postgres_schema(_cursor(), statements=statements)
    # The mock cursor runs the block without error, as the server does when pg_trgm is absent.
    assert plan.statements == []
    assert plan.already_present == 1


def test_the_plan_reads_the_statements_the_initializer_sends() -> None:
    # One list: the plan must not carry a second copy of the SQL.
    assert plan_module._schema_statements is _schema_statements


def _error(context: str | None, sqlstate: str = "25006") -> psycopg.Error:
    diag = MagicMock()
    diag.context = context
    return _FakeError(sqlstate, diag)


class _FakeError(psycopg.Error):
    def __init__(self, sqlstate: str, diag: Any) -> None:
        self._sqlstate = sqlstate
        self._diag = diag
        super().__init__("fake")

    @property
    def sqlstate(self) -> str:  # type: ignore[override]
        return self._sqlstate

    @property
    def diag(self) -> Any:  # type: ignore[override]
        return self._diag


def test_statement_at_finds_the_failing_line_and_neutralises_it() -> None:
    body = "DO $b$\nBEGIN\n    DROP INDEX IF EXISTS graph.x;\n    DROP INDEX IF EXISTS graph.y;\nEND\n$b$"
    found = _statement_at(body, _error("PL/pgSQL function inline_code_block line 3 at SQL statement"))
    assert found is not None
    assert found[0] == "DROP INDEX IF EXISTS graph.x"
    assert "NULL;\n    DROP INDEX IF EXISTS graph.y;" in found[1]


@pytest.mark.parametrize(
    ("body", "context"),
    [
        ("DO $b$ BEGIN NULL; END $b$", None),
        ("DO $b$ BEGIN NULL; END $b$", "no line here"),
        ("no dollar quote", "line 2 at SQL statement"),
        ("DO $b$\nBEGIN\n", "line 9 at SQL statement"),
        ("DO $b$\nBEGIN\nNO SEMICOLON", "line 3 at SQL statement"),
    ],
)
def test_statement_at_gives_up_when_it_cannot_place_the_failure(body: str, context: str | None) -> None:
    assert _statement_at(body, _error(context)) is None


def _cursor(*, read_only: str = "on") -> Any:
    cursor = MagicMock()
    cursor.execute = AsyncMock()
    cursor.fetchone = AsyncMock(return_value=(read_only,))
    return cursor


@pytest.mark.asyncio
async def test_planning_refuses_a_writable_transaction() -> None:
    cursor = _cursor(read_only="off")
    with pytest.raises(RuntimeError, match="read-only"):
        await plan_postgres_schema(cursor, statements=[("x", "CREATE TABLE IF NOT EXISTS t (id int)")])
    # Nothing but the check was sent.
    assert [call.args[0] for call in cursor.execute.await_args_list] == ["SHOW transaction_read_only"]


@pytest.mark.asyncio
async def test_a_probe_that_cannot_be_asked_counts_the_statement_as_sent() -> None:
    cursor = _cursor()

    async def execute(query: str, *_args: Any) -> None:
        if "to_regclass" in query:
            raise psycopg.Error("probe failed")

    cursor.execute = AsyncMock(side_effect=execute)
    plan = await plan_postgres_schema(cursor, statements=[("t table", "CREATE TABLE IF NOT EXISTS public.t (id int)")])
    assert [(item.name, item.reason) for item in plan.statements] == [("t table", "could not be probed, would be sent")]


@pytest.mark.asyncio
async def test_a_block_that_fails_for_another_reason_is_listed_but_never_a_drop() -> None:
    cursor = _cursor()
    block = "DO $b$ BEGIN DROP TRIGGER t ON missing; END $b$"

    async def execute(query: str, *_args: Any) -> None:
        if query == block:
            raise _FakeError("42P01", None)

    cursor.execute = AsyncMock(side_effect=execute)
    plan = await plan_postgres_schema(cursor, statements=[("b", block)])
    assert plan.drops == []
    assert [item.reason for item in plan.statements] == ["depends on an object an earlier statement would create"]


@pytest.mark.asyncio
async def test_a_block_with_a_write_the_plan_cannot_place_is_listed_as_a_drop_when_it_holds_one() -> None:
    cursor = _cursor()
    block = "DO $b$ BEGIN DROP VIEW v; END $b$"

    async def execute(query: str, *_args: Any) -> None:
        if query == block:
            raise _FakeError("25006", None)

    cursor.execute = AsyncMock(side_effect=execute)
    plan = await plan_postgres_schema(cursor, statements=[("b", block)])
    assert [item.destructive for item in plan.drops] == ["DROP"]


@pytest.mark.asyncio
async def test_a_block_of_endless_no_ops_is_listed_not_looped_on() -> None:
    cursor = _cursor()
    block = "DO $b$\nBEGIN\nLOCK TABLE t IN ACCESS SHARE MODE;\nEND\n$b$"

    async def execute(query: str, *_args: Any) -> None:
        if query.startswith("DO"):
            # A server that keeps stopping on the same line, even after it was replaced.
            raise _FakeError("25006", MagicMock(context="line 3 at SQL statement"))

    cursor.execute = AsyncMock(side_effect=execute)
    plan = await plan_postgres_schema(cursor, statements=[("b", block)])
    assert [item.name for item in plan.statements] == ["b"]


def test_render_lists_each_statement_marks_drops_and_summarises() -> None:
    plan = SchemaPlan(
        statements=[
            PlannedStatement("idx a", "DROP INDEX IF EXISTS public.idx_a", destructive="DROP", reason="present, would be dropped"),
            PlannedStatement("t table", "CREATE TABLE IF NOT EXISTS t (id int)", reason="missing, would be created"),
            PlannedStatement("queue_metrics table retired", "DROP TABLE IF EXISTS queue_metrics", destructive="DROP", blocked=True),
        ],
        total=10,
        already_present=5,
        redeclared=2,
    )
    out = render_plan(plan, database="groovemap")
    assert "[!! DROP] idx a" in out
    assert "[   add] t table" in out
    assert "[BLOCKED] queue_metrics table retired" in out
    assert "POSTGRES_ALLOW_RETIRED_DROP=true" in out
    assert "3 statement(s) would be sent: 1 drop(s), 1 blocked, 1 other; 5 already present; 2 re-declaration(s)" in out
    assert f"exit status {PLAN_EXIT_DROPS}" in out


def test_render_of_an_empty_plan_says_nothing_would_be_sent() -> None:
    out = render_plan(SchemaPlan(total=4, already_present=4), database="groovemap")
    assert "0 statement(s) would be sent: 0 drop(s)" in out
    assert "exit status" not in out


def test_render_shortens_a_long_statement_to_one_line() -> None:
    long_statement = "CREATE TABLE IF NOT EXISTS t (\n" + ", ".join(f"c{n} int" for n in range(60)) + ")"
    out = render_plan(SchemaPlan(statements=[PlannedStatement("t", long_statement)]), database="d")
    assert "…" in out
    assert all(len(line) < 140 for line in out.splitlines() if line.startswith("        "))


def _block_cursor(block: str, stopped_line: int, *, exists: bool) -> Any:
    """A cursor whose server stops the block once on `stopped_line`, then lets the neutralised block through."""
    cursor = _cursor()
    probe_answer = [(exists,)]

    async def execute(query: str, *_args: Any) -> None:
        if query == block:
            raise _FakeError("25006", MagicMock(context=f"PL/pgSQL function inline_code_block line {stopped_line} at SQL statement"))
        cursor.fetchone = AsyncMock(return_value=probe_answer[0] if "to_regclass" in query else ("on",))

    cursor.execute = AsyncMock(side_effect=execute)
    return cursor


@pytest.mark.asyncio
async def test_a_lock_in_a_block_is_not_a_change_and_the_block_then_runs() -> None:
    block = "DO $b$\nBEGIN\nLOCK TABLE public.t IN SHARE MODE;\nEND\n$b$"
    cursor = _block_cursor(block, 3, exists=True)
    plan = await plan_postgres_schema(cursor, statements=[("b", block)])
    assert plan.statements == []
    assert plan.already_present == 1


@pytest.mark.asyncio
async def test_a_drop_in_a_block_of_an_absent_object_is_a_no_op() -> None:
    block = "DO $b$\nBEGIN\nDROP INDEX IF EXISTS graph.x;\nEND\n$b$"
    plan = await plan_postgres_schema(_block_cursor(block, 3, exists=False), statements=[("b", block)])
    assert plan.statements == []


@pytest.mark.asyncio
async def test_a_drop_in_a_block_of_a_present_object_is_listed_with_the_statement() -> None:
    block = "DO $b$\nBEGIN\nDROP INDEX IF EXISTS graph.x;\nEND\n$b$"
    plan = await plan_postgres_schema(_block_cursor(block, 3, exists=True), statements=[("b", block)])
    assert [item.destructive for item in plan.drops] == ["DROP"]
    assert "first at: DROP INDEX IF EXISTS graph.x" in plan.statements[0].reason


@pytest.mark.asyncio
async def test_preprovisioned_mode_leaves_the_extension_statements_out() -> None:
    plan = await plan_postgres_schema(_cursor(), preprovisioned=True, statements=[("pg_trgm extension", "CREATE EXTENSION IF NOT EXISTS pg_trgm")])
    assert plan.total == 0


# ── The plan does not report as drift what a listed statement repairs (gm-database-schema-ri3i) ──


def test_a_missing_index_a_listed_statement_builds_is_not_drift_but_a_wrong_one_is() -> None:
    from groovemap_schema.declared_columns import Drift
    from groovemap_schema.plan import _repaired_by_text, _statements_text

    text = _statements_text([PlannedStatement("idx", "CREATE INDEX IF NOT EXISTS idx_artists_updated_at ON artists (updated_at)")])
    assert _repaired_by_text(Drift("public.artists", None, "index idx_artists_updated_at is missing (or invalid)"), text)
    assert not _repaired_by_text(Drift("public.artists", None, "index idx_other is missing (or invalid)"), text)
    assert not _repaired_by_text(Drift("public.artists", None, "index idx_artists_updated_at is artists USING btree (x), declared y"), text)


def test_a_missing_key_is_repaired_only_by_a_statement_that_adds_a_key_to_that_table() -> None:
    from groovemap_schema.declared_columns import Drift
    from groovemap_schema.plan import _repaired_by_text, _statements_text

    drift = Drift("graph.issued_on", None, "key PRIMARY KEY (release_id) is missing")
    adds = _statements_text([PlannedStatement("pk", "ALTER TABLE graph.issued_on ADD PRIMARY KEY (release_id)")])
    creates = _statements_text([PlannedStatement("t", "CREATE TABLE IF NOT EXISTS graph.issued_on (release_id BIGINT PRIMARY KEY)")])
    elsewhere = _statements_text([PlannedStatement("pk", "ALTER TABLE graph.other ADD PRIMARY KEY (id)")])
    assert _repaired_by_text(drift, adds)
    assert not _repaired_by_text(drift, creates)
    assert not _repaired_by_text(drift, elsewhere)
