"""One-shot database initializer used by the GrooveMap deployment stack.

The command ensures that the target PostgreSQL database exists and then applies
the versioned PostgreSQL and Neo4j definitions in parallel. Every schema
statement is idempotent, so running the command at each deployment is safe.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import psycopg
import structlog
from common import (
    AsyncPostgreSQLPool,
    AsyncResilientNeo4jDriver,
    get_meter,
    get_tracer,
    neo4j_security_kwargs,
    parse_postgres_host_port,
    setup_logging,
    setup_telemetry,
    shutdown_telemetry,
    start_event_loop_monitor,
)
from common.config import _build_neo4j_uri, get_secret
from common.runtime_metrics import SECONDS_DURATION_BUCKETS
from opentelemetry.trace import NoOpTracer, StatusCode, get_current_span
from psycopg import sql

from groovemap_schema import __version__
from groovemap_schema.neo4j import create_neo4j_schema
from groovemap_schema.plan import PLAN_EXIT_DROPS, PLAN_EXIT_FAILS, SchemaPlan, plan_postgres_schema, planned_drift, render_plan
from groovemap_schema.postgres import ALLOW_RETIRED_DROP_ENV, EMBEDDING_PIPELINE_ROLE, VECTOR_EXTENSION, create_postgres_schema


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = structlog.get_logger(__name__)

# A secret file that cannot be read must not stop the import: `--version` and `--help` never use a
# secret. The failure is kept here and reported by `cli()` as a refusal once the arguments are parsed.
_SECRET_ERRORS: list[tuple[str, str]] = []


def _read_secret(name: str, default: str) -> str:
    """Read `name` (or `name_FILE`) as `get_secret` does; an unreadable file is recorded, not raised."""
    try:
        return get_secret(name, default)
    except ValueError as error:
        _SECRET_ERRORS.append((name, str(error)))
        return default


NEO4J_URI = _build_neo4j_uri()
NEO4J_USERNAME = os.environ.get("NEO4J_USERNAME", "neo4j")
NEO4J_PASSWORD = _read_secret("NEO4J_PASSWORD", "groovemap")
# The Neo4j database every statement runs in; the server's default database is `neo4j`.
NEO4J_DATABASE = os.environ.get("NEO4J_DATABASE", "").strip() or "neo4j"

POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "localhost")
POSTGRES_USERNAME = _read_secret("POSTGRES_USERNAME", "groovemap")
POSTGRES_PASSWORD = _read_secret("POSTGRES_PASSWORD", "groovemap")
POSTGRES_DATABASE = os.environ.get("POSTGRES_DATABASE", "groovemap")

# Pre-provisioned mode: an operator created the database, the runtime role and the extensions on
# a shared server. The initializer then verifies and applies schema inside that database only.
PREPROVISIONED_ENV = "POSTGRES_PREPROVISIONED"

# Refusing to guess a target: a bare `database-schema` would otherwise act on whatever answers on
# localhost with the built-in password. The host variables must be set; the built-in passwords are
# accepted only when this variable says so (local development).
ALLOW_DEFAULT_PASSWORDS_ENV = "GROOVEMAP_ALLOW_DEFAULT_PASSWORDS"
BUILT_IN_PASSWORD = "groovemap"  # noqa: S105 -- the default being refused, not a credential in use

SERVICE_NAME = "database-schema"
BANNER = r"""
    _      _        _                             _
 __| |__ _| |_ __ _| |__  __ _ ___ ___ ___ ___ __| |_  ___ _ __  __ _
