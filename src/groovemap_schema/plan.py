"""Read-only plan of what the next schema-init would send to PostgreSQL (`database-schema --plan`).

The plan walks the same `_schema_statements()` the initializer applies and asks the catalog the
same "already present" questions, so it never carries a second copy of the SQL. It runs inside a
read-only transaction: the server refuses any write with SQLSTATE 25006, so nothing can change
even if a statement is misjudged. Each statement lands in one of three groups:

* **Probed.** `CREATE INDEX`/`ADD COLUMN IF NOT EXISTS` use the apply path's own probe
  (`_noop_probe`); `CREATE TABLE`/`SCHEMA`/`EXTENSION IF NOT EXISTS` and `DROP ... IF EXISTS` get a
  sibling probe here. The statement is listed when the probe says it would change something.
* **Guarded blocks** (`DO $$ ... $$`, the migrations). Each runs under a savepoint in the read-only
  transaction. A guard that finds nothing to do succeeds, and the block is not listed. A guard
  that goes on to write is stopped by the server with 25006, and the block is listed. A block that
  fails for another reason (it reads a table an earlier statement would create) is listed as
  depending on an earlier statement, and is never counted as a drop.
* **Re-declarations** (`CREATE OR REPLACE`, `GRANT`, `COMMENT`, ...). They have no probe and are sent on
  every run whether or not anything changed, so they are counted, not listed.

Every probe reads the catalog as it is now, so a later statement is judged as if the earlier ones had
not run. That is exact for a database that is up to date or one release behind, and a lower bound for
a database further behind.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import psycopg

from groovemap_schema.declared_columns import (
    Drift,
    compare_columns,
    is_newer,
    load_declared_columns,
    read_catalog_shape,
    read_installed_extensions,
)
from groovemap_schema.postgres import (
    _PREPROVISIONED_EXTENSION_STATEMENT_NAMES,
    _guard_retired_table_drops,
    _noop_probe,
    _package_version,
    _read_newest_applied_version,
    _schema_statements,
)


if TYPE_CHECKING:
    from collections.abc import Iterable

# Exit status of `database-schema --plan` when the plan would drop something. Zero means nothing is
# dropped (either nothing at all would be sent, or only additions), one is any failure. Two is
# argparse's, so it is not used.
PLAN_EXIT_DROPS = 3
# Exit status of `--plan` when it could not be made, or when the run would fail on column drift.
PLAN_EXIT_FAILS = 1

_READ_ONLY_SQLSTATE = "25006"

_RELATION_EXISTS_QUERY = "SELECT pg_catalog.to_regclass(%s) IS NOT NULL"
_SCHEMA_EXISTS_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %s)"
_EXTENSION_EXISTS_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = %s)"

_CREATE_TABLE_RE = re.compile(r"^\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+IF\s+NOT\s+EXISTS\s+(?P<name>[\w.]+)", re.IGNORECASE)
_CREATE_SCHEMA_RE = re.compile(r"^\s*CREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\s+(?P<name>\w+)\s*;?\s*$", re.IGNORECASE)
_CREATE_EXTENSION_RE = re.compile(r"^\s*CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+(?P<name>\w+)\s*;?\s*$", re.IGNORECASE)
_DROP_RELATION_RE = re.compile(
    r"^\s*DROP\s+(?P<kind>TABLE|INDEX|VIEW|MATERIALIZED\s+VIEW|SEQUENCE)\s+IF\s+EXISTS\s+(?P<name>[\w.]+)\s*(?:CASCADE|RESTRICT)?\s*;?\s*$",
    re.IGNORECASE,
)
_SQL_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_LEADING_VERB_RE = re.compile(r"^\s*(\w+)")
_DESTRUCTIVE_TOKEN_RE = re.compile(r"\b(DROP|TRUNCATE|DELETE\s+FROM)\b", re.IGNORECASE)
# A trigger is replaced by dropping it and creating it again in the same block: no data is involved.
_DROP_TRIGGER_RE = re.compile(r"\bDROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?(?P<name>\w+)\s+ON\s+[\w.]+\s*;?", re.IGNORECASE)
_CREATE_TRIGGER_STATEMENT_RE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\b[^;]*;?", re.IGNORECASE)
_CREATE_TRIGGER_RE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+(?P<name>\w+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class PlannedStatement:
    """One statement the next run would send."""

    name: str
    statement: str
    # The destructive keyword (DROP, TRUNCATE, DELETE), or None for an addition.
    destructive: str | None = None
    # Why it is listed: what the probe or guard found.
    reason: str = ""
    # True when the initializer would refuse it (a retired table that still holds rows).
    blocked: bool = False
    # True when it drops a trigger only to create it again. Nothing is lost, so it is not a drop.
    replaces: bool = False


@dataclass
class SchemaPlan:
    """What the next schema-init would send, in order, and how many statements it would not."""

    statements: list[PlannedStatement] = field(default_factory=list)
    total: int = 0
    already_present: int = 0
    redeclared: int = 0
    # Differences between the declared columns and the catalog that the run would end on (and exit 1).
    drift: list[str] = field(default_factory=list)

    @property
    def drops(self) -> list[PlannedStatement]:
        """The planned statements that destroy something and would actually run."""
        return [item for item in self.statements if item.destructive and not item.blocked]

    @property
    def blocked(self) -> list[PlannedStatement]:
        """The planned drops the initializer would refuse unless the operator allows them."""
        return [item for item in self.statements if item.blocked]


def destructive_keyword(statement: str) -> str | None:
    """Return DROP, TRUNCATE or DELETE when running the statement can destroy data or objects.

    A statement that starts with one of those is destructive. A `DO` block or an `ALTER` is
    destructive when its text holds one (`ALTER TABLE ... DROP COLUMN`, a migration that retires a
    view): conservative, since a `DO` block drops only on the branch its guard selects. A function
    or trigger definition is not, whatever its body says: defining it runs nothing.
    """
    text = _SQL_COMMENT_RE.sub(" ", statement)
    verb = _LEADING_VERB_RE.match(text)
    first = verb.group(1).upper() if verb else ""
    if first in {"DROP", "TRUNCATE", "DELETE"}:
        return first
    if first in {"DO", "ALTER"} and (token := _DESTRUCTIVE_TOKEN_RE.search(_without_replaced_triggers(text))):
        return token.group(1).split()[0].upper()
    return None


def _recreated_triggers(text: str) -> set[str]:
    """Return the names of triggers the text both drops and creates again."""
    created = {match["name"].lower() for match in _CREATE_TRIGGER_RE.finditer(text)}
    return {match["name"].lower() for match in _DROP_TRIGGER_RE.finditer(text)} & created


def _without_replaced_triggers(text: str) -> str:
    """Return TEXT without the `DROP TRIGGER` of a trigger it creates again, and without the trigger definitions.

    That drop loses no data, and defining a trigger runs nothing, whatever its event says
    (`AFTER TRUNCATE` is not a truncate).
    """
    recreated = _recreated_triggers(text)
    text = _DROP_TRIGGER_RE.sub(lambda match: " " if match["name"].lower() in recreated else match.group(0), text)
    return _CREATE_TRIGGER_STATEMENT_RE.sub(" ", text)


_DO_BLOCK_RE = re.compile(r"^\s*DO\b", re.IGNORECASE)


def _would_send_probe(statement: str) -> tuple[str, tuple[str, ...], bool] | None:
    """Return (query, params, send_when) for a statement with a catalog probe, or None.

    `send_when` is the probe's answer on which the statement would be sent: False for the
    `IF NOT EXISTS` forms (sent while the object is absent), True for `DROP ... IF EXISTS`.

    A `DO` block has none here, even one the apply path can skip (the trigram index block): it runs
    as a guarded block, which also asks its own guard, so a block whose guard finds nothing to do
    (no `pg_trgm`) is not listed as creating an index it would not create.
    """
    if _DO_BLOCK_RE.match(statement):
        return None
    if (noop := _noop_probe(statement)) is not None:
        return noop[0], noop[1], False
    if match := _CREATE_TABLE_RE.match(statement):
        return _RELATION_EXISTS_QUERY, (_relation(match["name"]),), False
    if match := _CREATE_SCHEMA_RE.match(statement):
        return _SCHEMA_EXISTS_QUERY, (match["name"].lower(),), False
    if match := _CREATE_EXTENSION_RE.match(statement):
        return _EXTENSION_EXISTS_QUERY, (match["name"].lower(),), False
    if match := _DROP_RELATION_RE.match(statement):
        return _RELATION_EXISTS_QUERY, (_relation(match["name"]),), True
    return None


def _relation(name: str) -> str:
    schema, _, relation = name.rpartition(".")
    return f"{(schema or 'public').lower()}.{relation.lower()}"


async def _probe(cursor: Any, query: str, params: tuple[str, ...]) -> bool | None:
    """Return the probe's answer, or None when it could not be asked (the statement then counts as sent)."""
    await cursor.execute("SAVEPOINT plan_probe")
    try:
        await cursor.execute(query, params)
        row = await cursor.fetchone()
    except psycopg.Error:
        await _rollback_to_savepoint(cursor)
        return None
    await cursor.execute("RELEASE SAVEPOINT plan_probe")
    return bool(row and row[0] is True)


