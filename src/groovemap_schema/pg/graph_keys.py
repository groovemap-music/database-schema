"""Keys over free text: the hashed natural keys of the six relations keyed on unbounded text."""

from __future__ import annotations

from typing import NamedTuple

from groovemap_schema.pg.retired_indexes import _UNREAD_INDEX_DROPS, _drop_unread_index


# ── Keys over free text ──────────────────────────────────────────────────────
# Six relations are keyed on text nothing bounds: the credit name and role, and the
# `name:` company identity. Their natural keys are unchanged and every writer still
# inserts the same columns under a target-less `ON CONFLICT DO NOTHING`, which fires on
# any unique index. What moves is how the key is enforced, so that a value of any
# length can be stored whole:
#
# - Uniqueness is a UNIQUE index whose free-text members are `graph.text_key(column)`, or
#   one `graph.credit_key(person_name, role)` for the two credit relations, which pay for
#   that key on every one of 147M rows. A primary key cannot hold an expression, so these
#   six have none. A stored generated
#   column would have kept one, at the price of a full rewrite of 147M credit rows to
#   migrate and 33 bytes of heap per key column for ever, to hold a value nothing reads;
#   docs/architecture/graph-keys.md, "Keys over free text", has the measurement.
# - That index leads with the relation's fixed-size column, so it is also the walk from
#   that end, and each relation's `<relation>_reverse` index retires into it.
# - The walk from the free-text end, where a consumer takes it, is a hash index on the
#   column itself, because `ON same_as.person_name = ...` names the column. A btree over
#   the hash could only serve a query rewritten to hash its own parameter. Only `same_as`
#   has one, because the embedding pipeline joins the credits to it by name. The two credit
#   relations never had one: no consumer reads them by person, and a hash insert walks the
#   bucket's overflow chain, so one repeated name costs 906 us an insert at a million rows
#   against a btree's 6.7. docs/audits/2026-11-04-index-view-function-audit.md has the
#   measurement. `person`, `company` and `credited_to` had one each for a PostgreSQL read
#   of person and company that went away with catalog-api's PostgreSQL graph backend;
#   they are retired (`_UNREAD_INDEX_DROPS`, gm-database-schema-ntr5).
# - A free-text column that was NOT NULL only because the primary key covered it loses the
#   constraint with the key, so the migration restores it. That is separate from the
#   lookup index: `person.name`, `company.company_id` and `credited_to.company_id` get
#   their NOT NULL back and no index.
class _FreeTextKey(NamedTuple):
    """One relation keyed over free text."""

    key: str
    """The members of the unique `<relation>_key` index."""
    lookup: str | None
    """The column a hash index answers `=` on, or None for no lookup index."""
    not_null: str | None
    """The column whose NOT NULL the migration restores after the primary key goes, if any."""
    stale: tuple[str, ...]
    """The indexes of the old shape that named the column and so go with the primary key."""


_FREE_TEXT_KEYS: dict[str, _FreeTextKey] = {
    "person": _FreeTextKey("graph.text_key(name)", None, "name", ()),
    "company": _FreeTextKey("graph.text_key(company_id)", None, "company_id", ()),
    # Both free-text columns are declared NOT NULL by the table itself and kept it.
    "credited_on": _FreeTextKey(
        "release_id, graph.credit_key(person_name, role)",
        None,
        None,
        ("credited_on_reverse", "credited_on_role_category"),
    ),
    "same_as": _FreeTextKey("artist_id, graph.text_key(person_name)", "person_name", "person_name", ("same_as_reverse",)),
    "track_credited_on": _FreeTextKey(
        "release_id, track_ordinal, sub_track_ordinal, graph.credit_key(person_name, role)",
        None,
        None,
        ("track_credited_on_reverse",),
    ),
    # `role` stays a plain member: it is Discogs' `entity_type_name`, a closed list.
    "credited_to": _FreeTextKey("release_id, graph.text_key(company_id), role, source", None, "company_id", ("credited_to_reverse",)),
}

# Moves one relation off its btree primary key. Everything it does is one transaction,
# so an interrupted run leaves the old key whole, and the guard is the primary key
# itself, so a converged database, a fresh one, and a relation that is not a table yet
# all skip it. The new indexes are built before the old key goes: the relation is
# never without a uniqueness rule, and `CREATE INDEX` here takes the lock that stops a
# concurrent loader, which is why the upgrade is run with the loaders stopped
# (docs/architecture/graph-keys.md, "Keys over free text").
_FREE_TEXT_KEY_MIGRATION = """
DO $rekey_{relation}$
DECLARE
    primary_key name;
BEGIN
    SELECT constraint_row.conname INTO primary_key
    FROM pg_constraint AS constraint_row
    WHERE constraint_row.conrelid = to_regclass('graph.{relation}')
      AND constraint_row.contype = 'p';
    IF FOUND THEN
        {key_statement};{lookup_statements}{not_null_statement}
        EXECUTE format('ALTER TABLE graph.{relation} DROP CONSTRAINT IF EXISTS %I', primary_key);{stale_drops}
    END IF;
END
$rekey_{relation}$
"""

