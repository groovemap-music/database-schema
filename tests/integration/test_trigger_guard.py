"""The capture-trigger guards replace a trigger whose definition changed, though the count did not (F12).

Scratch tables and stub functions in a throwaway database, so it needs only plain PostgreSQL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql

from groovemap_schema import initializer
from groovemap_schema.postgres import _ledger_capture_triggers, _search_triggers, _SearchSideTable


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_LEDGER = _ledger_capture_triggers("public.scratch_items", "capture_new")[1]
_SIDE = _SearchSideTable(source="scratch_docs", name="scratch_side", key="doc_id", index="idx_scratch", columns=(), partial=(("extra", ()),))
_SEARCH = _search_triggers(_SIDE)[1]
_STUBS = (
    "capture_old",
    "capture_new",
    "identity_ledger_capture_rebuild",
    *(f"scratch_side_capture_{event}" for event in ("inserted", "updated", "deleted", "truncated", "extra_updated")),
)


def _params(dbname: str) -> dict[str, object]:
    return {**initializer._postgres_connection_params(), "dbname": dbname}


@pytest_asyncio.fixture
async def connection() -> AsyncIterator[psycopg.AsyncConnection]:
    dbname = f"trigger_guard_{uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    try:
        async with await psycopg.AsyncConnection.connect(**_params(dbname), autocommit=True) as connection:
            await connection.execute("CREATE TABLE public.scratch_items (id int, kind text)")
            await connection.execute("CREATE TABLE public.scratch_docs (data_id text, data jsonb, extra text)")
            for stub in _STUBS:
                await connection.execute(f"CREATE FUNCTION public.{stub}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$")
            yield connection
    finally:
        async with await psycopg.AsyncConnection.connect(**_params("postgres"), autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))


async def _run(connection: psycopg.AsyncConnection, statement: str) -> list[str]:
    """Run STATEMENT and return the replacement reports it raised (not the DROP IF EXISTS skips)."""
    notices: list[str] = []
    connection.add_notice_handler(
        lambda diagnostic: notices.append(diagnostic.message_primary or "") if "replaced" in (diagnostic.message_primary or "") else None
    )
    await connection.execute(statement)
    return notices


async def _triggers(connection: psycopg.AsyncConnection, table: str) -> dict[str, tuple[int, str, str | None]]:
    cursor = await connection.execute(
        "SELECT tgname, oid::int, pg_get_triggerdef(oid), obj_description(oid, 'pg_trigger') FROM pg_trigger "
        "WHERE tgrelid = %s::regclass AND NOT tgisinternal",
        (table,),
    )
    return {name: (oid, definition, comment) for name, oid, definition, comment in await cursor.fetchall()}


async def test_a_changed_definition_with_the_same_count_is_replaced_and_a_rerun_is_a_no_op(connection: psycopg.AsyncConnection) -> None:
    table = "public.scratch_items"
    notices = await _run(connection, _LEDGER)
    assert len(notices) == 1
    first = await _triggers(connection, table)
    assert sorted(first) == [f"identity_ledger_capture_{operation}" for operation in ("delete", "insert", "truncate", "update")]
    assert all(comment and comment.startswith("gm-trigger:") for _oid, _definition, comment in first.values())
    assert "capture_new" in first["identity_ledger_capture_insert"][1]

    # An older release's insert trigger: same name, same count, another function.
    await connection.execute("DROP TRIGGER identity_ledger_capture_insert ON public.scratch_items")
    await connection.execute(
        f"CREATE TRIGGER identity_ledger_capture_insert AFTER INSERT ON {table} REFERENCING NEW TABLE AS new_rows "
        "FOR EACH STATEMENT EXECUTE FUNCTION public.capture_old()"
    )
    stale = await _triggers(connection, table)
    assert len(stale) == len(first)
    assert "capture_old" in stale["identity_ledger_capture_insert"][1]

    notices = await _run(connection, _LEDGER)
    assert notices == [f"{table} capture triggers replaced: {{identity_ledger_capture_insert}}"]
    fixed = await _triggers(connection, table)
    assert "capture_new" in fixed["identity_ledger_capture_insert"][1]
    # Only the one that differed was touched.
    for name in ("delete", "truncate", "update"):
        assert fixed[f"identity_ledger_capture_{name}"] == first[f"identity_ledger_capture_{name}"]

    assert await _run(connection, _LEDGER) == []
    assert await _triggers(connection, table) == fixed


async def test_a_database_without_markers_is_replaced_once_then_left_alone(connection: psycopg.AsyncConnection) -> None:
    table = "public.scratch_items"
    await _run(connection, _LEDGER)
    for name in ("delete", "insert", "truncate", "update"):
        await connection.execute(f"COMMENT ON TRIGGER identity_ledger_capture_{name} ON {table} IS NULL")
    assert len(await _run(connection, _LEDGER)) == 1
    assert await _run(connection, _LEDGER) == []


async def test_the_search_guard_replaces_a_changed_trigger_and_a_rerun_is_a_no_op(connection: psycopg.AsyncConnection) -> None:
    table = "public.scratch_docs"
    await _run(connection, _SEARCH)
    first = await _triggers(connection, table)
    assert sorted(first) == sorted(f"scratch_side_capture_{name}" for name in ("insert", "update", "delete", "truncate", "update_extra"))

    await connection.execute("DROP TRIGGER scratch_side_capture_update_extra ON public.scratch_docs")
    await connection.execute(
        "CREATE TRIGGER scratch_side_capture_update_extra AFTER UPDATE OF extra ON public.scratch_docs "
        "FOR EACH ROW EXECUTE FUNCTION public.capture_old()"
    )
    notices = await _run(connection, _SEARCH)
    assert notices == [f"{table} capture triggers replaced: {{scratch_side_capture_update_extra}}"]
    fixed = await _triggers(connection, table)
    assert "scratch_side_capture_extra_updated" in fixed["scratch_side_capture_update_extra"][1]
    assert fixed["scratch_side_capture_insert"] == first["scratch_side_capture_insert"]

    assert await _run(connection, _SEARCH) == []
