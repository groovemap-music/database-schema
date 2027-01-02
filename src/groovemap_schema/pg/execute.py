"""How the schema's statements run: the per-statement executor, its lock bound, and the run tally."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from groovemap_schema.pg._sql import _definition_marker, _sql_literal, _trigger_marker


if TYPE_CHECKING:
    from collections.abc import Iterable


# The logger keeps the name the single module had, so log records and their filters do not move.
logger = logging.getLogger("groovemap_schema.postgres")


@dataclass
class SchemaRunCounts:
    """The one tally of a schema run: every step it reports lands in exactly one of three buckets.

    `succeeded` steps logged a `✅ Schema:` line, `failed` steps were attempted and did not work
    (or were refused), and `not_attempted` steps were never sent because the run stopped first (the
    schema-init lock could not be taken, or a statement could not get its lock). `total` is the sum,
    so `succeeded + failed + not_attempted == total` always holds. The vector, role, grant and
    extension steps are counted here too, because they log the same lines as the main statements.
    """

    succeeded: int = 0
    failed: int = 0
    not_attempted: int = 0

    @property
    def total(self) -> int:
        """Every step the run reports."""
        return self.succeeded + self.failed + self.not_attempted

    @property
    def unfinished(self) -> int:
        """Steps that did not complete (failed or never attempted); nonzero means the run exits nonzero."""
        return self.failed + self.not_attempted

    def summary(self) -> str:
        """The one summary line's counts."""
        return f"{self.succeeded} succeeded, {self.failed} failed, {self.not_attempted} not attempted (total: {self.total})"


async def _execute_schema_statements(cursor: Any, statements: Iterable[tuple[str, Any]], counts: SchemaRunCounts | None = None) -> tuple[int, int]:
    """Execute every statement, returning success and failure counts (also added to `counts` when given)."""
    success_count = 0
    failure_count = 0
    for name, statement in statements:
        try:
            await cursor.execute(_as_sent(statement))
            logger.info("✅ Schema: %s", name)
            success_count += 1
        except Exception as error:
            logger.error("❌ Failed to create schema object '%s': %s", name, error)
            failure_count += 1
    if counts is not None:
        counts.succeeded += success_count
        counts.failed += failure_count
    return success_count, failure_count


# ── Schema init under a long transaction ──
# `CREATE INDEX IF NOT EXISTS` takes SHARE on the table before it finds the index exists, and
# `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes ACCESS EXCLUSIVE before it finds the column, so
# a no-op init waited behind the rarity writer's one transaction (1.4-1.8 h on production), and the queued
# ALTER stalled every later reader of the table for the whole wait (measured 2.96 / 9.96 / 30.02 s
# for 3 / 10 / 30 s waits). Two controls, neither of which changes what the schema is:
#
# 1. A statement whose object already exists is not sent. One catalog read of the existing
#    indexes and columns (no relation lock) lets the init skip the two statement shapes above when
#    they would be no-ops. The same read covers a view or trigger whose stamp matches its definition and
#    a column whose `n_distinct` already holds the value (see `_VIEW_RE`), so a re-run against a
#    finished schema takes no lock on any table or view.
# 2. The statements that remain run under a session `lock_timeout`. A statement that cannot get its
#    lock in that time is retried after a pause, a bounded number of times, and then the init stops
#    and reports it. A queued lock request blocks later readers only until it times out, so a
#    reader stalls at most `lock_timeout` per attempt rather than for the other transaction's life.
SCHEMA_INIT_LOCK_TIMEOUT_MS = 2000
SCHEMA_INIT_LOCK_ATTEMPTS = 3
SCHEMA_INIT_LOCK_RETRY_PAUSE_S = 1.0
_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

