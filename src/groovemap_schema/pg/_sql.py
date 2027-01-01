"""SQL rendering helpers shared by more than one area: literals and guarded trigger blocks."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable


def _sql_literal(value: str) -> str:
    """Return VALUE as a single-quoted SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def _trigger_marker(create: str) -> str:
    """Return the marker stored as a trigger's comment: a digest of its normalised CREATE text.

    A guard that counts triggers cannot see a changed definition. The marker can: it moves with
    the definition (a function, a column list, a timing, a WHEN clause), not with whitespace.
    """
    return "gm-trigger:" + hashlib.sha256(" ".join(create.split()).encode()).hexdigest()[:16]


def _definition_marker(kind: str, create: str) -> str:
    """Return the marker stored as a view's comment: a digest of its normalised CREATE text."""
    return f"gm-{kind}:" + hashlib.sha256(" ".join(create.split()).encode()).hexdigest()[:16]


def _guarded_triggers(relation: str, triggers: Iterable[tuple[str, str]], *, tag: str, lock_timeout: str | None = None) -> str:
    """Return a DO block that makes RELATION's triggers the wanted ones, replacing only those that differ.

    TRIGGERS is (name, `CREATE TRIGGER ...;`) in creation order. Each is stamped with
    `COMMENT ON TRIGGER` carrying `_trigger_marker` of its definition, and the block compares
    that marker, not how many triggers exist: a missing trigger, one from an older release, and
    one with no marker (every database before this guard) are all replaced, each by DROP
    TRIGGER IF EXISTS and CREATE in this block's one transaction; the rest are left alone. When
    nothing differs the block returns before taking any lock, so a reapply costs no lock. It
    reports the replaced names as a notice.
    """
    wanted = list(triggers)
    values = ", ".join(f"({_sql_literal(name)}, {_sql_literal(_trigger_marker(create))})" for name, create in wanted)
    timeout = f"    SET LOCAL lock_timeout = {_sql_literal(lock_timeout)};\n" if lock_timeout else ""
    replacements = "\n".join(
        f"""    IF {_sql_literal(name)} = ANY (stale) THEN
        DROP TRIGGER IF EXISTS {name} ON {relation};
        {create}
        COMMENT ON TRIGGER {name} ON {relation} IS {_sql_literal(_trigger_marker(create))};
    END IF;"""
        for name, create in wanted
    )
    return f"""DO ${tag}$
DECLARE
    stale text[];
BEGIN
    SELECT pg_catalog.array_agg(wanted.name ORDER BY wanted.name) INTO stale
    FROM (VALUES {values}) AS wanted(name, marker)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger AS existing
        WHERE existing.tgrelid = {_sql_literal(relation)}::pg_catalog.regclass AND existing.tgname = wanted.name
          AND NOT existing.tgisinternal AND existing.tgenabled IN ('O', 'A')
          AND pg_catalog.obj_description(existing.oid, 'pg_trigger') = wanted.marker
    );
    IF stale IS NULL THEN
        RETURN;
    END IF;
{timeout}{replacements}
    RAISE NOTICE '% capture triggers replaced: %', {_sql_literal(relation)}, stale;
END
${tag}$
"""  # noqa: S608 -- composed of module constants only
