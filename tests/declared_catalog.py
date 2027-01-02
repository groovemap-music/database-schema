"""A catalog that matches the declared columns, for the fake cursors of the unit tests.

After the statements, the initializer reads the catalog and compares it with
`declared_columns.json` (see `groovemap_schema.declared_columns`). A fake cursor that answers the
catalog query with nothing reads as a database missing every table, so the fakes that stand in for
a healthy database answer it with these rows instead.
"""

from __future__ import annotations

from typing import Any

from groovemap_schema.declared_columns import CATALOG_COLUMNS_QUERY, CATALOG_INDEXES_QUERY, CATALOG_KEYS_QUERY, load_declared_columns


# The commands `_verify_and_record` sends when the catalog matches: the newest-version read, the
# search_path read, set and restore around the three catalog reads (columns, keys, indexes), the extension
# read, and the version write.
VERIFY_AND_RECORD_CALLS = 9

_IDENTITY_CODES = {None: "", "always": "a", "by default": "d"}
_GENERATED_CODES = {None: "", "stored": "s", "virtual": "v"}


def declared_catalog_rows() -> list[tuple[Any, ...]]:
    """Every declared column as a row of `CATALOG_COLUMNS_QUERY`."""
    rows: list[tuple[Any, ...]] = []
    for name, relation in sorted(load_declared_columns().items()):
        schema, table = name.split(".", 1)
        rows.extend(
            (schema, table, column, shape.type, shape.not_null, shape.default, _IDENTITY_CODES[shape.identity], _GENERATED_CODES[shape.generated])
            for column, shape in relation.columns.items()
        )
    return rows


def declared_key_rows() -> list[tuple[Any, ...]]:
    """Every declared key as a row of `CATALOG_KEYS_QUERY`."""
    rows: list[tuple[Any, ...]] = []
    for name, relation in sorted(load_declared_columns().items()):
        schema, table = name.split(".", 1)
        rows.extend((schema, table, key) for key in relation.keys or ())
    return rows


def declared_index_rows() -> list[tuple[Any, ...]]:
    """Every declared index as a row of `CATALOG_INDEXES_QUERY`."""
    rows: list[tuple[Any, ...]] = []
    for name, relation in sorted(load_declared_columns().items()):
        schema, table = name.split(".", 1)
        for index, shape in (relation.indexes or {}).items():
            unique, _, rest = shape.partition(" ") if shape.startswith("UNIQUE ") else ("", "", shape)
            rows.append((schema, table, index, f"CREATE {unique + ' ' if unique else ''}INDEX {index} ON {rest}"))
    return rows


def matching_fetchall(query: str) -> list[tuple[Any, ...]]:
    """What a healthy database returns from `fetchall` after `query`."""
    if query == CATALOG_COLUMNS_QUERY:
        return declared_catalog_rows()
    if query == CATALOG_KEYS_QUERY:
        return declared_key_rows()
    if query == CATALOG_INDEXES_QUERY:
        return declared_index_rows()
    return []
