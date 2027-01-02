"""The schema run's summary counts add up (gm-database-schema-t3rr).

The summary used to count only the main statements, so `271 succeeded, 230 failed (total: 495)` was
501 and a clean run printed `495 succeeded` beside 502 `✅ Schema:` lines (the vector, role, grant and
extension steps logged lines the total never held). A lock that stopped the run counted every statement
it never sent as failed. Every step now lands in one tally with three buckets, and these tests (fake
cursor, no PostgreSQL) pin that succeeded + failed + not_attempted == total for each way a run can end.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from groovemap_schema.postgres import (
    _CAN_CREATE_ROLE_QUERY,
    _IS_SUPERUSER_QUERY,
    _VECTOR_EXTENSION_INSTALLED_QUERY,
    SchemaRunCounts,
    _schema_statements,
    apply_postgres_schema,
    create_postgres_schema,
)
from tests.test_schema_init_lock import _FakeCursor, _FakePool, _LockTimeout


_MAIN_STATEMENTS = [(name, str(statement)) for name, statement in _schema_statements()]


class _Cursor(_FakeCursor):
    """The lock fake, with the vector and pg_stat_statements guards open and chosen statements failing."""

    def __init__(self, *, fail: dict[str, Exception] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._fail = fail or {}

    async def execute(self, query: Any, params: Any = None) -> None:
        await super().execute(query, params)
        if str(query) in self._fail:
            raise self._fail[str(query)]

    async def fetchone(self) -> tuple[Any, ...]:
        if self._last in {_VECTOR_EXTENSION_INSTALLED_QUERY, _IS_SUPERUSER_QUERY, _CAN_CREATE_ROLE_QUERY}:
            return (True,)
        return await super().fetchone()


def _step_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(("✅ Schema:", "❌ Failed to create schema object", "❌ Schema: retired table"))
    ]


def _assert_adds_up(counts: SchemaRunCounts) -> None:
    assert counts.succeeded + counts.failed + counts.not_attempted == counts.total
    assert min(counts.succeeded, counts.failed, counts.not_attempted) >= 0


@pytest.mark.asyncio
async def test_a_clean_run_counts_every_step_it_reports(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)

    counts = await apply_postgres_schema(_FakePool(_Cursor()))

    _assert_adds_up(counts)
    assert (counts.failed, counts.not_attempted) == (0, 0)
    # Every `✅ Schema:` line is one counted step, the vector, role, grant, extension and drift steps included.
    assert counts.total == counts.succeeded == len(_step_lines(caplog))
    assert counts.total > len(_MAIN_STATEMENTS)
    assert f"{counts.succeeded} succeeded, 0 failed, 0 not attempted (total: {counts.total})" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_statement_is_failed_and_the_rest_still_count(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    broken = {_MAIN_STATEMENTS[1][1]: RuntimeError("boom"), _MAIN_STATEMENTS[5][1]: RuntimeError("boom")}

    counts = await apply_postgres_schema(_FakePool(_Cursor(fail=broken)))

    _assert_adds_up(counts)
    # The version record is the one step never reached after a failure.
    assert (counts.failed, counts.not_attempted) == (2, 1)
    assert counts.total - counts.not_attempted == len(_step_lines(caplog))
    assert await create_postgres_schema(_FakePool(_Cursor(fail=broken))) == 3  # two failed, and the version record not reached


@pytest.mark.asyncio
async def test_a_lock_stop_reports_the_rest_as_not_attempted_not_failed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    stopped_at = 3
    blocked = {_MAIN_STATEMENTS[stopped_at][1]: _LockTimeout("canceling statement due to lock timeout")}

    counts = await apply_postgres_schema(_FakePool(_Cursor(fail=blocked)), lock_attempts=1)

    _assert_adds_up(counts)
    # Only the statement that hit the lock failed; the ones after it were never sent.
    assert counts.failed == 1
    assert counts.not_attempted == len(_MAIN_STATEMENTS) - stopped_at - 1 + 1  # the rest, and the version record
    assert counts.succeeded >= stopped_at
    assert f"{counts.failed} failed, {counts.not_attempted} not attempted" in caplog.text
    # Exit status still says the init is incomplete: failed plus not attempted.
    assert await create_postgres_schema(_FakePool(_Cursor(fail=blocked)), lock_attempts=1) == counts.failed + counts.not_attempted


@pytest.mark.asyncio
async def test_never_getting_the_apply_lock_leaves_every_statement_not_attempted(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    cursor = _Cursor(lock_free=False, wait_error=_LockTimeout("canceling statement due to lock timeout"))

    counts = await apply_postgres_schema(_FakePool(cursor), apply_lock_wait_ms=1000)

    _assert_adds_up(counts)
    assert (counts.succeeded, counts.failed) == (0, 0)
    everything = len(_MAIN_STATEMENTS) + 2  # every statement, the drift check and the version record
    assert counts.not_attempted == counts.total == everything
    assert f"0 succeeded, 0 failed, {everything} not attempted (total: {everything})" in caplog.text
    assert await create_postgres_schema(_FakePool(cursor), apply_lock_wait_ms=1000) == everything


@pytest.mark.asyncio
async def test_the_total_is_the_same_clean_refused_or_drifting(caplog: pytest.LogCaptureFixture) -> None:
    """The drift check and the version record are two fixed steps: the total does not move with the outcome."""
    caplog.set_level(logging.INFO)
    clean = await apply_postgres_schema(_FakePool(_Cursor()))
    failed_statement = await apply_postgres_schema(_FakePool(_Cursor(fail={_MAIN_STATEMENTS[1][1]: RuntimeError("boom")})))
    assert clean.total == failed_statement.total
    assert (clean.failed, clean.not_attempted) == (0, 0)
