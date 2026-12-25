"""Compare the columns the schema declares with the columns a database actually has.

Every PostgreSQL statement is idempotent (`IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `CREATE OR
REPLACE`), so a rerun skips an object that exists, whatever shape it has now. A column whose type,
nullability or default was changed by hand (or by a half-finished migration) therefore survived
every later init, and the init still exited 0. Deployment reads that exit status as "the database
matches this schema", so after the apply the initializer reads the catalog and compares every
declared column with it (gm-database-schema-b7rw).

The declared shape is `declared_columns.json`, a snapshot of the catalog a clean apply builds,
packaged with this module. It is written from a real engine, not parsed from the SQL, because the
final shape of a column is the result of every statement that touches it. The integration tier
proves the snapshot and the statements agree: a fresh apply must build exactly these relations and
columns. After a schema change, regenerate it with

    UPDATE_DECLARED_COLUMNS=1 INTEGRATION_TESTS=tests/integration/test_declared_columns.py just test-integration

Only tables are compared (views are replaced on every init), and only relations the snapshot
names: a relation another owner creates, a partition, or an extension's own table is not this
schema's to judge.
"""

from __future__ import annotations

import json
import logging
import re
from functools import cache
from importlib import resources
from typing import Any, NamedTuple


logger = logging.getLogger(__name__)

DECLARED_COLUMNS_RESOURCE = "declared_columns.json"

# Rendered with only pg_catalog and public on the search_path, so a type or a default naming an
# object outside them is schema-qualified the same way on every database, whatever search_path the
# connecting role has.
CATALOG_SEARCH_PATH = "pg_catalog, public"

# Every column of every ordinary or partitioned table in the given schemas, excluding partitions
# (their columns are the parent's), temporary tables and tables an extension owns.
CATALOG_COLUMNS_QUERY = """
SELECT n.nspname, c.relname, a.attname,
       pg_catalog.format_type(a.atttypid, a.atttypmod),
       a.attnotnull,
       pg_catalog.pg_get_expr(d.adbin, d.adrelid),
       a.attidentity::text,
       a.attgenerated::text
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p')
  AND NOT c.relispartition
  AND c.relpersistence <> 't'
  AND n.nspname = ANY(%s)
  AND NOT EXISTS (
      SELECT 1 FROM pg_catalog.pg_depend e
      WHERE e.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND e.objid = c.oid AND e.deptype = 'e'
  )
ORDER BY n.nspname, c.relname, a.attnum
"""
INSTALLED_EXTENSIONS_QUERY = "SELECT extname FROM pg_catalog.pg_extension"
_CURRENT_SEARCH_PATH_QUERY = "SELECT pg_catalog.current_setting('search_path')"
_SET_SEARCH_PATH_QUERY = "SELECT pg_catalog.set_config('search_path', %s, false)"

_IDENTITY = {"": None, "a": "always", "d": "by default"}
_GENERATED = {"": None, "s": "stored", "v": "virtual"}


class ColumnShape(NamedTuple):
    """What the comparison holds a column to: its type, nullability and default."""

    type: str
    not_null: bool
    default: str | None = None
    identity: str | None = None  # "always" or "by default" for an identity column
    generated: str | None = None  # "stored" or "virtual" for a generated column; `default` is its expression


class DeclaredRelation(NamedTuple):
    columns: dict[str, ColumnShape]
    requires_extension: str | None = None  # absent from the catalog is expected while this extension is


class Drift(NamedTuple):
    """One difference between the declaration and the catalog."""

    relation: str
    column: str | None
    problem: str

    def __str__(self) -> str:
        where = self.relation if self.column is None else f"{self.relation}.{self.column}"
        return f"{where}: {self.problem}"


Catalog = dict[str, dict[str, ColumnShape]]


def _shape_from_json(raw: dict[str, Any]) -> ColumnShape:
    return ColumnShape(
        type=str(raw["type"]),
        not_null=bool(raw["not_null"]),
        default=raw.get("default"),
        identity=raw.get("identity"),
        generated=raw.get("generated"),
    )