async def _rollback_to_savepoint(cursor: Any) -> None:
    await cursor.execute("ROLLBACK TO SAVEPOINT plan_probe")


_CONTEXT_LINE_RE = re.compile(r"\bline (\d+) at\b")
_DOLLAR_TAG_RE = re.compile(r"\$(?P<tag>\w*)\$")
# A lock changes nothing, and a CREATE OR REPLACE is a re-declaration, which the plan counts but does
# not list when it stands alone; inside a block it is treated the same way.
_LOCK_TABLE_RE = re.compile(r"^\s*(?:LOCK\s+TABLE|CREATE\s+OR\s+REPLACE)\b", re.IGNORECASE)
# The most no-op statements one block may hold before the plan gives up and lists it.
_MAX_NEUTRALISED = 20


def _statement_at(body: str, error: psycopg.Error) -> tuple[str, str] | None:
    """Return (statement, body with that statement replaced by NULL) for the line the server stopped on.

    PL/pgSQL reports the line of the failing statement relative to the block's body, which starts
    right after the opening dollar quote. The statement runs from that line to the next semicolon.
    """
    context = getattr(getattr(error, "diag", None), "context", None) or ""
    line = _CONTEXT_LINE_RE.search(context)
    opening = _DOLLAR_TAG_RE.search(body)
    if line is None or opening is None:
        return None
    start = opening.end()
    offset = start
    for _ in range(int(line.group(1)) - 1):
        newline = body.find("\n", offset)
        if newline < 0:
            return None
        offset = newline + 1
    end = body.find(";", offset)
    if end < 0:
        return None
    statement = body[offset:end].strip()
    return statement, f"{body[:offset]}NULL{body[end:]}"


