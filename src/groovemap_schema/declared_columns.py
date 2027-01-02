"""Compare the columns the schema declares with the columns a database actually has.

Every PostgreSQL statement is idempotent (`IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `CREATE OR
REPLACE`), so a rerun skips an object that exists, whatever shape it has now. A column whose type,
nullability or default was changed by hand (or by a half-finished migration) therefore survived
every later init, and the init still exited 0. Deployment reads that exit status as "the database
matches this schema", so after the apply the initializer reads the catalog and compares every
declared column with it.

The declared shape is `declared_columns.json`, a snapshot of the catalog a clean apply builds,
packaged with this module. It is written from a real engine, not parsed from the SQL, because the
final shape of a column is the result of every statement that touches it. The integration tier
proves the snapshot and the statements agree: a fresh apply must build exactly these relations and
columns. After a schema change, regenerate it with

    UPDATE_DECLARED_COLUMNS=1 INTEGRATION_TESTS=tests/integration/test_declared_columns.py just test-integration

Beyond the columns, each table's primary, unique and foreign keys and its plain indexes are
compared too, because `CREATE INDEX IF NOT EXISTS` and `CREATE TABLE IF
NOT EXISTS` skip an object that exists whatever its shape. The comparison is deliberately
narrower than the catalog, so an installation an earlier release built keeps passing:

- a key is its kind and columns (`PRIMARY KEY (id)`, `FOREIGN KEY (user_id) REFERENCES users(id)`);
  the constraint name, `ON DELETE` action and deferrability are not compared;
- an index is its name plus its definition (method, columns, expressions, predicate, uniqueness);
- a key or an index the catalog has and the snapshot does not is never a failure (additive policy).

A relation whose snapshot entry has no `keys` or `indexes` (the tables only a pgvector engine
builds, until the snapshot is regenerated on one) is not checked for them.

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

# Primary, unique and foreign keys of the same tables (not the copies a partition inherits).
CATALOG_KEYS_QUERY = """
SELECT n.nspname, c.relname, pg_catalog.pg_get_constraintdef(k.oid)
FROM pg_catalog.pg_constraint k
JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype IN ('p', 'u', 'f')
  AND k.conparentid = 0
  AND c.relkind IN ('r', 'p')
  AND NOT c.relispartition
  AND c.relpersistence <> 't'
  AND n.nspname = ANY(%s)
ORDER BY n.nspname, c.relname, 3
"""

# Valid indexes that no key constraint owns (a key's index is compared as the key), by name.
CATALOG_INDEXES_QUERY = """
SELECT n.nspname, t.relname, i.relname, pg_catalog.pg_get_indexdef(i.oid)
FROM pg_catalog.pg_index x
JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
JOIN pg_catalog.pg_class t ON t.oid = x.indrelid
JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
WHERE t.relkind IN ('r', 'p')
  AND NOT t.relispartition
  AND NOT i.relispartition
  AND t.relpersistence <> 't'
  AND x.indisvalid
  AND n.nspname = ANY(%s)
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint k WHERE k.conindid = x.indexrelid AND k.contype IN ('p', 'u', 'x'))
ORDER BY n.nspname, t.relname, i.relname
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
    keys: tuple[str, ...] | None = None  # primary, unique and foreign keys by kind and columns; None: not checked
    indexes: dict[str, str] | None = None  # index name -> definition without its name; None: not checked
    # index name -> the extension its definition needs (derived by `index_extensions`); the index is expected
    # only while that extension is installed, the same rule `requires_extension` gives a relation.
    index_extensions: dict[str, str] | None = None


class Drift(NamedTuple):
    """One difference between the declaration and the catalog."""

    relation: str
    column: str | None
    problem: str

    def __str__(self) -> str:
        where = self.relation if self.column is None else f"{self.relation}.{self.column}"
        return f"{where}: {self.problem}"


Catalog = dict[str, dict[str, ColumnShape]]
Keys = dict[str, list[str]]
Indexes = dict[str, dict[str, str]]

# What of a key's definition is compared: its kind and columns, and for a foreign key the referenced
# columns. Not the `ON DELETE`/`ON UPDATE` action, deferrability, `NOT VALID` or `INCLUDE`.
_KEY_SHAPE_RE = re.compile(r"^(?:PRIMARY KEY|UNIQUE(?: NULLS NOT DISTINCT)?) \([^)]*\)|^FOREIGN KEY \([^)]*\) REFERENCES [^(]+\([^)]*\)")
_INDEX_HEAD_RE = re.compile(r'^CREATE (UNIQUE )?INDEX (?:"(?:[^"]|"")+"|\S+) ON (?:ONLY )?')


