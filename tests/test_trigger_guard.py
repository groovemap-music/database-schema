"""The capture-trigger guards compare each trigger's definition, not how many triggers exist (F12).

Statement-level only: `tests/integration/test_trigger_guard.py` runs them on a real PostgreSQL.
"""

from __future__ import annotations

import re

from groovemap_schema.postgres import (
    _LEDGER_SOURCES,
    _MASTER_SEARCH_STATEMENTS,
    _RELEASE_SEARCH_STATEMENTS,
    _guarded_triggers,
    _ledger_capture_triggers,
    _trigger_marker,
)


_CREATE = "CREATE TRIGGER t AFTER INSERT ON public.x FOR EACH STATEMENT EXECUTE FUNCTION public.f();"


class TestTriggerMarker:
    def test_whitespace_does_not_change_the_marker(self) -> None:
        assert _trigger_marker(_CREATE) == _trigger_marker(_CREATE.replace(" AFTER", "\n    AFTER  "))

    def test_any_change_of_definition_changes_the_marker(self) -> None:
        for changed in (
            _CREATE.replace("public.f()", "public.g()"),
            _CREATE.replace("AFTER INSERT", "AFTER UPDATE"),
            _CREATE.replace("STATEMENT", "ROW"),
            _CREATE.replace("public.x", "public.y"),
        ):
            assert _trigger_marker(changed) != _trigger_marker(_CREATE), changed

    def test_the_marker_fits_a_comment_and_names_its_scheme(self) -> None:
        assert re.fullmatch(r"gm-trigger:[0-9a-f]{16}", _trigger_marker(_CREATE))


class TestGuardedTriggers:
    def test_it_returns_before_any_lock_or_drop_when_nothing_differs(self) -> None:
        block = _guarded_triggers("public.x", [("t", _CREATE)], tag="g", lock_timeout="30s")
        assert block.index("RETURN;") < block.index("SET LOCAL lock_timeout") < block.index("DROP TRIGGER IF EXISTS t ON public.x")

    def test_it_compares_the_stored_marker_not_a_count(self) -> None:
        block = _guarded_triggers("public.x", [("t", _CREATE)], tag="g")
        assert "count(*)" not in block
        assert f"'{_trigger_marker(_CREATE)}'" in block
        assert "obj_description(existing.oid, 'pg_trigger') = wanted.marker" in block
        assert f"COMMENT ON TRIGGER t ON public.x IS '{_trigger_marker(_CREATE)}'" in block

    def test_it_replaces_only_the_triggers_that_differ_and_reports_them(self) -> None:
        block = _guarded_triggers("public.x", [("a", _CREATE), ("b", _CREATE)], tag="g")
        assert "IF 'a' = ANY (stale) THEN" in block
        assert "IF 'b' = ANY (stale) THEN" in block
        assert "RAISE NOTICE" in block
        assert "SET LOCAL" not in block

    def test_a_changed_definition_changes_the_statement(self) -> None:
        old = _guarded_triggers("public.x", [("t", _CREATE)], tag="g")
        new = _guarded_triggers("public.x", [("t", _CREATE.replace("public.f()", "public.g()"))], tag="g")
        assert old != new


class TestEveryCaptureGuardUsesIt:
    def test_ledger_triggers(self) -> None:
        for table, function in _LEDGER_SOURCES:
            statement = _ledger_capture_triggers(table, function)[1]
            assert "count(*)" not in statement
            assert statement.count("COMMENT ON TRIGGER") == 4
            assert "SET LOCAL lock_timeout = '30s'" in statement

    def test_search_triggers(self) -> None:
        for statements, name in (
            (_RELEASE_SEARCH_STATEMENTS, "releases release_search capture triggers"),
            (_MASTER_SEARCH_STATEMENTS, "masters master_search capture triggers"),
        ):
            statement = dict(statements)[name]
            assert "count(*)" not in statement
            assert statement.count("COMMENT ON TRIGGER") == statement.count("CREATE TRIGGER")
