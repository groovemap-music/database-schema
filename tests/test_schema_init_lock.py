"""Unit tests for the session advisory lock that keeps two schema initializers from racing.

Three initializers started together against one empty database all exited 1, with 230-254
failed statements each (`pg_type_typname_nsp_index`, `pg_class_relname_nsp_index`, `tuple
concurrently updated`). The apply now holds one advisory lock for its whole run. These tests pin
the order (lock first, release last), the contended wait, and the fail-closed paths;
`tests/integration/test_concurrent_initializers.py` proves the race itself on a real server.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest

from groovemap_schema import postgres
from groovemap_schema.postgres import (
    _APPLY_LOCK_QUERY,
    _APPLY_TRY_LOCK_QUERY,
    _APPLY_UNLOCK_QUERY,
    _LOCK_NOT_AVAILABLE_SQLSTATE,
    SCHEMA_INIT_APPLY_LOCK_KEY,
    _schema_statements,
    create_postgres_schema,
)
from tests.declared_catalog import matching_fetchall


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


_SCHEMA_STATEMENTS = {str(statement) for _name, statement in _schema_statements()}
_SET_LOCK_TIMEOUT = "SELECT set_config('lock_timeout', %s, false)"


class _LockTimeout(Exception):
    sqlstate = _LOCK_NOT_AVAILABLE_SQLSTATE


class _FakeCursor:
    """Records every query; answers the lock queries as configured, every probe with False, and the catalog as declared."""

    def __init__(self, *, lock_free: bool = True, wait_error: Exception | None = None, unlock_held: bool = True) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._lock_free = lock_free
        self._wait_error = wait_error
        self._unlock_held = unlock_held
        self._last = ""

    async def execute(self, query: Any, params: Any = None) -> None:
        text = str(query)
        self.queries.append((text, params))
        self._last = text
        if text == _APPLY_LOCK_QUERY and self._wait_error is not None:
            raise self._wait_error

    async def fetchone(self) -> tuple[Any, ...]:
        if self._last == _APPLY_TRY_LOCK_QUERY:
            return (self._lock_free,)
        if self._last == _APPLY_UNLOCK_QUERY:
            return (self._unlock_held,)
        return (False,)

    async def fetchall(self) -> list[Any]:
        return matching_fetchall(self._last)

    def texts(self) -> list[str]:
        return [text for text, _params in self.queries]

    def first_schema_statement(self) -> int:
        return next(i for i, text in enumerate(self.texts()) if text in _SCHEMA_STATEMENTS)

    def last_schema_statement(self) -> int:
        texts = self.texts()
        return max(i for i, text in enumerate(texts) if text in _SCHEMA_STATEMENTS)


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    async def set_autocommit(self, _value: bool) -> None:
        return None

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[_FakeCursor]:
        yield self._cursor


class _FakePool:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._connection = _FakeConnection(cursor)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[_FakeConnection]:
        yield self._connection


@pytest.mark.asyncio
async def test_the_lock_is_taken_before_any_statement_and_released_after_the_last() -> None:
    cursor = _FakeCursor()

    failures = await create_postgres_schema(_FakePool(cursor))

    assert failures == 0
    texts = cursor.texts()
    assert texts[0] == _APPLY_TRY_LOCK_QUERY
    assert cursor.queries[0][1] == (SCHEMA_INIT_APPLY_LOCK_KEY,)
    assert texts[-1] == _APPLY_UNLOCK_QUERY
    assert cursor.queries[-1][1] == (SCHEMA_INIT_APPLY_LOCK_KEY,)
    # A lone initializer never waits: no blocking lock call at all.
    assert _APPLY_LOCK_QUERY not in texts
    # The retired-table row counts decide what to drop, so they run under the lock too.
    assert texts.index("SELECT to_regclass(%s) IS NOT NULL") > 0
    # The session lock_timeout is reset before the lock is released, and both after the last statement.
    assert cursor.last_schema_statement() < texts.index("RESET lock_timeout") < len(texts) - 1


@pytest.mark.asyncio
async def test_a_second_initializer_waits_for_the_first_then_applies_under_the_statement_timeout() -> None:
    cursor = _FakeCursor(lock_free=False)

    failures = await create_postgres_schema(_FakePool(cursor), lock_timeout_ms=2000, apply_lock_wait_ms=90_000)

    assert failures == 0
    texts = cursor.texts()
    assert texts[:3] == [_APPLY_TRY_LOCK_QUERY, _SET_LOCK_TIMEOUT, _APPLY_LOCK_QUERY]
    # The wait for the other initializer has its own, longer bound...
    assert cursor.queries[1][1] == ("90000ms",)
    # ...and the statements still run under the short per-statement lock_timeout, set after the wait.
    statement_timeout = texts.index(_SET_LOCK_TIMEOUT, 2)
    assert cursor.queries[statement_timeout][1] == ("2000ms",)
    assert statement_timeout < cursor.first_schema_statement()
    assert texts[-1] == _APPLY_UNLOCK_QUERY


@pytest.mark.asyncio
async def test_an_initializer_that_cannot_get_the_lock_in_time_applies_nothing_and_fails() -> None:
    cursor = _FakeCursor(lock_free=False, wait_error=_LockTimeout("canceling statement due to lock timeout"))

    failures = await create_postgres_schema(_FakePool(cursor), apply_lock_wait_ms=1000)

    assert failures == len(list(_schema_statements())) + 2  # plus the drift check and the version record
    texts = cursor.texts()
    assert not any(text in _SCHEMA_STATEMENTS for text in texts)
    # It never held the lock, so it does not release it, but it does not leave the wait timeout behind.
    assert _APPLY_UNLOCK_QUERY not in texts
    assert texts[-1] == "RESET lock_timeout"


@pytest.mark.asyncio
async def test_a_zero_wait_never_becomes_an_unbounded_lock_timeout() -> None:
    """PostgreSQL reads lock_timeout 0 as "wait forever"; a zero wait must stay bounded."""
    cursor = _FakeCursor(lock_free=False, wait_error=_LockTimeout("canceling statement due to lock timeout"))

    await create_postgres_schema(_FakePool(cursor), apply_lock_wait_ms=0)

    assert cursor.queries[1] == (_SET_LOCK_TIMEOUT, ("1ms",))


@pytest.mark.asyncio
async def test_an_error_taking_the_lock_applies_nothing_and_fails() -> None:
    class _Broken(_FakeCursor):
        async def execute(self, query: Any, params: Any = None) -> None:
            await super().execute(query, params)
            if str(query) == _APPLY_TRY_LOCK_QUERY:
                raise ConnectionError("server closed the connection")

    cursor = _Broken()

    failures = await create_postgres_schema(_FakePool(cursor))

    assert failures == len(list(_schema_statements())) + 2  # plus the drift check and the version record
    assert not any(text in _SCHEMA_STATEMENTS for text in cursor.texts())


@pytest.mark.asyncio
async def test_the_lock_is_released_even_when_the_apply_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _FakeCursor()

    async def boom(*_args: Any, **_kwargs: Any) -> tuple[int, int]:
        raise RuntimeError("cancelled mid-apply")

    monkeypatch.setattr(postgres, "_execute_schema_statements_bounded", boom)

    with pytest.raises(RuntimeError, match="cancelled mid-apply"):
        await create_postgres_schema(_FakePool(cursor))

    texts = cursor.texts()
    assert texts[-2:] == ["RESET lock_timeout", _APPLY_UNLOCK_QUERY]


@pytest.mark.asyncio
async def test_a_lock_not_held_at_release_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    cursor = _FakeCursor(unlock_held=False)

    assert await create_postgres_schema(_FakePool(cursor)) == 0

    assert "schema-init lock was not held at release" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_release_is_logged_and_does_not_fail_the_init(caplog: pytest.LogCaptureFixture) -> None:
    class _ReleaseFails(_FakeCursor):
        async def execute(self, query: Any, params: Any = None) -> None:
            await super().execute(query, params)
            if str(query) == _APPLY_UNLOCK_QUERY:
                raise ConnectionError("gone")

    assert await create_postgres_schema(_FakePool(_ReleaseFails())) == 0
    assert "could not release the schema-init lock" in caplog.text


def test_the_lock_key_is_hashed_server_side_from_one_stable_name() -> None:
    """Every initializer version must contend on the same key, so the key is a fixed name."""
    assert SCHEMA_INIT_APPLY_LOCK_KEY == "groovemap:schema-init"
    for query in (_APPLY_TRY_LOCK_QUERY, _APPLY_LOCK_QUERY, _APPLY_UNLOCK_QUERY):
        assert "pg_catalog.hashtextextended(%s, 0)" in query
    # Session-scoped, not transaction-scoped: the apply runs in autocommit, one transaction per statement.
    assert "xact" not in _APPLY_LOCK_QUERY
