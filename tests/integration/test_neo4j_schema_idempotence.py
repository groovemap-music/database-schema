"""Real-engine proof of the Neo4j half on its own: every declared rule, exactly as declared, twice.

Found by the ship-readiness judge (gm-database-schema-x3u4): the only real-engine Neo4j proof sat
inside tests that also apply the PostgreSQL schema, so the Neo4j half could not run without the
pgvector image, whose build needs the Alpine package index and GitHub. A machine holding only the
pinned Neo4j image could not check it at all.

These tests need only Neo4j and are marked `neo4j_only`: `just test-integration-neo4j` runs them
against the pinned image without starting PostgreSQL or touching the network, and the full tier
runs them too. They require the right result, not merely no error: each declared constraint and
index exists with its declared kind, label and property and comes online, each uniqueness
constraint refuses a duplicate, a second apply changes no rule, and data written in between
survives.
"""

from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

import pytest
from neo4j import AsyncGraphDatabase
from neo4j.exceptions import ConstraintError

from groovemap_schema import initializer
from groovemap_schema.neo4j import SCHEMA_STATEMENTS


pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.asyncio]

_CONSTRAINT_RE = re.compile(r"CREATE CONSTRAINT (\w+) IF NOT EXISTS FOR \((\w+):(\w+)\) REQUIRE \2\.(\w+) IS UNIQUE")
_RANGE_INDEX_RE = re.compile(r"CREATE INDEX (\w+) IF NOT EXISTS FOR \((\w+):(\w+)\) ON \(\2\.(\w+)\)")
_FULLTEXT_INDEX_RE = re.compile(r"CREATE FULLTEXT INDEX (\w+) IF NOT EXISTS FOR \((\w+):(\w+)\) ON EACH \[\2\.(\w+)\]")


def _declared_rules() -> dict[str, tuple[str, str, str]]:
    """Map each declared rule's name to (kind, label, property), parsed from its statement.

    A statement of any other shape fails here, so a new kind of rule cannot pass unchecked.
    """
    kinds = (("UNIQUENESS", _CONSTRAINT_RE), ("RANGE", _RANGE_INDEX_RE), ("FULLTEXT", _FULLTEXT_INDEX_RE))
    rules: dict[str, tuple[str, str, str]] = {}
    for name, statement in SCHEMA_STATEMENTS:
        parsed = [(kind, match) for kind, pattern in kinds if (match := pattern.fullmatch(statement))]
        assert len(parsed) == 1, f"{name}: teach this test the shape of {statement!r}"
        kind, match = parsed[0]
        assert match.group(1) == name, f"{name}: the statement creates {match.group(1)}"
        rules[name] = (kind, match.group(3), match.group(4))
    return rules


DECLARED_RULES = _declared_rules()
DECLARED_CONSTRAINTS = {name: rule for name, rule in DECLARED_RULES.items() if rule[0] == "UNIQUENESS"}