async def _is_noop_write(cursor: Any, statement: str) -> bool:
    """Return whether a statement the read-only fence stopped would, at run time, change nothing.

    A lock or a CREATE OR REPLACE is not a change. Otherwise the statement must have a probe and the probe must say its
    object is already as the statement leaves it (an `IF NOT EXISTS` object present, a `DROP IF
    EXISTS` object absent). Anything else is a real write.
    """
    if _LOCK_TABLE_RE.match(statement):
        return True
    if (probe := _would_send_probe(statement)) is None:
        return False
    query, params, send_when = probe
    answer = await _probe(cursor, query, params)
    return answer is not None and answer is not send_when


async def _run_guarded_block(cursor: Any, statement: str) -> tuple[str | None, str | None]:
    """Run a `DO` block under a savepoint in the read-only transaction; say what it would have done.

    The server refuses a write in a read-only transaction before it looks at the object, so a block
    holding an unconditional `DROP INDEX IF EXISTS` or `CREATE INDEX IF NOT EXISTS` stops there even
    when it would change nothing. Each such statement is asked of the catalog with the same probe the
    plain statements use; when it would be a no-op it is replaced by NULL and the block runs again, so
    the guards after it are still evaluated.

    Returns (outcome, stopped_at): outcome is None when the block would write nothing, "writes" when
    it would (stopped_at is the statement the server stopped on, when known), and "depends" when
    it fails for another reason, such as reading a table an earlier statement would create.
    """
    body = statement
    for _ in range(_MAX_NEUTRALISED):
        await cursor.execute("SAVEPOINT plan_probe")
        try:
            await cursor.execute(body)
        except psycopg.Error as error:
            await _rollback_to_savepoint(cursor)
            if getattr(error, "sqlstate", None) != _READ_ONLY_SQLSTATE:
                return "depends", None
            stopped = _statement_at(body, error)
            if stopped is None:
                return "writes", None
            if not await _is_noop_write(cursor, stopped[0]):
                return "writes", stopped[0]
            body = stopped[1]
            continue
        # Rolled back, not released: RELEASE keeps the locks the block took (SHARE ROW EXCLUSIVE on a
        # table it would have re-declared), and the plan would hold them until it ended.
        await _rollback_to_savepoint(cursor)
        return None, None
    return "writes", None