/ _` / _` |  _/ _` | '_ \/ _` (_-</ -_)___(_-</ _| ' \/ -_) '  \/ _` |
\__,_\__,_|\__\__,_|_.__/\__,_/__/\___|   /__/\__|_||_\___|_|_|_\__,_|
                         database-schema
""".strip("\n")

# service.name for OTEL telemetry: the docker-compose service key, distinct from SERVICE_NAME
# above (the structured-logging label, which stays "database-schema" for compatibility).
TELEMETRY_SERVICE_NAME = "schema-init"

# The instrumentation scope both signals this service produces are reported under.
TELEMETRY_SCOPE = "groovemap.schema_init"

# Captured once at import, per the OTEL API's proxy-provider pattern: a meter obtained before
# setup_telemetry() runs still starts recording correctly once setup_telemetry() installs the
# real provider. Instruments built from it are created lazily, on first use.
_METER = get_meter(TELEMETRY_SCOPE)
_schema_init_duration: Any | None = None


def _duration_histogram() -> Any:
    """Return the shared groovemap.schema_init.duration histogram, built on first use."""
    global _schema_init_duration
    if _schema_init_duration is None:
        _schema_init_duration = _METER.create_histogram(
            "groovemap.schema_init.duration",
            unit="s",
            description="Duration of a database-schema store initialization.",
            # Seconds, not the SDK's millisecond-scale defaults (0, 5, 10, 25 ...), which would
            # put nearly every run in the first bucket. Same boundaries as the runtime's own
            # duration histograms, so the series line up across services.
            explicit_bucket_boundaries_advisory=list(SECONDS_DURATION_BUCKETS),
        )
    return _schema_init_duration


def _record_schema_init_duration(store: str, outcome: str, duration_s: float) -> None:
    """Record one groovemap.schema_init.duration measurement. Never raises."""
    try:
        _duration_histogram().record(duration_s, {"store": store, "outcome": outcome})
    except Exception:
        logger.debug("Could not record groovemap.schema_init.duration", exc_info=True)


def _tracer() -> Any:
    """Return the tracer this service opens its domain spans with. Never raises.

    Resolved on every use instead of captured at import, which is the opposite of the meter
    above: get_tracer reads the installed TracerProvider at call time, so a tracer taken before
    setup_telemetry() would hand out non-recording spans for the rest of the process.
    """
    try:
        return get_tracer(TELEMETRY_SCOPE)
    except Exception:
        logger.debug("Could not obtain a tracer; schema_init spans are disabled", exc_info=True)
        return NoOpTracer()


def _mark_store_error(error: BaseException) -> None:
    """Attach `error.type` to the schema_init span the failing store is running inside.

    The exception's class name and nothing else. The SDK would otherwise record an exception
    event carrying the message and the traceback, and copy the message into the span status
    description, which is exactly the payload the conventions keep off a span -- so
    _initialize_store switches both defaults off and this is what replaces them. Never raises.
    """
    try:
        get_current_span().set_attribute("error.type", type(error).__name__)
    except Exception:
        logger.debug("Could not attach error.type to the schema_init span", exc_info=True)


def _close_schema_init_span(span: Any, outcome: str) -> None:
    """Record a run's outcome on its schema_init span, failing the span when it did not succeed.

    Never raises: the span describes an initialization, it must not decide whether one worked.
    Sets the status code alone; a failure that raised carries its `error.type` from
    _mark_store_error, and no message, statement, id, or traceback is ever attached.
    """
    try:
        span.set_attribute("outcome", outcome)
        if outcome != "success":
            span.set_status(StatusCode.ERROR)
    except Exception:
        logger.debug("Could not annotate the schema_init span", exc_info=True)


async def _initialize_store(store: str, initialize: Callable[[], Awaitable[bool]]) -> bool:
    """Run one store initialization inside its root `schema_init {store}` span.

    The span is that store's trace root, so the db spans the PostgreSQL pool and the Neo4j
    driver open on their own nest underneath it. It carries the same closed store/outcome pair
    as the groovemap.schema_init.duration measurement taken around it, and both are produced
    here so the metric and the span can never disagree about a run. The two stores initialize
    concurrently and each is its own trace, which is what makes either one readable alone.
    """
    start = time.perf_counter()
    succeeded = False
    with _tracer().start_as_current_span(
        f"schema_init {store}",
        attributes={"store": store},
        # The SDK defaults both to True, which would attach an exception event holding the
        # message and the traceback and copy the message into the status description. The
        # conventions allow a status and an `error.type`, so both are off and _mark_store_error
        # supplies the type instead.
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            succeeded = await initialize()
        finally:
            outcome = "success" if succeeded else "failure"
            _record_schema_init_duration(store, outcome, time.perf_counter() - start)
            _close_schema_init_span(span, outcome)
    return succeeded


def _postgres_connection_params() -> dict[str, Any]:
    """Build bounded PostgreSQL connection parameters from the environment."""
    # `target_problems` has refused a port that is not a number, so this never guesses one.
    default_port = int(os.environ.get("POSTGRES_PORT", "5432").strip() or "5432")
    host, port = parse_postgres_host_port(POSTGRES_HOST, default_port)
    return {
        "host": host,
        "port": port,
        "dbname": POSTGRES_DATABASE,
        "user": POSTGRES_USERNAME,
        "password": POSTGRES_PASSWORD,
        # An unbounded admin connection would block every dependent service.
        "connect_timeout": 10,
    }


_DATABASE_EXISTS_QUERY = "SELECT 1 FROM pg_database WHERE datname = %s"


def _ensure_postgres_database(params: dict[str, Any]) -> None:
    """Create the target PostgreSQL database when it does not yet exist.

    Another initializer may create it between the check and the `CREATE DATABASE`. That is the
    outcome this step wants, so it counts as success: `DuplicateDatabase` (42P04) when the other
    creation committed before ours started, and a `UniqueViolation` (23505) on
    `pg_database_datname_index` when both were in flight at once, which is what a real race on
    PostgreSQL 19 reports. Either is accepted only once `pg_database` shows the database exists.
    """
    admin_params = {**params, "dbname": "postgres"}
    logger.info("Ensuring PostgreSQL database exists", database=POSTGRES_DATABASE)
    with (
        psycopg.connect(**admin_params, autocommit=True) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute(_DATABASE_EXISTS_QUERY, (POSTGRES_DATABASE,))
        if cursor.fetchone():
            logger.info("PostgreSQL database already exists", database=POSTGRES_DATABASE)
            return
        try:
            cursor.execute(  # nosemgrep: identifier is escaped by psycopg.sql.Identifier
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(POSTGRES_DATABASE))
            )
        except (psycopg.errors.DuplicateDatabase, psycopg.errors.UniqueViolation) as error:
            cursor.execute(_DATABASE_EXISTS_QUERY, (POSTGRES_DATABASE,))
            if not cursor.fetchone():
                raise
            logger.info("PostgreSQL database was created by another initializer", database=POSTGRES_DATABASE, sqlstate=error.sqlstate)
            return
        logger.info("PostgreSQL database created", database=POSTGRES_DATABASE)


def _preprovisioned_enabled() -> bool:
    """Return whether POSTGRES_PREPROVISIONED asks for the verify-only PostgreSQL mode."""
    return os.environ.get(PREPROVISIONED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _admin_sql_for_database(user: str, database: str) -> str:
    return (
        f"CREATE ROLE \"{user}\" LOGIN PASSWORD '<password>' NOSUPERUSER NOCREATEDB NOCREATEROLE;\n"
        f'CREATE DATABASE "{database}" OWNER "{user}";\n'
        f'\\c "{database}"\n'
        "CREATE EXTENSION IF NOT EXISTS pg_trgm;"
    )


def _verify_preprovisioned_database(params: dict[str, Any]) -> list[str]:
    """Check an operator-provisioned database without creating or altering anything.

    Returns the fatal problems, each carrying the exact SQL an administrator must run. A missing
    `vector` extension or `embedding_pipeline` role is reported but is not a problem: the
    embedding feature degrades, as it already does in the dedicated mode.
    """
    database = str(params["dbname"])
    user = str(params["user"])
    try:
        connection = psycopg.connect(**params, autocommit=True)
    except psycopg.Error as error:
        return [
            f"cannot connect to database {database!r} as {user!r}: {error}\nRun as a PostgreSQL administrator:\n{_admin_sql_for_database(user, database)}"
        ]

    problems: list[str] = []
    with connection, connection.cursor() as cursor:
        cursor.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
        row = cursor.fetchone()
        if not (row and row[0]):
            problems.append(
                f"role {user!r} cannot create schemas in database {database!r}\n"
                f'Run as a PostgreSQL administrator:\nALTER DATABASE "{database}" OWNER TO "{user}";\n'
                f'-- or, keeping another owner:\nGRANT CREATE ON DATABASE "{database}" TO "{user}";'
            )
        cursor.execute("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
        row = cursor.fetchone()
        if not (row and row[0]):
            problems.append(
                f'role {user!r} cannot create objects in schema public of {database!r}\nRun as a PostgreSQL administrator (connected to "{database}"):\n'
                f'GRANT CREATE ON SCHEMA public TO "{user}";'
            )
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm')")
        row = cursor.fetchone()
        if not (row and row[0]):
            problems.append(
                f"extension pg_trgm is not installed in database {database!r}\n"
                f'Run as a PostgreSQL administrator (connected to "{database}"):\nCREATE EXTENSION IF NOT EXISTS pg_trgm;'
            )
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = %s)", (VECTOR_EXTENSION,))
        row = cursor.fetchone()
        if row and row[0]:
            logger.info("Pre-provisioned database has the vector extension", database=database)
        else:
            logger.warning(
                "Pre-provisioned database has no vector extension; artist embeddings are skipped. To enable them, run as a "
                f'superuser connected to "{database}": CREATE EXTENSION IF NOT EXISTS vector;'
            )
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)", (EMBEDDING_PIPELINE_ROLE,))
        row = cursor.fetchone()
        if not (row and row[0]):
            logger.warning(
                f"Role {EMBEDDING_PIPELINE_ROLE} does not exist; its grants are skipped. To enable the embedding pipeline, run as a "
                f"PostgreSQL administrator: CREATE ROLE {EMBEDDING_PIPELINE_ROLE} NOLOGIN;"
            )
    return problems


def _schema_succeeded(store: str, failure_count: int) -> bool:
    """Convert a best-effort schema result into the initializer's fail-closed result."""
    if failure_count:
        logger.error(f"{store} schema had partial failures", failure_count=failure_count)
        return False
    return True


def _allow_retired_drop_enabled() -> bool:
    """Return whether POSTGRES_ALLOW_RETIRED_DROP permits dropping a non-empty retired table."""
    return os.environ.get(ALLOW_RETIRED_DROP_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


async def _apply_postgres_schema(params: dict[str, Any], *, preprovisioned: bool = False) -> bool:
    """Apply all PostgreSQL schema statements. Telemetry is owned by _initialize_store."""
    pool: AsyncPostgreSQLPool | None = None
    try:
        pool = AsyncPostgreSQLPool(
            connection_params=params,
            max_connections=5,
            min_connections=1,
            max_retries=5,
            health_check_interval=30,
        )
        await pool.initialize()
        if preprovisioned:
            return _schema_succeeded(
                "PostgreSQL",
                await create_postgres_schema(pool, preprovisioned=True, allow_retired_drop=_allow_retired_drop_enabled()),
            )
        return _schema_succeeded("PostgreSQL", await create_postgres_schema(pool, allow_retired_drop=_allow_retired_drop_enabled()))
    except Exception as error:
        logger.error("PostgreSQL schema initialization failed", error=str(error))
        _mark_store_error(error)
        return False
    finally:
        if pool is not None:
            await pool.close()


async def _init_postgres(params: dict[str, Any], *, preprovisioned: bool = False) -> bool:
    """Apply the PostgreSQL schema inside its measured `schema_init postgresql` span."""
    if preprovisioned:
        return await _initialize_store("postgresql", lambda: _apply_postgres_schema(params, preprovisioned=True))
    return await _initialize_store("postgresql", lambda: _apply_postgres_schema(params))


async def _apply_neo4j_schema() -> bool:
    """Verify Neo4j connectivity and apply all schema statements."""
    driver: AsyncResilientNeo4jDriver | None = None
    try:
        driver = AsyncResilientNeo4jDriver(
            uri=NEO4J_URI,
            auth=(NEO4J_USERNAME, NEO4J_PASSWORD),
            **neo4j_security_kwargs(),
        )
        async with driver.session(database=NEO4J_DATABASE) as session:
            result = await session.run("RETURN 1 AS health")
            await result.single()
        return _schema_succeeded("Neo4j", await create_neo4j_schema(driver, database=NEO4J_DATABASE))
    except Exception as error:
        logger.error("Neo4j schema initialization failed", error=str(error))
        _mark_store_error(error)
        return False
    finally:
        if driver is not None:
            await driver.close()


async def _init_neo4j() -> bool:
    """Apply the Neo4j schema inside its measured `schema_init neo4j` span."""
    return await _initialize_store("neo4j", _apply_neo4j_schema)


async def _plan_postgres(params: dict[str, Any]) -> SchemaPlan:
    """Plan the PostgreSQL schema inside one read-only transaction, then roll it back.

    The transaction is read-only on the server (`set_read_only`), so a write fails with 25006 even
    if a statement were misjudged. Nothing is created: not the database, a role, nor an extension.
    """
    async with await psycopg.AsyncConnection.connect(**params) as connection:
        await connection.set_read_only(True)
        try:
            async with connection.cursor() as cursor:
                plan = await plan_postgres_schema(
                    cursor,
                    preprovisioned=_preprovisioned_enabled(),
                    allow_retired_drop=_allow_retired_drop_enabled(),
                )
                plan.drift = await planned_drift(cursor, plan)
                return plan
        finally:
            await connection.rollback()


CONTAINER_LOG_DIR = Path("/logs")


def _configure_logging(*, plan: bool) -> None:
    """Set up logging: a log file only where the container's `/logs` exists, and stderr for a plan.

    Outside the container `/logs` is absent, and asking for a file there only produced a warning on every
    run. `LOG_FILE` still overrides the path (an empty value disables the file). A plan's own output is its
    result, so its log lines go to stderr and never mix into a plan someone saves with `> plan.txt`.
    """
    log_file = CONTAINER_LOG_DIR / f"{SERVICE_NAME}.log" if CONTAINER_LOG_DIR.is_dir() else None
    if plan:
        with contextlib.redirect_stdout(sys.stderr):  # the console handler binds the stream it finds at setup
            setup_logging(SERVICE_NAME, log_file=log_file)
    else:
        setup_logging(SERVICE_NAME, log_file=log_file)


async def plan_main() -> int:
    """Print what the next run would send to PostgreSQL and return 0, or PLAN_EXIT_DROPS when it drops.

    Starts no telemetry and no Neo4j driver, and never creates the database: a database that does not
    exist yet is reported as a failure, and the first real run creates it.
    """
    _configure_logging(plan=True)
    params = _postgres_connection_params()
    try:
        plan = await _plan_postgres(params)
    except Exception as error:
        logger.error("Could not plan the PostgreSQL schema", error=str(error))
        print(f"{SERVICE_NAME}: cannot plan: {error}", file=sys.stderr)  # noqa: T201 -- the plan is this command's output
        return 1
    print(render_plan(plan, database=POSTGRES_DATABASE))  # noqa: T201 -- the plan is this command's output
    if plan.drift:
        return PLAN_EXIT_FAILS
    return PLAN_EXIT_DROPS if plan.drops else 0


async def main() -> int:
    """Run the one-shot initializer and return its process status."""
    _configure_logging(plan=False)
    setup_telemetry(TELEMETRY_SERVICE_NAME)
    # This one-shot job does its work on an asyncio loop, so event-loop lag is a signal it can
    # actually produce. Started from the running loop, as the monitor requires, and cancelled
    # by shutdown_telemetry() in the finally below.
    start_event_loop_monitor()
    try:
        print(BANNER)  # noqa: T201 -- repository-name startup banner is intentional
        logger.info("Database schema initializer starting")

        overall_start = time.perf_counter()
        params = _postgres_connection_params()
        preprovisioned = _preprovisioned_enabled()
        if preprovisioned:
            logger.info("Pre-provisioned mode: verifying the database, creating no database, role, or extension")
            problems = _verify_preprovisioned_database(params)
            if problems:
                for problem in problems:
                    logger.error("Pre-provisioned database check failed", problem=problem)
                _record_schema_init_duration("all", "failure", time.perf_counter() - overall_start)
                return 1
        else:
            try:
                _ensure_postgres_database(params)
            except Exception as error:
                logger.error("Failed to ensure PostgreSQL database exists", error=str(error))
                _record_schema_init_duration("all", "failure", time.perf_counter() - overall_start)
                return 1

        postgres_task = _init_postgres(params, preprovisioned=True) if preprovisioned else _init_postgres(params)
        postgres_ok, neo4j_ok = await asyncio.gather(postgres_task, _init_neo4j())
        overall_outcome = "success" if postgres_ok and neo4j_ok else "failure"
        _record_schema_init_duration("all", overall_outcome, time.perf_counter() - overall_start)

        if postgres_ok and neo4j_ok:
            logger.info("Database schema initialization complete")
            return 0

        failed_systems = [name for name, succeeded in (("PostgreSQL", postgres_ok), ("Neo4j", neo4j_ok)) if not succeeded]
        logger.error("Database schema initialization failed", systems=", ".join(failed_systems))
        return 1
    finally:
        shutdown_telemetry()


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _port_problem(name: str, value: str) -> str | None:
    """Return why `value` is not a TCP port, or None when it is one (or is empty, meaning the default)."""
    text = value.strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and 1 <= int(text) <= 65535):
        return f"{name} is {text!r}, not a port number (1-65535): fix it rather than have it replaced by a default port"
    return None


def _embedded_port(host: str) -> str | None:
    """Return the text after the port colon of a `host:port` or `[ipv6]:port` value, or None when there is none."""
    text = host.strip()
    if text.startswith("["):
        end = text.find("]")
        rest = text[end + 1 :] if end != -1 else ""
        return rest[1:] if rest.startswith(":") else None
    if text.count(":") == 1:  # more than one colon is a bare IPv6 literal, which carries no port
        return text.split(":", 1)[1]
    return None


def _port_problems(*, plan: bool) -> list[str]:
    """Return each configured port that is not a number, for PostgreSQL and (unless planning) Neo4j."""
    checks = [("POSTGRES_PORT", os.environ.get("POSTGRES_PORT", ""))]
    embedded = _embedded_port(os.environ.get("POSTGRES_HOST", ""))
    if embedded is not None:
        checks.append(("the port in POSTGRES_HOST", embedded if embedded.strip() else "(empty)"))
    if not plan:
        checks.append(("NEO4J_PORT", os.environ.get("NEO4J_PORT", "")))
    return [problem for name, value in checks if (problem := _port_problem(name, value))]


def target_problems(*, plan: bool) -> list[str]:
    """Return what must still be set before the command may touch a database; empty when it may run.

    A port that is not a number and a secret file that cannot be read are problems too: neither is
    replaced by a default, because that would act on a server the operator did not name.

    A run needs POSTGRES_HOST and NEO4J_HOST, and refuses the built-in password for either store
    unless GROOVEMAP_ALLOW_DEFAULT_PASSWORDS is enabled. --plan reads PostgreSQL only, so it needs
    POSTGRES_HOST and no password setting.
    """
    problems: list[str] = []
    hosts = ["POSTGRES_HOST"] if plan else ["POSTGRES_HOST", "NEO4J_HOST"]
    problems.extend(f"{name} is not set: set it to the host to act on" for name in hosts if not os.environ.get(name, "").strip())
    problems.extend(_port_problems(plan=plan))
    problems.extend(message for name, message in _SECRET_ERRORS if not plan or name.startswith("POSTGRES_"))
    if not plan and not _env_enabled(ALLOW_DEFAULT_PASSWORDS_ENV):
        for name, value in (("POSTGRES_PASSWORD", POSTGRES_PASSWORD), ("NEO4J_PASSWORD", NEO4J_PASSWORD)):
            if value == BUILT_IN_PASSWORD:
                problems.append(
                    f"{name} is unset or is the built-in default password: set {name} (or {name}_FILE), "
                    f"or set {ALLOW_DEFAULT_PASSWORDS_ENV}=1 to accept the default on a local development database"
                )
    return problems


def cli(argv: list[str] | None = None) -> NoReturn:
    """Parse the stable command interface and run the one-shot initializer."""
    parser = argparse.ArgumentParser(
        prog=SERVICE_NAME,
        description="Apply the GrooveMap PostgreSQL and Neo4j schemas.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--plan",
        action="store_true",
        help=(
            "connect to PostgreSQL read-only, print the statements the next run would send in order with every "
            "DROP marked, and exit without writing. Exit status 0: nothing is dropped; "
            f"{PLAN_EXIT_DROPS}: the plan drops something; 1: the plan could not be made, or the run would fail on column drift. Neo4j is not planned"
        ),
    )
    args = parser.parse_args(argv)
    problems = target_problems(plan=args.plan)
    if problems:
        for problem in problems:
            print(f"{SERVICE_NAME}: refusing to start: {problem}", file=sys.stderr)  # noqa: T201 -- operator-facing refusal
        raise SystemExit(2)
    raise SystemExit(asyncio.run(plan_main() if args.plan else main()))


if __name__ == "__main__":
    cli()