async def neo4j_rows(query: str, **parameters: Any) -> list[dict[str, Any]]:
    """Query the disposable Neo4j through the production connection settings."""
    driver = AsyncGraphDatabase.driver(initializer.NEO4J_URI, auth=(initializer.NEO4J_USERNAME, initializer.NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            result = await session.run(query, parameters)
            return [record.data() async for record in result]
    finally:
        await driver.close()


async def schema_snapshot() -> tuple[tuple[Any, ...], ...]:
    """Every constraint and index definition, without online state or ids."""
    constraints = await neo4j_rows(
        "SHOW CONSTRAINTS YIELD name, type, entityType, labelsOrTypes, properties, ownedIndex "
        "RETURN name, type, entityType, labelsOrTypes, properties, ownedIndex ORDER BY name"
    )
    indexes = await neo4j_rows(
        "SHOW INDEXES YIELD name, type, entityType, labelsOrTypes, properties, owningConstraint "
        "RETURN name, type, entityType, labelsOrTypes, properties, owningConstraint ORDER BY name"
    )
    return tuple(("constraint", *row.values()) for row in constraints) + tuple(("index", *row.values()) for row in indexes)


async def assert_every_declared_rule_is_on_the_server() -> None:
    """Each declared rule exists with its declared kind, label and property, and is online."""
    await neo4j_rows("CALL db.awaitIndexes(120)")
    constraints = {row["name"]: row for row in await neo4j_rows("SHOW CONSTRAINTS YIELD *")}
    indexes = {row["name"]: row for row in await neo4j_rows("SHOW INDEXES YIELD *")}

    for name, (kind, label, prop) in DECLARED_RULES.items():
        if kind == "UNIQUENESS":
            constraint = constraints.get(name)
            assert constraint is not None, f"constraint {name} is missing"
            assert "UNIQUENESS" in constraint["type"], f"{name} is a {constraint['type']} constraint"
            assert (constraint["entityType"], constraint["labelsOrTypes"], constraint["properties"]) == ("NODE", [label], [prop]), name
            # A uniqueness constraint is enforced through the range index it owns.
            index = indexes.get(constraint["ownedIndex"])
            assert index is not None, f"constraint {name} owns no index"
            assert (index["type"], index["owningConstraint"]) == ("RANGE", name)
        else:
            index = indexes.get(name)
            assert index is not None, f"index {name} is missing"
            assert (index["type"], index["entityType"], index["labelsOrTypes"], index["properties"]) == (kind, "NODE", [label], [prop]), name
            assert index["owningConstraint"] is None, f"{name} must be a standalone index"
        assert index["state"] == "ONLINE", f"{name}'s index is {index['state']}"


async def test_every_declared_neo4j_rule_is_created_as_declared_and_a_second_apply_changes_nothing() -> None:
    assert len(DECLARED_RULES) == len(SCHEMA_STATEMENTS)
    assert await initializer._init_neo4j() is True
    await assert_every_declared_rule_is_on_the_server()
    first = await schema_snapshot()

    token = str(uuid4())
    await neo4j_rows("CREATE (:IntegrationSentinel {token: $token})", token=token)
    try:
        assert await initializer._init_neo4j() is True
        await assert_every_declared_rule_is_on_the_server()
        assert await schema_snapshot() == first
        survivors = await neo4j_rows("MATCH (node:IntegrationSentinel {token: $token}) RETURN count(node) AS n", token=token)
        assert survivors == [{"n": 1}], "a second apply must not touch data"
    finally:
        await neo4j_rows("MATCH (node:IntegrationSentinel {token: $token}) DELETE node", token=token)


@pytest.mark.parametrize("name", sorted(DECLARED_CONSTRAINTS))
async def test_each_uniqueness_constraint_refuses_a_duplicate(name: str) -> None:
    """The constraint does its job: a second node with the same key is refused.

    Both writes happen in one transaction that is rolled back, so the test leaves no data.
    """
    assert await initializer._init_neo4j() is True
    _kind, label, prop = DECLARED_CONSTRAINTS[name]
    key = f"integration-duplicate-{uuid4()}"
    driver = AsyncGraphDatabase.driver(initializer.NEO4J_URI, auth=(initializer.NEO4J_USERNAME, initializer.NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            transaction = await session.begin_transaction()
            try:
                create = f"CREATE (:`{label}` {{`{prop}`: $key}})"
                await (await transaction.run(create, key=key)).consume()
                with pytest.raises(ConstraintError, match=re.escape(f"label `{label}` and property `{prop}`")):
                    await (await transaction.run(create, key=key)).consume()
            finally:
                await transaction.close()
        remaining = await neo4j_rows(f"MATCH (node:`{label}` {{`{prop}`: $key}}) RETURN count(node) AS n", key=key)
        assert remaining == [{"n": 0}]
    finally:
        await driver.close()