# Operator classes that only an extension provides, and that extension. An index that uses one cannot be
# built on a database without it, and the init skips it there on purpose.
_EXTENSION_OPERATOR_CLASSES = (
    (re.compile(r"\b(?:gin|gist)_trgm_ops\b"), "pg_trgm"),
    (re.compile(r"\bUSING (?:hnsw|ivfflat)\b|\bvector_\w+_ops\b"), "vector"),
)


def index_extensions(indexes: dict[str, str]) -> dict[str, str]:
    """The extension each index's definition needs, read from the definition; indexes that need none are left out."""
    needed: dict[str, str] = {}
    for name, shape in sorted(indexes.items()):
        for pattern, extension in _EXTENSION_OPERATOR_CLASSES:
            if pattern.search(shape):
                needed[name] = extension
                break
    return needed


def key_shape(definition: str) -> str:
    """The part of `pg_get_constraintdef` output that names what the key constrains."""
    match = _KEY_SHAPE_RE.match(definition.strip())
    return " ".join((match.group(0) if match else definition.strip()).split())


def index_shape(definition: str) -> str:
    """`pg_get_indexdef` output without the index's own name: `UNIQUE t USING btree (a)`."""
    return " ".join(_INDEX_HEAD_RE.sub(lambda match: match.group(1) or "", definition.strip()).split())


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
        keys = raw.get("keys")
        indexes = raw.get("indexes")
        extensions = raw.get("index_extensions")
        relations[name] = DeclaredRelation(
            columns,
            raw.get("requires_extension"),
            None if keys is None else tuple(str(key) for key in keys),
            None if indexes is None else {str(index): str(shape) for index, shape in indexes.items()},
            None if extensions is None else {str(index): str(extension) for index, extension in extensions.items()},
        )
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
        extensions = relation.index_extensions or {}
        has_more = relation.keys is not None or relation.indexes is not None
        lines.append("      }" + ("," if has_more else ""))
        if relation.keys is not None:
            lines.append(f'      "keys": {json.dumps(list(relation.keys))}' + ("," if relation.indexes is not None else ""))
        if relation.indexes is not None:
            lines.append('      "indexes": {')
            indexes = sorted(relation.indexes.items())
            for position, (index_name, index_def) in enumerate(indexes):
                comma = "," if position < len(indexes) - 1 else ""
                lines.append(f"        {json.dumps(index_name)}: {json.dumps(index_def)}{comma}")
            lines.append("      }" + ("," if extensions else ""))
        if extensions:
            lines.append('      "index_extensions": {')
            needed = sorted(extensions.items())
            for position, (index_name, extension) in enumerate(needed):
                comma = "," if position < len(needed) - 1 else ""
                lines.append(f"        {json.dumps(index_name)}: {json.dumps(extension)}{comma}")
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


def keys_from_rows(rows: list[tuple[Any, ...]]) -> Keys:
    """Group the rows of `CATALOG_KEYS_QUERY` by qualified relation name."""
    keys: Keys = {}
    for schema, relation, definition in rows:
        keys.setdefault(f"{schema}.{relation}", []).append(key_shape(str(definition)))
    return keys


def indexes_from_rows(rows: list[tuple[Any, ...]]) -> Indexes:
    """Group the rows of `CATALOG_INDEXES_QUERY` by qualified relation name, then index name."""
    indexes: Indexes = {}
    for schema, relation, index, definition in rows:
        indexes.setdefault(f"{schema}.{relation}", {})[str(index)] = index_shape(str(definition))
    return indexes


def _describe_default(shape: ColumnShape) -> str:
    if shape.generated is not None:
        return f"GENERATED ALWAYS AS ({shape.default}) {shape.generated.upper()}"
    if shape.identity is not None:
        return f"GENERATED {shape.identity.upper()} AS IDENTITY"
    return "no default" if shape.default is None else f"DEFAULT {shape.default}"