_NOOP_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(?P<index>\w+)\s+ON\s+(?:ONLY\s+)?(?P<table>[\w.]+)",
    re.IGNORECASE,
)
# The extension-guarded trigram DO block (`_TRIGRAM_INDEX`): its only effect is one CREATE INDEX IF NOT
# EXISTS, so when that index exists the block is a no-op that would still take SHARE on the table.
_NOOP_TRIGRAM_DO_RE = re.compile(
    r"^\s*DO\s+\$(?P<tag>\w*)\$\s*BEGIN\s+IF\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+pg_extension\s+WHERE\s+extname\s*=\s*'pg_trgm'\s*\)\s+THEN\s+"
    r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+(?P<index>\w+)\s+ON\s+(?P<table>[\w.]+)\s+USING\s+GIN\b[^;]*;\s*END\s+IF;\s*END\s*\$(?P=tag)\$\s*$",
    re.IGNORECASE,
)
_NOOP_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>[\w.]+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(?P<column>\w+)\b",
    re.IGNORECASE,
)
# Anything after the column name that is not a plain column definition: a second clause, or any
# other ALTER TABLE action. Such a statement is always sent, never skipped.
_OTHER_ALTER_ACTION_RE = re.compile(
    r"\b(?:ADD|DROP|ALTER|RENAME|SET|ENABLE|DISABLE|VALIDATE|OWNER|INHERIT|CLUSTER|ATTACH|DETACH|REPLICA)\b", re.IGNORECASE
)
# A view or a trigger is declared with `CREATE OR REPLACE`, which takes ACCESS EXCLUSIVE on the view
# (or SHARE ROW EXCLUSIVE on the table) even when the definition is identical, so a rerun waited
# behind any open reader or writer. Each is stamped with a comment holding a digest of its definition
# when it is sent (`_as_sent`), and a rerun reads that comment from the catalog, no lock taken, and
# sends nothing when it matches. A relation with no stamp (every database before this guard) is sent
# once and stamped; a changed definition changes the digest and is sent again.
_VIEW_RE = re.compile(r"^\s*CREATE\s+OR\s+REPLACE\s+VIEW\s+(?P<view>[\w.]+)\s+AS\b", re.IGNORECASE)
_TRIGGER_RE = re.compile(r"^\s*CREATE\s+OR\s+REPLACE\s+TRIGGER\s+(?P<trigger>\w+)\b.*?\bON\s+(?P<table>[\w.]+)", re.IGNORECASE | re.DOTALL)
# `ALTER COLUMN ... SET (n_distinct = ...)` rewrites the column's options and takes SHARE UPDATE
# EXCLUSIVE, which a manual VACUUM or ANALYZE also holds. The server stores the option as text in
# `pg_attribute.attoptions`, so the probe compares that text.
_N_DISTINCT_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?P<table>[\w.]+)\s+ALTER\s+COLUMN\s+(?P<column>\w+)\s+SET\s*\(\s*n_distinct\s*=\s*(?P<value>-?[\d.]+)\s*\)\s*$",
    re.IGNORECASE,
)
_VIEW_MARKER_QUERY = "SELECT pg_catalog.obj_description(pg_catalog.to_regclass(%s), 'pg_class') = %s"
_TRIGGER_MARKER_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger WHERE tgrelid = pg_catalog.to_regclass(%s) AND tgname = %s "
    "AND NOT tgisinternal AND tgenabled IN ('O', 'A') AND pg_catalog.obj_description(oid, 'pg_trigger') = %s)"
)
_ATTRIBUTE_OPTION_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = pg_catalog.to_regclass(%s) "
    "AND attname = %s AND attnum > 0 AND NOT attisdropped AND %s = ANY (attoptions))"
)
_INDEX_EXISTS_QUERY = "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = pg_catalog.to_regclass(%s) AND relkind IN ('i', 'I'))"
_COLUMN_EXISTS_QUERY = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = pg_catalog.to_regclass(%s) "
    "AND attname = %s AND attnum > 0 AND NOT attisdropped)"
)


def _qualified(table: str) -> tuple[str, str]:
    schema, _, name = table.rpartition(".")
    return (schema or "public").lower(), name.lower()


def _noop_probe(statement: Any) -> tuple[str, tuple[str, ...]] | None:
    """Return the catalog probe that says whether a statement would be a no-op, or None.

    A view, a trigger and a column's `n_distinct` setting are read from the catalog too (see `_VIEW_RE`).
    Only a statement that does nothing but declare one index (CREATE INDEX IF NOT EXISTS, bare or inside the
    trigram DO block) or add one column (ADD COLUMN IF NOT EXISTS) has a probe. Anything else, including an ALTER TABLE with
    a second clause, has none and is always sent.
    """
    if not isinstance(statement, str):
        return None
    if match := _NOOP_INDEX_RE.match(statement):
        schema, _ = _qualified(match["table"])
        return _INDEX_EXISTS_QUERY, (f"{schema}.{match['index'].lower()}",)
    if match := _NOOP_TRIGRAM_DO_RE.match(statement):
        schema, _ = _qualified(match["table"])
        return _INDEX_EXISTS_QUERY, (f"{schema}.{match['index'].lower()}",)
    if (match := _NOOP_COLUMN_RE.match(statement)) and not _OTHER_ALTER_ACTION_RE.search(statement[match.end() :]):
        schema, table = _qualified(match["table"])
        return _COLUMN_EXISTS_QUERY, (f"{schema}.{table}", match["column"].lower())
    if match := _VIEW_RE.match(statement):
        schema, view = _qualified(match["view"])
        return _VIEW_MARKER_QUERY, (f"{schema}.{view}", _definition_marker("view", statement))
    if match := _TRIGGER_RE.match(statement):
        schema, table = _qualified(match["table"])
        return _TRIGGER_MARKER_QUERY, (f"{schema}.{table}", match["trigger"].lower(), _trigger_marker(statement))
    if match := _N_DISTINCT_RE.match(statement):
        schema, table = _qualified(match["table"])
        return _ATTRIBUTE_OPTION_QUERY, (f"{schema}.{table}", match["column"].lower(), f"n_distinct={match['value']}")
    return None