def parse_declared_columns(document: dict[str, Any]) -> dict[str, DeclaredRelation]:
    """Turn the snapshot's JSON into declared relations."""
    relations: dict[str, DeclaredRelation] = {}
    for name, raw in document["relations"].items():
        columns = {column: _shape_from_json(shape) for column, shape in raw["columns"].items()}
        if not columns:
            raise ValueError(f"{name} declares no columns")
        relations[name] = DeclaredRelation(columns, raw.get("requires_extension"))
    if not relations:
        raise ValueError("the snapshot declares no relations")
    return relations


@cache
def load_declared_columns() -> dict[str, DeclaredRelation]:
    """Read the packaged snapshot of the declared columns."""
    text = resources.files("groovemap_schema").joinpath(DECLARED_COLUMNS_RESOURCE).read_text(encoding="utf-8")
    return parse_declared_columns(json.loads(text))


def _shape_to_json(shape: ColumnShape) -> dict[str, Any]:
    raw: dict[str, Any] = {"type": shape.type, "not_null": shape.not_null, "default": shape.default}
    if shape.identity is not None:
        raw["identity"] = shape.identity
    if shape.generated is not None:
        raw["generated"] = shape.generated
    return raw


def render_declared_columns(relations: dict[str, DeclaredRelation]) -> str:
    """Write the snapshot one column per line, so a schema change shows as a readable diff."""
    lines = [
        "{",
        '  "comment": "Generated from a clean apply; do not edit. See groovemap_schema/declared_columns.py for how to regenerate it.",',
        '  "relations": {',
    ]
    for index, name in enumerate(sorted(relations)):
        relation = relations[name]
        lines.append(f"    {json.dumps(name)}: {{")
        if relation.requires_extension is not None:
            lines.append(f'      "requires_extension": {json.dumps(relation.requires_extension)},')
        lines.append('      "columns": {')
        columns = list(relation.columns.items())
        for position, (column, shape) in enumerate(columns):
            comma = "," if position < len(columns) - 1 else ""
            lines.append(f"        {json.dumps(column)}: {json.dumps(_shape_to_json(shape))}{comma}")
        lines.append("      }")
        lines.append("    }" + ("," if index < len(relations) - 1 else ""))
    lines.extend(["  }", "}", ""])
    return "\n".join(lines)


def catalog_from_rows(rows: list[tuple[Any, ...]]) -> Catalog:
    """Group the rows of `CATALOG_COLUMNS_QUERY` by qualified relation name, in column order."""
    catalog: Catalog = {}
    for schema, relation, column, type_name, not_null, default, identity, generated in rows:
        catalog.setdefault(f"{schema}.{relation}", {})[column] = ColumnShape(
            type=type_name,
            not_null=bool(not_null),
            default=default,
            identity=_IDENTITY.get(identity or "", identity),
            generated=_GENERATED.get(generated or "", generated),
        )
    return catalog


def _describe_default(shape: ColumnShape) -> str:
    if shape.generated is not None:
        return f"GENERATED ALWAYS AS ({shape.default}) {shape.generated.upper()}"
    if shape.identity is not None:
        return f"GENERATED {shape.identity.upper()} AS IDENTITY"
    return "no default" if shape.default is None else f"DEFAULT {shape.default}"


def compare_columns(declared: dict[str, DeclaredRelation], catalog: Catalog, installed_extensions: set[str]) -> tuple[list[Drift], list[Drift]]:
    """Return (mismatches, undeclared): what fails the init, and what is only reported.

    A declared relation or column that is missing, or a column whose type, nullability or default
    differs, is a mismatch. A missing relation that needs an extension the database does not have is
    expected (the init skips it with a logged reason) and is neither. A column the catalog has but
    the declaration does not is reported only: a newer schema version or another owner may have
    added it, and leaving it is the additive-change policy.
    """
    mismatches: list[Drift] = []
    undeclared: list[Drift] = []
    for name in sorted(declared):
        relation = declared[name]
        actual = catalog.get(name)
        if actual is None:
            if relation.requires_extension is None or relation.requires_extension in installed_extensions:
                mismatches.append(Drift(name, None, "table is missing"))
            continue
        for column, want in relation.columns.items():
            have = actual.get(column)
            if have is None:
                mismatches.append(Drift(name, column, "column is missing"))
                continue
            if have.type != want.type:
                mismatches.append(Drift(name, column, f"type is {have.type}, declared {want.type}"))
            if have.not_null != want.not_null:
                state = "NOT NULL" if have.not_null else "nullable"
                mismatches.append(Drift(name, column, f"is {state}, declared {'NOT NULL' if want.not_null else 'nullable'}"))
            if (have.default, have.identity, have.generated) != (want.default, want.identity, want.generated):
                mismatches.append(Drift(name, column, f"has {_describe_default(have)}, declared {_describe_default(want)}"))
        undeclared.extend(Drift(name, column, "column is not declared by this schema version") for column in actual if column not in relation.columns)
    return mismatches, undeclared