async def _assert_read_only(cursor: Any) -> None:
    """Refuse to plan on a connection that could write: this is the plan's one safety belt."""
    await cursor.execute("SHOW transaction_read_only")
    row = await cursor.fetchone()
    if not (row and row[0] == "on"):
        raise RuntimeError("the plan needs a read-only transaction; refusing to run on a writable one")


async def plan_postgres_schema(
    cursor: Any,
    *,
    preprovisioned: bool = False,
    allow_retired_drop: bool = False,
    statements: Iterable[tuple[str, Any]] | None = None,
) -> SchemaPlan:
    """Return what the next PostgreSQL schema-init would send, without writing anything.

    `cursor` must belong to a read-only transaction; anything else raises before a statement is
    read. `statements` defaults to `_schema_statements()`, the list the initializer applies.
    """
    await _assert_read_only(cursor)
    await cursor.execute("SET LOCAL lock_timeout = '2000ms'")
    pending = list(_schema_statements() if statements is None else statements)
    if preprovisioned:
        pending = [item for item in pending if item[0] not in _PREPROVISIONED_EXTENSION_STATEMENT_NAMES]
    kept, _refused = await _guard_retired_table_drops(cursor, pending, allow_retired_drop=allow_retired_drop)
    kept_names = {name for name, _statement in kept}

    plan = SchemaPlan(total=len(pending))
    for name, statement in pending:
        refused = name not in kept_names
        text = statement if isinstance(statement, str) else str(statement)
        destructive = destructive_keyword(text)
        reason = ""
        if probe := _would_send_probe(text):
            query, params, send_when = probe
            answer = await _probe(cursor, query, params)
            if answer is not None and answer is not send_when:
                plan.already_present += 1
                continue
            reason = "present, would be dropped" if send_when else "missing, would be created"
            if answer is None:
                reason = "could not be probed, would be sent"
        elif _DO_BLOCK_RE.match(text):
            outcome, stopped_at = await _run_guarded_block(cursor, text)
            if outcome is None:
                plan.already_present += 1
                continue
            if outcome == "depends":
                destructive = None
                reason = "depends on an object an earlier statement would create"
            else:
                reason = f"its guard finds work to do, first at: {_one_line(stopped_at, 70)}" if stopped_at else "its guard finds work to do"
        else:
            plan.redeclared += 1
            continue
        plan.statements.append(
            PlannedStatement(
                name=name,
                statement=text,
                destructive=destructive,
                reason=reason,
                blocked=refused,
                replaces=destructive is None and bool(_recreated_triggers(_SQL_COMMENT_RE.sub(" ", text))),
            )
        )
    return plan


async def planned_drift(cursor: Any, plan: SchemaPlan | None = None) -> list[str]:
    """Return the declared-column differences the run would fail on; the check only reads the catalog.

    A missing table or column is left out: the statements the plan lists create it, and a run checks the
    columns after them. A database a newer package already applied is left out too: its drift is only
    a warning in a run. So is a column one of the listed statements changes (`ALTER COLUMN ... TYPE`,
    `SET NOT NULL`, `DROP NOT NULL`, `SET DEFAULT`, `DROP DEFAULT`, found in the statements' own text,
    inside a migration block too): the run repairs it, so only drift nothing in the plan repairs is reported.
    """
    # A failed read aborts the transaction, so each read has its own savepoint: a database with no version
    # table yet (a release before it, or a new one) has nothing applied, and is checked all the same.
    await cursor.execute("SAVEPOINT plan_probe")
    newest = await _read_newest_applied_version(cursor)
    if newest is None:
        await _rollback_to_savepoint(cursor)
    else:
        await cursor.execute("RELEASE SAVEPOINT plan_probe")
    if newest is not None and is_newer(newest, _package_version()):
        return []
    declared = load_declared_columns()
    await cursor.execute("SAVEPOINT plan_probe")
    try:
        catalog, keys, indexes = await read_catalog_shape(cursor, sorted({name.split(".", 1)[0] for name in declared}))
        installed = await read_installed_extensions(cursor)
    except psycopg.Error:
        await _rollback_to_savepoint(cursor)
        return []
    await cursor.execute("RELEASE SAVEPOINT plan_probe")
    mismatches, _undeclared = compare_columns(declared, catalog, installed, keys, indexes)
    repaired = _columns_altered_by(plan.statements) if plan is not None else set()
    text = _statements_text(plan.statements) if plan is not None else ""
    return [
        str(drift)
        for drift in mismatches
        if drift.problem not in {"table is missing", "column is missing"}
        and (drift.relation, drift.column) not in repaired
        and not _repaired_by_text(drift, text)
    ]