def compare_columns(
    declared: dict[str, DeclaredRelation],
    catalog: Catalog,
    installed_extensions: set[str],
    keys: Keys | None = None,
    indexes: Indexes | None = None,
) -> tuple[list[Drift], list[Drift]]:
    """Return (mismatches, undeclared): what fails the init, and what is only reported.

    A declared relation or column that is missing, or a column whose type, nullability or default
    differs, is a mismatch. A missing relation that needs an extension the database does not have is
    expected (the init skips it with a logged reason) and is neither. A column the catalog has but
    the declaration does not is reported only: a newer schema version or another owner may have
    added it, and leaving it is the additive-change policy.

    With `keys` and `indexes` (what the catalog has), a declared key or index that is missing, and an
    index whose definition differs, are mismatches too; what the catalog has beyond the declaration is
    not reported. A missing index whose definition needs an extension the database does not have (a
    trigram index without `pg_trgm`) is expected, like such a relation; with the extension installed
    it is a mismatch.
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
        if keys is not None and relation.keys is not None:
            have_keys = set(keys.get(name, []))
            mismatches.extend(Drift(name, None, f"key {key} is missing") for key in relation.keys if key not in have_keys)
        if indexes is not None and relation.indexes is not None:
            have_indexes = indexes.get(name, {})
            needs = relation.index_extensions or {}
            for index, shape in relation.indexes.items():
                found = have_indexes.get(index)
                if found is None:
                    if index in needs and needs[index] not in installed_extensions:
                        continue  # the init skips an index whose extension is not installed, on purpose
                    mismatches.append(Drift(name, None, f"index {index} is missing (or invalid)"))
                elif found != shape:
                    mismatches.append(Drift(name, None, f"index {index} is {found}, declared {shape}"))
    return mismatches, undeclared


async def _read_rows(cursor: Any, queries: tuple[str, ...], schemas: list[str]) -> list[list[tuple[Any, ...]]]:
    """Run catalog queries for `schemas` under `CATALOG_SEARCH_PATH`, then restore the session search_path."""
    await cursor.execute(_CURRENT_SEARCH_PATH_QUERY)
    row = await cursor.fetchone()
    previous = str(row[0]) if row and row[0] is not None else None
    await cursor.execute(_SET_SEARCH_PATH_QUERY, (CATALOG_SEARCH_PATH,))
    results: list[list[tuple[Any, ...]]] = []
    try:
        for query in queries:
            await cursor.execute(query, (schemas,))
            results.append(list(await cursor.fetchall()))
    finally:
        if previous is not None:
            await cursor.execute(_SET_SEARCH_PATH_QUERY, (previous,))
    return results


async def read_catalog_columns(cursor: Any, schemas: list[str]) -> Catalog:
    """Read the columns of the tables in `schemas`, rendered under `CATALOG_SEARCH_PATH`.

    The session search_path is restored afterwards, so the pooled connection is left as found.
    """
    (rows,) = await _read_rows(cursor, (CATALOG_COLUMNS_QUERY,), schemas)
    return catalog_from_rows(rows)


async def read_catalog_shape(cursor: Any, schemas: list[str]) -> tuple[Catalog, Keys, Indexes]:
    """Read the columns, keys and indexes of the tables in `schemas` in one pinned search_path."""
    columns, keys, indexes = await _read_rows(cursor, (CATALOG_COLUMNS_QUERY, CATALOG_KEYS_QUERY, CATALOG_INDEXES_QUERY), schemas)
    return catalog_from_rows(columns), keys_from_rows(keys), indexes_from_rows(indexes)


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
        catalog, keys, indexes = await read_catalog_shape(cursor, schemas)
        installed = await read_installed_extensions(cursor)
    except Exception as error:
        logger.error("❌ Schema drift check: could not read the catalog (%s); the applied schema is unverified", error)
        return 1
    mismatches, undeclared = compare_columns(declared, catalog, installed, keys, indexes)
    for drift in undeclared:
        logger.warning("⚠️ Schema drift: %s", drift)
    columns = sum(len(relation.columns) for relation in declared.values())
    if not mismatches:
        logger.info("✅ Schema: %d declared columns in %d tables, with their keys and indexes, match the catalog", columns, len(declared))
        return 0
    if rolled_back_from is not None:
        for drift in mismatches:
            logger.warning("⚠️ Schema drift: %s (not failing: this database was applied by newer version %s)", drift, rolled_back_from)
        return 0
    for drift in mismatches:
        logger.error("❌ Schema drift: %s", drift)
    logger.error(
        "❌ Schema: %d difference(s) between the declared schema and the catalog; the init does not change an existing "
        "column, key or index, so restore each one (or apply the migration that should have) and run the init again",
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