def _as_sent(statement: Any) -> Any:
    """Return the statement to send: a view or a trigger gets its stamp in the same transaction.

    The stamp is what `_noop_probe` reads on the next run. It goes in the same simple-query
    message as the statement, so a definition is never in place without its stamp, and a stamp is
    never in place without its definition.
    """
    if not isinstance(statement, str):
        return statement
    if match := _VIEW_RE.match(statement):
        marker = _definition_marker("view", statement)
        return f"{statement.rstrip().rstrip(';')};\nCOMMENT ON VIEW {match['view']} IS {_sql_literal(marker)}"
    if match := _TRIGGER_RE.match(statement):
        marker = _trigger_marker(statement)
        return f"{statement.rstrip().rstrip(';')};\nCOMMENT ON TRIGGER {match['trigger']} ON {match['table']} IS {_sql_literal(marker)}"
    return statement


async def _is_noop_statement(cursor: Any, statement: Any) -> bool:
    """Return whether the statement would only re-declare an object that exists right now.

    The probe runs immediately before the statement it guards, so a DROP earlier in the same init
    (a hash-index or key migration that retires an index a later CREATE INDEX recreates) is seen.
    It reads the catalog and takes no lock on any table. A probe that fails means "send it".
    """
    probe = _noop_probe(statement)
    if probe is None:
        return False
    query, params = probe
    try:
        await cursor.execute(query, params)
        row = await cursor.fetchone()
    except Exception:
        return False
    return bool(row and row[0] is True)


async def _execute_schema_statements_bounded(
    cursor: Any,
    statements: Iterable[tuple[str, Any]],
    *,
    lock_timeout_ms: int,
    attempts: int,
    retry_pause_s: float,
    counts: SchemaRunCounts | None = None,
) -> tuple[int, int]:
    """Execute the statements under a lock timeout, skipping no-ops and stopping when blocked.

    Returns success and failure counts. A statement that times out waiting for a lock is retried up
    to `attempts` times; if it still cannot run, the init stops because the rest would wait on the
    same transaction. The returned failure count includes the statements never attempted (callers
    that only need "did it all apply" read it that way); `counts`, when given, records them apart as
    `not_attempted`, and the statement that hit the lock as failed. Any other error is logged and
    counted, and the init carries on, exactly as `_execute_schema_statements` does.
    """
    pending = list(statements)
    success_count = 0
    failure_count = 0
    if counts is None:
        counts = SchemaRunCounts()
    for position, (name, statement) in enumerate(pending):
        if await _is_noop_statement(cursor, statement):
            logger.info("✅ Schema: %s (already present, not re-sent)", name)
            success_count += 1
            counts.succeeded += 1
            continue
        for attempt in range(1, attempts + 1):
            try:
                await cursor.execute(_as_sent(statement))
            except Exception as error:
                if getattr(error, "sqlstate", None) != _LOCK_NOT_AVAILABLE_SQLSTATE:
                    logger.error("❌ Failed to create schema object '%s': %s", name, error)
                    failure_count += 1
                    counts.failed += 1
                    break
                if attempt < attempts:
                    logger.warning(
                        "⏳ Schema: %s could not get its lock within %d ms (attempt %d of %d); retrying",
                        name,
                        lock_timeout_ms,
                        attempt,
                        attempts,
                    )
                    await asyncio.sleep(retry_pause_s)
                    continue
                skipped = len(pending) - position - 1
                logger.error(
                    "❌ Schema init stopped at '%s': it waited %d x %d ms for a lock held by another transaction "
                    "(typically a long-running writer such as the rarity job, which holds a transaction on the object "
                    "this statement changes); %d later statement(s) were not attempted. Re-run the init when "
                    "that transaction has ended; see docs/architecture/initializer.md, 'Schema init and a running rarity job'.",
                    name,
                    attempts,
                    lock_timeout_ms,
                    skipped,
                )
                counts.failed += 1
                counts.not_attempted += skipped
                return success_count, failure_count + 1 + skipped
            else:
                logger.info("✅ Schema: %s", name)
                success_count += 1
                counts.succeeded += 1
                break
    return success_count, failure_count