_ADD_KEY_RE = re.compile(r"\bADD\s+(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY)\b", re.IGNORECASE)


def _statements_text(statements: Iterable[PlannedStatement]) -> str:
    return "\n".join(_SQL_COMMENT_RE.sub(" ", item.statement) for item in statements)


def _repaired_by_text(drift: Drift, text: str) -> bool:
    """Whether a listed statement builds the missing index, or adds a key to the table, so the run repairs it."""
    if drift.column is not None:
        return False
    if drift.problem.startswith("index ") and " is missing" in drift.problem:
        name = drift.problem.split()[1]
        return re.search(rf"\bINDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:\w+\.)?{re.escape(name)}\b", text, re.IGNORECASE) is not None
    if drift.problem.startswith("key ") and drift.problem.endswith(" is missing"):
        table = re.escape(drift.relation.split(".", 1)[1])
        return any(_ADD_KEY_RE.search(chunk) and re.search(rf"\b{table}\b", chunk) for chunk in text.split(";"))
    return False


_ALTER_COLUMN_RE = re.compile(
    r"\bALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>[\w.]+)\s+ALTER\s+COLUMN\s+(?P<column>\w+)\s+"
    r"(?:(?:SET\s+DATA\s+)?TYPE|SET\s+NOT\s+NULL|DROP\s+NOT\s+NULL|SET\s+DEFAULT|DROP\s+DEFAULT)\b",
    re.IGNORECASE,
)


def _columns_altered_by(statements: Iterable[PlannedStatement]) -> set[tuple[str, str | None]]:
    """Return the (relation, column) pairs that the listed statements change, read from their text."""
    altered: set[tuple[str, str | None]] = set()
    for item in statements:
        for match in _ALTER_COLUMN_RE.finditer(_SQL_COMMENT_RE.sub(" ", item.statement)):
            table = match["table"].lower()
            altered.add((table if "." in table else f"public.{table}", match["column"].lower()))
    return altered


def _one_line(statement: str, limit: int = 100) -> str:
    text = " ".join(_SQL_COMMENT_RE.sub(" ", statement).split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def render_plan(plan: SchemaPlan, *, database: str) -> str:
    """Format the plan for the terminal: one line per statement, each destructive one marked, then a summary."""
    lines = [f"database-schema plan for PostgreSQL database {database!r} (read-only; nothing is written)", ""]
    for number, item in enumerate(plan.statements, start=1):
        if item.blocked:
            marker = "BLOCKED"
        elif item.destructive:
            marker = f"!! {item.destructive}"
        elif item.replaces:
            marker = "replace"
        else:
            marker = "   add"
        lines.append(f"{number:>4}. [{marker}] {item.name}")
        lines.append(f"        {_one_line(item.statement)}")
        if item.reason:
            lines.append(f"        ({item.reason})")
        if item.blocked:
            lines.append("        refused: it still holds rows; set POSTGRES_ALLOW_RETIRED_DROP=true to allow it")
    if plan.statements:
        lines.append("")
    drops = plan.drops
    lines.append(
        f"summary: {len(plan.statements)} statement(s) would be sent: {len(drops)} drop(s), "
        f"{len(plan.blocked)} blocked, {len(plan.statements) - len(drops) - len(plan.blocked)} other; "
        f"{plan.already_present} already present; {plan.redeclared} re-declaration(s) (CREATE OR REPLACE, GRANT, ...) "
        f"re-sent on every run and not listed; {plan.total} statement(s) in all"
    )
    if plan.drift:
        lines.append("")
        lines.extend(f"schema drift: {drift}" for drift in plan.drift)
        lines.append(f"exit status {PLAN_EXIT_FAILS}: the run would fail on {len(plan.drift)} column drift(s) the statements do not repair")
    elif drops:
        lines.append(f"exit status {PLAN_EXIT_DROPS}: the plan drops {len(drops)} object(s)")
    return "\n".join(lines)
