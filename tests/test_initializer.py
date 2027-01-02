"""Behavior and regression tests for the runnable database initializer."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from groovemap_schema import __version__, initializer


@pytest.fixture(autouse=True)
def _disable_file_logging() -> Any:
    with patch.object(initializer, "setup_logging"):
        yield


def _mock_connection(fetchone_result: Any) -> MagicMock:
    cursor = MagicMock()
    cursor.fetchone.return_value = fetchone_result
    cursor_context = MagicMock()
    cursor_context.__enter__.return_value = cursor
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value = cursor_context
    return connection


def _mock_driver() -> MagicMock:
    driver = MagicMock()
    session = AsyncMock()
    session.__aenter__.return_value = session
    result = AsyncMock()
    result.single.return_value = {"health": 1}
    session.run.return_value = result
    driver.session.return_value = session
    driver.close = AsyncMock()
    return driver


class TestPostgresConfiguration:
    def test_embedded_port_and_bounded_timeout(self) -> None:
        with (
            patch.object(initializer, "POSTGRES_HOST", "pooler:6432"),
            patch.object(initializer, "POSTGRES_DATABASE", "groovemap_test"),
            patch.object(initializer, "POSTGRES_USERNAME", "user"),
            patch.object(initializer, "POSTGRES_PASSWORD", "password"),
        ):
            params = initializer._postgres_connection_params()

        assert params == {
            "host": "pooler",
            "port": 6432,
            "dbname": "groovemap_test",
            "user": "user",
            "password": "password",
            "connect_timeout": 10,
        }

    def test_host_without_port_uses_configured_default(self) -> None:
        with patch.object(initializer, "POSTGRES_HOST", "postgres"), patch.dict(initializer.os.environ, {"POSTGRES_PORT": "5433"}):
            params = initializer._postgres_connection_params()
        assert params["host"] == "postgres"
        assert params["port"] == 5433


class TestEnsurePostgresDatabase:
    def test_existing_database_is_not_recreated(self) -> None:
        connection = _mock_connection((1,))
        with patch.object(initializer.psycopg, "connect", return_value=connection) as connect:
            initializer._ensure_postgres_database({"dbname": "groovemap", "connect_timeout": 10})

        connect.assert_called_once_with(dbname="postgres", connect_timeout=10, autocommit=True)
        assert connection.cursor.return_value.__enter__.return_value.execute.call_count == 1

    def test_missing_database_is_created_with_escaped_identifier(self) -> None:
        connection = _mock_connection(None)
        with patch.object(initializer.psycopg, "connect", return_value=connection):
            initializer._ensure_postgres_database({"dbname": "groovemap", "connect_timeout": 10})

        cursor = connection.cursor.return_value.__enter__.return_value
        assert cursor.execute.call_count == 2

    @pytest.mark.parametrize(
        "error",
        [
            # Another initializer's CREATE DATABASE committed between our check and ours.
            initializer.psycopg.errors.DuplicateDatabase('database "groovemap" already exists'),
            # Both were in flight at once: what PostgreSQL 19 actually reports to the loser.
            initializer.psycopg.errors.UniqueViolation('duplicate key value violates unique constraint "pg_database_datname_index"'),
        ],
    )
    def test_a_database_created_by_another_initializer_counts_as_success(self, error: Exception) -> None:
        connection = _mock_connection(None)
        cursor = connection.cursor.return_value.__enter__.return_value
        # Missing at the first check, then the CREATE loses the race, then it exists.
        cursor.fetchone.side_effect = [None, (1,)]
        cursor.execute.side_effect = [None, error, None]
        with patch.object(initializer.psycopg, "connect", return_value=connection):
            initializer._ensure_postgres_database({"dbname": "groovemap", "connect_timeout": 10})

        assert cursor.execute.call_count == 3
        assert cursor.execute.call_args_list[2].args == (initializer._DATABASE_EXISTS_QUERY, (initializer.POSTGRES_DATABASE,))

    def test_a_unique_violation_without_the_database_is_still_raised(self) -> None:
        connection = _mock_connection(None)
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [None, None]
        cursor.execute.side_effect = [None, initializer.psycopg.errors.UniqueViolation("something else"), None]
        with (
            patch.object(initializer.psycopg, "connect", return_value=connection),
            pytest.raises(initializer.psycopg.errors.UniqueViolation),
        ):
            initializer._ensure_postgres_database({"dbname": "groovemap", "connect_timeout": 10})

    def test_any_other_create_error_is_raised(self) -> None:
        connection = _mock_connection(None)
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = [None, initializer.psycopg.errors.InsufficientPrivilege("permission denied to create database")]
        with (
            patch.object(initializer.psycopg, "connect", return_value=connection),
            pytest.raises(initializer.psycopg.errors.InsufficientPrivilege),
        ):
            initializer._ensure_postgres_database({"dbname": "groovemap", "connect_timeout": 10})
        assert cursor.execute.call_count == 2


class TestStoreSpanWrapper:
    @pytest.mark.asyncio
    async def test_outcome_is_recorded_for_both_signals(self) -> None:
        recorded: list[tuple[str, str]] = []
        with patch.object(initializer, "_record_schema_init_duration", side_effect=lambda store, outcome, _: recorded.append((store, outcome))):
            assert await initializer._initialize_store("neo4j", AsyncMock(return_value=True)) is True
            assert await initializer._initialize_store("neo4j", AsyncMock(return_value=False)) is False

        assert recorded == [("neo4j", "success"), ("neo4j", "failure")]

    def test_error_type_annotation_swallows_instrument_errors(self) -> None:
        """A broken span must never turn a failing initialization into a crash."""
        span = MagicMock()
        span.set_attribute.side_effect = RuntimeError("boom")
        with patch.object(initializer, "get_current_span", return_value=span):
            initializer._mark_store_error(ConnectionError("unavailable"))

    def test_span_annotation_swallows_instrument_errors(self) -> None:
        """A broken span must never turn a working initialization into a failure."""
        span = MagicMock()
        span.set_attribute.side_effect = RuntimeError("boom")
        initializer._close_schema_init_span(span, "success")

    def test_tracer_falls_back_to_a_no_op_when_the_provider_cannot_be_reached(self) -> None:
        with patch.object(initializer, "get_tracer", side_effect=RuntimeError("boom")):
            tracer = initializer._tracer()
        with tracer.start_as_current_span("schema_init neo4j") as span:
            assert span.is_recording() is False


class TestPostgresInitialization:
    @pytest.mark.asyncio
    async def test_success_initializes_and_closes_pool(self) -> None:
        pool = AsyncMock()
        with (
            patch.object(initializer, "AsyncPostgreSQLPool", return_value=pool),
            patch.object(initializer, "create_postgres_schema", new_callable=AsyncMock, return_value=0),
        ):
            assert await initializer._init_postgres({"host": "postgres"}) is True
        pool.initialize.assert_awaited_once()
        pool.close.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_count", [1, 3])
    async def test_partial_schema_failure_is_fatal(self, failure_count: int) -> None:
        pool = AsyncMock()
        with (
            patch.object(initializer, "AsyncPostgreSQLPool", return_value=pool),
            patch.object(
                initializer,
                "create_postgres_schema",
                new_callable=AsyncMock,
                return_value=failure_count,
            ),
        ):
            assert await initializer._init_postgres({}) is False
        pool.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connection_failure_is_reported_and_pool_is_closed(self) -> None:
        pool = AsyncMock()
        pool.initialize.side_effect = ConnectionError("unavailable")
        with patch.object(initializer, "AsyncPostgreSQLPool", return_value=pool):
            assert await initializer._init_postgres({}) is False
        pool.close.assert_awaited_once()


class TestNeo4jInitialization:
    @pytest.mark.asyncio
    async def test_connectivity_schema_and_close(self) -> None:
        driver = _mock_driver()
        with (
            patch.object(initializer, "AsyncResilientNeo4jDriver", return_value=driver),
            patch.object(initializer, "create_neo4j_schema", new_callable=AsyncMock, return_value=0),
        ):
            assert await initializer._init_neo4j() is True
        driver.session.assert_called_once_with(database="neo4j")
        driver.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_partial_schema_failure_is_fatal(self) -> None:
        driver = _mock_driver()
        with (
            patch.object(initializer, "AsyncResilientNeo4jDriver", return_value=driver),
            patch.object(initializer, "create_neo4j_schema", new_callable=AsyncMock, return_value=2),
        ):
            assert await initializer._init_neo4j() is False
        driver.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connectivity_failure_is_reported_and_driver_is_closed(self) -> None:
        driver = _mock_driver()
        driver.session.side_effect = ConnectionError("unavailable")
        with patch.object(initializer, "AsyncResilientNeo4jDriver", return_value=driver):
            assert await initializer._init_neo4j() is False
        driver.close.assert_awaited_once()


class TestMain:
    @pytest.mark.asyncio
    async def test_initializers_run_concurrently(self) -> None:
        postgres_started = asyncio.Event()
        neo4j_started = asyncio.Event()

        async def postgres(_: dict[str, Any]) -> bool:
            postgres_started.set()
            await neo4j_started.wait()
            return True

        async def neo4j() -> bool:
            neo4j_started.set()
            await postgres_started.wait()
            return True

        with (
            patch.object(initializer, "_ensure_postgres_database"),
            patch.object(initializer, "_init_postgres", side_effect=postgres),
            patch.object(initializer, "_init_neo4j", side_effect=neo4j),
        ):
            assert await initializer.main() == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("postgres_ok", "neo4j_ok", "status"),
        [(True, True, 0), (False, True, 1), (True, False, 1), (False, False, 1)],
    )
    async def test_combines_schema_results(self, postgres_ok: bool, neo4j_ok: bool, status: int) -> None:
        with (
            patch.object(initializer, "_ensure_postgres_database"),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock, return_value=postgres_ok),
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock, return_value=neo4j_ok),
        ):
            assert await initializer.main() == status

    @pytest.mark.asyncio
    async def test_admin_database_failure_stops_before_schema_application(self) -> None:
        with (
            patch.object(initializer, "_ensure_postgres_database", side_effect=ConnectionError("unavailable")),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock) as postgres,
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock) as neo4j,
        ):
            assert await initializer.main() == 1
        postgres.assert_not_awaited()
        neo4j.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_telemetry_is_set_up_and_shut_down_around_a_successful_run(self) -> None:
        with (
            patch.object(initializer, "_ensure_postgres_database"),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock, return_value=True),
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock, return_value=True),
            patch.object(initializer, "setup_telemetry") as setup,
            patch.object(initializer, "shutdown_telemetry") as shutdown,
        ):
            assert await initializer.main() == 0

        setup.assert_called_once_with(initializer.TELEMETRY_SERVICE_NAME)
        shutdown.assert_called_once()

    @pytest.mark.asyncio
    async def test_event_loop_monitor_starts_on_the_running_loop_after_telemetry_is_configured(self) -> None:
        """The lag histogram only samples when the monitor is started from inside the loop."""
        calls: list[str] = []

        with (
            patch.object(initializer, "_ensure_postgres_database"),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock, return_value=True),
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock, return_value=True),
            patch.object(initializer, "setup_telemetry", side_effect=lambda *_: calls.append("setup")),
            patch.object(initializer, "start_event_loop_monitor", side_effect=lambda: calls.append("monitor")),
            patch.object(initializer, "shutdown_telemetry", side_effect=lambda: calls.append("shutdown")),
        ):
            assert await initializer.main() == 0

        assert calls == ["setup", "monitor", "shutdown"]

    @pytest.mark.asyncio
    async def test_admin_database_failure_still_flushes_telemetry_and_exits_nonzero(self) -> None:
        """Shutdown must run even when the process never reaches schema application."""
        with (
            patch.object(initializer, "_ensure_postgres_database", side_effect=ConnectionError("unavailable")),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock) as postgres,
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock) as neo4j,
            patch.object(initializer, "shutdown_telemetry") as shutdown,
        ):
            assert await initializer.main() == 1

        shutdown.assert_called_once()
        postgres.assert_not_awaited()
        neo4j.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("postgres_ok", "neo4j_ok"),
        [(False, True), (True, False), (False, False)],
    )
    async def test_schema_failure_still_flushes_telemetry_and_exits_nonzero(self, postgres_ok: bool, neo4j_ok: bool) -> None:
        """A failing store initialization must still flush telemetry before the process exits."""
        with (
            patch.object(initializer, "_ensure_postgres_database"),
            patch.object(initializer, "_init_postgres", new_callable=AsyncMock, return_value=postgres_ok),
            patch.object(initializer, "_init_neo4j", new_callable=AsyncMock, return_value=neo4j_ok),
            patch.object(initializer, "shutdown_telemetry") as shutdown,
        ):
            assert await initializer.main() == 1

        shutdown.assert_called_once()


def test_record_schema_init_duration_swallows_instrument_errors() -> None:
    """A broken telemetry instrument must never turn a working run into a failure."""
    with patch.object(initializer, "_duration_histogram", side_effect=RuntimeError("boom")):
        initializer._record_schema_init_duration("postgresql", "success", 0.1)


def test_runtime_defaults_use_groovemap_identity() -> None:
    assert initializer.POSTGRES_DATABASE == "groovemap"
    assert initializer.POSTGRES_USERNAME == "groovemap"
    assert initializer.POSTGRES_PASSWORD == "groovemap"
    assert initializer.NEO4J_PASSWORD == "groovemap"
    assert initializer.SERVICE_NAME == "database-schema"
    assert initializer.SERVICE_NAME in initializer.BANNER
    assert initializer.TELEMETRY_SERVICE_NAME == "schema-init"


def test_cli_version_is_local_and_does_not_initialize(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(initializer.asyncio, "run") as run, pytest.raises(SystemExit) as raised:
        initializer.cli(["--version"])

    assert raised.value.code == 0
    assert capsys.readouterr().out.strip() == f"database-schema {__version__}"
    run.assert_not_called()


EXPLICIT_VALUE = "operator-chosen"  # not the built-in default


def _target_env(**overrides: str) -> dict[str, str]:
    return {"POSTGRES_HOST": "db.example", "NEO4J_HOST": "graph.example", **overrides}


def _run_cli(argv: list[str], env: dict[str, str], *, pg_secret: str = EXPLICIT_VALUE, graph_secret: str = EXPLICIT_VALUE) -> int:
    """Run cli() with exactly `env` as the environment and return the exit code, closing any coroutine."""
    with (
        patch.dict(initializer.os.environ, env, clear=True),
        patch.object(initializer, "POSTGRES_PASSWORD", pg_secret),
        patch.object(initializer, "NEO4J_PASSWORD", graph_secret),
        patch.object(initializer.asyncio, "run", side_effect=lambda coro: (coro.close(), 0)[1]),
        pytest.raises(SystemExit) as raised,
    ):
        initializer.cli(argv)
    return int(raised.value.code)


def test_cli_without_a_host_refuses_and_names_it(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_cli([], {}) == 2
    err = capsys.readouterr().err
    assert "POSTGRES_HOST" in err
    assert "NEO4J_HOST" in err


def test_cli_without_a_neo4j_host_refuses() -> None:
    assert _run_cli([], {"POSTGRES_HOST": "db.example"}) == 2


def test_cli_default_password_refuses_without_the_override(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_cli([], _target_env(), pg_secret=initializer.BUILT_IN_PASSWORD) == 2
    err = capsys.readouterr().err
    assert "POSTGRES_PASSWORD" in err
    assert "GROOVEMAP_ALLOW_DEFAULT_PASSWORDS=1" in err
    assert _run_cli([], _target_env(), graph_secret=initializer.BUILT_IN_PASSWORD) == 2


def test_cli_default_password_passes_with_the_override() -> None:
    env = _target_env(GROOVEMAP_ALLOW_DEFAULT_PASSWORDS="1")
    assert _run_cli([], env, pg_secret=initializer.BUILT_IN_PASSWORD, graph_secret=initializer.BUILT_IN_PASSWORD) == 0


def test_cli_explicit_host_and_password_pass() -> None:
    assert _run_cli([], _target_env()) == 0


def test_cli_plan_needs_a_host_but_no_password_override(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_cli(["--plan"], {}) == 2
    assert "POSTGRES_HOST" in capsys.readouterr().err
    assert _run_cli(["--plan"], {"POSTGRES_HOST": "db.example"}, pg_secret=initializer.BUILT_IN_PASSWORD) == 0


@pytest.mark.parametrize("flag", ["--help", "--version"])
def test_cli_help_and_version_need_no_environment(flag: str) -> None:
    with patch.dict(initializer.os.environ, {}, clear=True), pytest.raises(SystemExit) as raised:
        initializer.cli([flag])
    assert raised.value.code == 0


def test_cli_runs_initializer_and_propagates_status() -> None:
    with (
        patch.dict(initializer.os.environ, _target_env()),
        patch.object(initializer, "POSTGRES_PASSWORD", "s3cret"),
        patch.object(initializer, "NEO4J_PASSWORD", "s3cret"),
        patch.object(initializer.asyncio, "run", return_value=1) as run,
        pytest.raises(SystemExit) as raised,
    ):
        initializer.cli([])

    assert raised.value.code == 1
    run.assert_called_once()
    run.call_args.args[0].close()


def test_cli_plan_runs_the_plan_and_not_the_initializer() -> None:
    with (
        patch.object(initializer, "plan_main", new=MagicMock(return_value="plan")) as plan_main,
        patch.object(initializer, "main", new=MagicMock(return_value="apply")) as main,
        patch.object(initializer.asyncio, "run", return_value=3) as run,
        patch.dict(initializer.os.environ, {"POSTGRES_HOST": "db.example"}),
        pytest.raises(SystemExit) as raised,
    ):
        initializer.cli(["--plan"])

    assert raised.value.code == 3
    plan_main.assert_called_once_with()
    main.assert_not_called()
    run.assert_called_once_with("plan")


def test_cli_help_documents_plan_and_its_exit_status(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        initializer.cli(["--help"])

    out = " ".join(capsys.readouterr().out.split())
    assert "--plan" in out
    assert "exit status 0" in out.lower()
    assert "3: the plan drops something" in out


@pytest.mark.asyncio
async def test_plan_main_reports_a_connection_failure_with_status_one(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(initializer, "_plan_postgres", AsyncMock(side_effect=OSError("no route"))):
        assert await initializer.plan_main() == 1

    assert "cannot plan: no route" in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize(("destructive", "expected"), [(None, 0), ("DROP", 3)])
async def test_plan_main_exits_nonzero_only_when_it_drops(destructive: str | None, expected: int) -> None:
    from groovemap_schema.plan import PlannedStatement, SchemaPlan

    plan = SchemaPlan(statements=[PlannedStatement("x", "SELECT 1", destructive=destructive)])
    with patch.object(initializer, "_plan_postgres", AsyncMock(return_value=plan)):
        assert await initializer.plan_main() == expected


# ── F7: a port that is not a number is refused, not replaced by 5432 (gm-database-schema-ri3i) ──


@pytest.mark.parametrize(
    "overrides",
    [
        {"POSTGRES_HOST": "127.0.0.1:notaport"},
        {"POSTGRES_HOST": "db.example:54x2"},
        {"POSTGRES_HOST": "[::1]:abc"},
        {"POSTGRES_HOST": "db.example:"},
        {"POSTGRES_HOST": "db.example:70000"},
        {"POSTGRES_PORT": "abc"},
        {"NEO4J_PORT": "abc"},
    ],
)
def test_cli_refuses_a_port_that_is_not_a_number(overrides: dict[str, str], capsys: pytest.CaptureFixture[str]) -> None:
    assert _run_cli([], _target_env(**overrides)) == 2
    err = capsys.readouterr().err
    assert "refusing to start" in err
    assert "not a port number" in err
    assert "Traceback" not in err


def test_the_plan_refuses_a_bad_postgres_port_but_ignores_neo4j() -> None:
    assert _run_cli(["--plan"], {"POSTGRES_HOST": "db.example:abc"}) == 2
    assert _run_cli(["--plan"], {"POSTGRES_HOST": "db.example", "NEO4J_PORT": "abc"}) == 0


@pytest.mark.parametrize("host", ["db.example", "db.example:6432", "[::1]", "[::1]:6432", "::1", "fe80::1"])
def test_cli_accepts_every_documented_host_form(host: str) -> None:
    assert _run_cli([], _target_env(POSTGRES_HOST=host, POSTGRES_PORT="5433")) == 0


def test_a_secret_file_that_cannot_be_read_is_a_refusal_not_a_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    with patch.object(initializer, "_SECRET_ERRORS", [("POSTGRES_PASSWORD", "Cannot read secret file for POSTGRES_PASSWORD: '/nonexistent/pw'")]):
        assert _run_cli([], _target_env()) == 2
        assert "/nonexistent/pw" in capsys.readouterr().err
        # A plan reads PostgreSQL only: a Neo4j secret it never uses does not stop it.
        assert _run_cli(["--plan"], {"POSTGRES_HOST": "db.example"}) == 2
    with patch.object(initializer, "_SECRET_ERRORS", [("NEO4J_PASSWORD", "Cannot read secret file for NEO4J_PASSWORD: '/nonexistent/pw'")]):
        assert _run_cli(["--plan"], {"POSTGRES_HOST": "db.example"}) == 0


def test_importing_the_module_with_an_unreadable_secret_file_still_serves_version(tmp_path: Any) -> None:
    """`--version` needs no secret, so an unreadable `*_FILE` must not break the import (it used to raise ValueError)."""
    env = {**os.environ, "POSTGRES_PASSWORD_FILE": str(tmp_path / "missing"), "OTEL_SDK_DISABLED": "true"}
    version = subprocess.run(
        [sys.executable, "-m", "groovemap_schema.initializer", "--version"], env=env, capture_output=True, text=True, check=False
    )
    assert (version.returncode, version.stdout.strip()) == (0, f"database-schema {__version__}")
    run = subprocess.run(
        [sys.executable, "-m", "groovemap_schema.initializer", "--plan"],
        env={**env, "POSTGRES_HOST": "db.example"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 2
    assert "refusing to start" in run.stderr
    assert "Traceback" not in run.stderr


# ── F8: a plan's logs stay out of its output; no warning for a log file that cannot exist ──


def test_outside_the_container_no_log_file_is_asked_for(tmp_path: Any) -> None:
    with patch.object(initializer, "CONTAINER_LOG_DIR", tmp_path / "absent"), patch.object(initializer, "setup_logging") as setup:
        initializer._configure_logging(plan=False)
    setup.assert_called_once_with(initializer.SERVICE_NAME, log_file=None)


def test_inside_the_container_the_log_file_is_in_logs(tmp_path: Any) -> None:
    with patch.object(initializer, "CONTAINER_LOG_DIR", tmp_path), patch.object(initializer, "setup_logging") as setup:
        initializer._configure_logging(plan=False)
    setup.assert_called_once_with(initializer.SERVICE_NAME, log_file=tmp_path / "database-schema.log")


def test_a_plans_log_lines_go_to_stderr_and_never_into_its_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    import structlog
    from common import setup_logging

    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    try:
        with (
            patch.object(initializer, "CONTAINER_LOG_DIR", Path("/nonexistent-logs")),
            patch.object(initializer, "setup_logging", wraps=setup_logging),
        ):
            initializer._configure_logging(plan=True)
            structlog.get_logger().info("a line logged while planning")
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "a line logged while planning" in captured.err
    assert "Cannot write log file" not in captured.err


# ── F13: the Neo4j database is a setting ──


@pytest.mark.asyncio
async def test_the_neo4j_database_is_the_configured_one() -> None:
    sessions: list[str] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def run(self, _query: str) -> Any:
            return MagicMock(single=AsyncMock())

    class _Driver:
        def __init__(self, **_: Any) -> None:
            pass

        def session(self, *, database: str) -> _Session:
            sessions.append(database)
            return _Session()

        async def close(self) -> None:
            return None

    create = AsyncMock(return_value=0)
    with (
        patch.object(initializer, "AsyncResilientNeo4jDriver", _Driver),
        patch.object(initializer, "create_neo4j_schema", create),
        patch.object(initializer, "NEO4J_DATABASE", "groovemap"),
    ):
        assert await initializer._apply_neo4j_schema() is True
    assert sessions == ["groovemap"]
    assert create.await_args.kwargs == {"database": "groovemap"}


@pytest.mark.parametrize(("value", "expected"), [("", "neo4j"), ("  ", "neo4j"), (" graph ", "graph")])
def test_the_neo4j_database_defaults_to_neo4j(value: str, expected: str) -> None:
    code = "import groovemap_schema.initializer as i; print(i.NEO4J_DATABASE)"
    env = {**os.environ, "NEO4J_DATABASE": value, "OTEL_SDK_DISABLED": "true"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)  # noqa: S603
    assert out.stdout.strip() == expected