async def read_catalog_columns(cursor: Any, schemas: list[str]) -> Catalog:
    """Read the columns of the tables in `schemas`, rendered under `CATALOG_SEARCH_PATH`.

    The session search_path is restored afterwards, so the pooled connection is left as found.
    """
    await cursor.execute(_CURRENT_SEARCH_PATH_QUERY)
    row = await cursor.fetchone()
    previous = str(row[0]) if row and row[0] is not None else None
    await cursor.execute(_SET_SEARCH_PATH_QUERY, (CATALOG_SEARCH_PATH,))
    try:
        await cursor.execute(CATALOG_COLUMNS_QUERY, (schemas,))
        rows = await cursor.fetchall()
    finally:
        if previous is not None:
            await cursor.execute(_SET_SEARCH_PATH_QUERY, (previous,))
    return catalog_from_rows(list(rows))


async def read_installed_extensions(cursor: Any) -> set[str]:
    await cursor.execute(INSTALLED_EXTENSIONS_QUERY)
    return {str(row[0]) for row in await cursor.fetchall()}


async def verify_declared_columns(cursor: Any, *, rolled_back_from: str | None = None) -> int:
    """Compare the catalog with the declared columns; return the number of mismatches that fail the init.

    With `rolled_back_from` set (a newer package already applied its schema here), mismatches are
    logged as warnings and do not fail: an older initializer cannot judge a column a newer version
    retyped, and rolling the image back must not be blocked by it. A catalog that cannot be read
    counts as one failure, because an unverified apply is not a successful one.
    """
    try:
        declared = load_declared_columns()
    except Exception as error:
        logger.error("❌ Schema drift check: could not load the declared columns (%s)", error)
        return 1
    schemas = sorted({name.split(".", 1)[0] for name in declared})
    try:
        catalog = await read_catalog_columns(cursor, schemas)
        installed = await read_installed_extensions(cursor)
    except Exception as error:
        logger.error("❌ Schema drift check: could not read the catalog (%s); the applied schema is unverified", error)
        return 1
    mismatches, undeclared = compare_columns(declared, catalog, installed)
    for drift in undeclared:
        logger.warning("⚠️ Schema drift: %s", drift)
    columns = sum(len(relation.columns) for relation in declared.values())
    if not mismatches:
        logger.info("✅ Schema: %d declared columns in %d tables match the catalog", columns, len(declared))
        return 0
    if rolled_back_from is not None:
        for drift in mismatches:
            logger.warning("⚠️ Schema drift: %s (not failing: this database was applied by newer version %s)", drift, rolled_back_from)
        return 0
    for drift in mismatches:
        logger.error("❌ Schema drift: %s", drift)
    logger.error(
        "❌ Schema: %d difference(s) between the declared columns and the catalog; the init does not change an existing "
        "column, so restore each one (or apply the migration that should have) and run the init again",
        len(mismatches),
    )
    return len(mismatches)


_VERSION_RELEASE_RE = re.compile(r"^v?(\d+(?:\.\d+)*)")


def version_key(version: str) -> tuple[int, ...] | None:
    """The numeric release segment of a version (`0.17.0` -> (0, 17)), or None if it has none.

    Trailing zeros are dropped, so 0.17 and 0.17.0 compare equal. Pre-release and local parts are
    ignored: the comparison only needs to tell a rollback to an older release from an upgrade.
    """
    match = _VERSION_RELEASE_RE.match(version.strip())
    if match is None:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(version: str, than: str) -> bool:
    """Whether `version` is a later release than `than`; False when either cannot be compared."""
    left, right = version_key(version), version_key(than)
    return left is not None and right is not None and left > right