# Moves a credit relation already keyed on two hashes, which is what v0.6.1 and v0.6.2 built,
# onto the one. `CREATE UNIQUE INDEX IF NOT EXISTS` (`_free_text_key_index`) keeps an index of the same name
# whatever it holds, so the old key has to be replaced by name. The guard reads the key
# itself, so a fresh database, one the primary-key migration just moved, and a converged one
# all skip it. One transaction, new index before the old one goes, so an interrupted run
# leaves the old key whole; every pair unique under two hashes is unique under one. The hash
# index is dropped outside the guard, because nothing else ever will.
_TWO_HASH_KEY_MIGRATION = """
DO $combine_{relation}$
BEGIN
    IF pg_get_indexdef(to_regclass('graph.{relation}_key')) LIKE '%text_key(role)%' THEN
        CREATE UNIQUE INDEX {relation}_key_combined ON graph.{relation} ({key});
        DROP INDEX graph.{relation}_key;
        ALTER INDEX graph.{relation}_key_combined RENAME TO {relation}_key;
    END IF;
    DROP INDEX IF EXISTS graph.{relation}_person_name_hash;
END
$combine_{relation}$
"""

# The relations keyed through `graph.credit_key`.
_COMBINED_KEY_RELATIONS: tuple[str, ...] = tuple(relation for relation, entry in _FREE_TEXT_KEYS.items() if "graph.credit_key(" in entry.key)


def _free_text_key_index(relation: str) -> str:
    """Return the UNIQUE index enforcing one relation's natural key over its hash."""
    return f"CREATE UNIQUE INDEX IF NOT EXISTS {relation}_key ON graph.{relation} ({_FREE_TEXT_KEYS[relation].key})"


def _free_text_lookup_index(relation: str) -> str:
    """Return the hash index answering `=` on one relation's free-text column."""
    column = _FREE_TEXT_KEYS[relation].lookup
    if column is None:
        raise ValueError(f"graph.{relation} has no lookup index")
    return f"CREATE INDEX IF NOT EXISTS {relation}_{column}_hash ON graph.{relation} USING hash ({column})"


def _retired_lookup_index(relation: str) -> str | None:
    """Return the qualified name of one relation's retired lookup index, if it had one."""
    entry = _FREE_TEXT_KEYS[relation]
    if entry.lookup is not None or entry.not_null is None:
        return None
    retired = f"graph.{relation}_{entry.not_null}_hash"
    return retired if retired in _UNREAD_INDEX_DROPS else None


def _free_text_key_statements(relation: str) -> list[tuple[str, str]]:
    """Return the named indexes replacing one relation's primary key, if it has them.

    A retired lookup keeps the place its index statement had, as the guarded drop.
    """
    if relation not in _FREE_TEXT_KEYS:
        return []
    column = _FREE_TEXT_KEYS[relation].lookup
    statements = [(f"graph.{relation}_key index", _free_text_key_index(relation))]
    if column is not None:
        statements.append((f"graph.{relation}_{column}_hash index", _free_text_lookup_index(relation)))
    retired = _retired_lookup_index(relation)
    if retired is not None:
        statements.append((f"{retired} retirement", _drop_unread_index(retired)))
    return statements


def _free_text_key_migration(relation: str) -> tuple[str, str]:
    """Return the guarded statement moving one existing relation off its primary key."""
    entry = _FREE_TEXT_KEYS[relation]
    stale_drops = "".join(f"\n        DROP INDEX IF EXISTS graph.{index};" for index in entry.stale)
    lookup_statements = "" if entry.lookup is None else f"\n        {_free_text_lookup_index(relation)};"
    # A column that gave up its only NOT NULL with the primary key gets it back here, whether
    # or not it has a lookup index. The credit relations declare both free-text columns NOT
    # NULL themselves.
    not_null_statement = "" if entry.not_null is None else f"\n        ALTER TABLE graph.{relation} ALTER COLUMN {entry.not_null} SET NOT NULL;"
    statement = _FREE_TEXT_KEY_MIGRATION.format(
        relation=relation,
        key_statement=_free_text_key_index(relation),
        lookup_statements=lookup_statements,
        not_null_statement=not_null_statement,
        stale_drops=stale_drops,
    )
    return (f"graph.{relation} free-text key migration", statement.strip())


def _two_hash_key_migration(relation: str) -> tuple[str, str]:
    """Return the guarded statement moving one credit relation off its two-hash key."""
    statement = _TWO_HASH_KEY_MIGRATION.format(relation=relation, key=_FREE_TEXT_KEYS[relation].key)
    return (f"graph.{relation} two-hash key migration", statement.strip())
