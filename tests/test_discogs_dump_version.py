"""`dump_version` on the Discogs entity tables (gm-database-schema-af5t)."""

from __future__ import annotations

from groovemap_schema.postgres import _noop_probe, _schema_statements


_TABLES = ("artists", "labels", "masters", "releases")


def test_discogs_entity_tables_gain_a_nullable_dump_version() -> None:
    """The loader's stale-event guard needs the column on all four entity tables, with no default."""
    statements = dict(_schema_statements())
    order = [name for name, _statement in _schema_statements()]
    for table in _TABLES:
        name = f"{table} add dump_version column"
        assert statements[name] == f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS dump_version TEXT"
        assert order.index(f"{table} table") < order.index(name)


def test_a_rerun_can_skip_the_dump_version_columns() -> None:
    """A statement with no probe is sent on every run and takes ACCESS EXCLUSIVE on its table."""
    statements = dict(_schema_statements())
    for table in _TABLES:
        probe = _noop_probe(statements[f"{table} add dump_version column"])
        assert probe is not None
        assert probe[1] == (f"public.{table}", "dump_version")
