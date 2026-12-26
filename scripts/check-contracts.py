"""Validate the persistence compatibility contract without touching a database."""

import json
import re
import tomllib
from pathlib import Path

from groovemap_schema import __version__
from groovemap_schema.declared_columns import load_declared_columns
from groovemap_schema.postgres import (
    _ACTIVITY_STATEMENTS,
    _BOOTSTRAP_FILL_ORDER,
    _FREE_TEXT_KEYS,
    _GRAPH_STATEMENTS,
    _IDENTITY_LEDGER_STATEMENTS,
    _LEDGER_SOURCES,
    _MASTER_SEARCH_STATEMENTS,
    _MUSICBRAINZ_TABLES,
    _PATH_RELATIONS,
    _PATH_RELATIONSHIP_TYPES,
    _RELEASE_SEARCH_STATEMENTS,
    _SEEN_LIST_STATEMENTS,
    _USER_TABLES,
    _VERTEX_KIND_NAMES,
    EXPLORE_DEFAULT_HOPS,
    EXPLORE_DEFAULT_ROW_LIMIT,
    EXPLORE_MAX_HOPS,
    EXPLORE_MIN_HOPS,
    IDENTITY_LEDGER_STORES,
    IDENTITY_LEDGER_VIEWS,
    MASTER_SEARCH_INDEX,
    MASTER_SEARCH_TABLE,
    MASTER_TITLE_TSVECTOR,
    MASTER_YEAR,
    PATH_DEFAULT_DEPTH,
    PATH_MAX_DEPTH,
    PATH_MIN_DEPTH,
    PATH_SEEN_RELATION,
    RELEASE_SEARCH_ATTRIBUTES,
    RELEASE_SEARCH_INDEX,
    RELEASE_SEARCH_TABLE,
    RELEASE_TITLE_TSVECTOR,
    SCHEMA_VERSION_TABLE,
    SEEN_LIST_CLOCK_MARGIN,
    SEEN_LIST_HASH_KEY,
    SEEN_LIST_NOT_INTACT_SQLSTATE,
    SEEN_LIST_REGISTRY,
    SEEN_LIST_ROLLBACK_STATEMENTS,
    SEEN_LIST_SCHEMA,
    SEEN_LISTS,
    _entity_schema_statements,
    _schema_statements,
)


ROOT = Path(__file__).resolve().parents[1]
contract_path = ROOT / "contracts" / "persistence" / "v1" / "compatibility.json"
contract = json.loads(contract_path.read_text())

GRAPH_SCHEMA = "graph"

with (ROOT / "pyproject.toml").open("rb") as source:
    version = tomllib.load(source)["project"]["version"]

assert contract["contract"] == "groovemap.persistence"
assert contract["version"] == 1
assert contract["compatibility"]["consumer_rollout"] == "expand, migrate consumers, then contract"
assert contract["application_runtime"]["package"] == "groovemap-runtime"
assert len(contract["application_runtime"]["tested_commit"]) == 40
assert contract["sources"] == [
    "src/groovemap_schema/neo4j.py",
    "src/groovemap_schema/postgres.py",
]

# The additive durable scheduler is a loader-owned data contract, not loader DDL.
# Pin its key and claim/fence columns to the initializer's actual statements.
jobs = contract["derived_refresh_job"]
user_statements = dict(_USER_TABLES)
assert jobs["kind"] == "additive"
assert jobs["introduced_in_contract_version"] == contract["version"]
assert jobs["cursor"]["relation"] == "public.loader_derived_refresh_cursor"
assert jobs["job"]["relation"] == "public.loader_derived_refresh_job"
assert jobs["job"]["states"] == ["pending", "leased", "retry", "completed", "superseded"]
assert "ADD COLUMN IF NOT EXISTS generation BIGINT" in user_statements["loader_extraction_latch generation column"]
latch = contract["extraction_latch"]
assert "ADD COLUMN IF NOT EXISTS purge_vetoed TEXT[] NOT NULL DEFAULT '{}'" in user_statements["loader_extraction_latch purge_vetoed column"]
assert "loader_extraction_latch.purge_vetoed" in latch["columns"]
assert latch["column_writers"]["loader_extraction_latch.purge_vetoed"] == ["discogs-sql-loader", "musicbrainz-sql-loader"]
assert "PRIMARY KEY (loader, version)" in user_statements["loader_derived_refresh_job table"]
assert "UNIQUE (loader, generation)" in user_statements["loader_derived_refresh_job table"]
assert (
    "FOREIGN KEY (loader, version, generation) REFERENCES loader_extraction_latch (loader, version, generation)"
    in user_statements["loader_derived_refresh_job table"]
)
for column in jobs["job"]["columns"]:
    assert column in user_statements["loader_derived_refresh_job table"], column
assert "WHERE state IN ('pending', 'retry')" in user_statements["idx_loader_derived_refresh_job_due"]
assert "WHERE state = 'leased'" in user_statements["idx_loader_derived_refresh_job_lease_expiry"]
# A musicbrainz job is accepted: nothing restricts the loader discriminator.
assert "loader IN" not in user_statements["loader_derived_refresh_job table"]
assert "loader =" not in user_statements["loader_derived_refresh_job table"]
assert "loader = 'musicbrainz'" in jobs["musicbrainz_job"]

# The metrics-history tables are retired (ADR 0018): the schema drops them and
# never creates them, so a consumer reading the contract sees them gone.
retired = contract["retired_relations"]
assert retired["kind"] == "retirement"
for relation in retired["relations"]:
    table = relation.removeprefix("public.")
    assert retired["drop_statements"][relation] == f"DROP TABLE IF EXISTS {table}"
    assert user_statements[f"{table} table retired"] == retired["drop_statements"][relation]
    assert f"{table} table" not in user_statements, table
for index in retired["indexes_dropped_with_table"]:
    assert index not in user_statements, index

# The MusicBrainz relationships hash key is the one key on the table: the eight-column constraint is
# retired. Pin the key, the retirement, and the rollout order to the statements, so the constraint cannot
# come back from a CREATE TABLE or a migration and the drop cannot run before the key it relies on.
relationship_key = contract["musicbrainz_relationship_key"]
musicbrainz_statements = dict(_MUSICBRAINZ_TABLES)
musicbrainz_order = [name for name, _statement in _MUSICBRAINZ_TABLES]
assert relationship_key["kind"] == "retirement"
assert relationship_key["introduced_in_contract_version"] == contract["version"]
assert relationship_key["consumer"] == "musicbrainz-sql-loader"
key_inputs = ", ".join(relationship_key["key"]["inputs"])
function_name = relationship_key["key"]["function"]
index_name = relationship_key["key"]["index"]
assert relationship_key["key"]["conflict_target"] == f"ON CONFLICT ({function_name}({key_inputs}))"
assert f"CREATE OR REPLACE FUNCTION {function_name}(" in musicbrainz_statements[f"{function_name} function"]
for column in relationship_key["key"]["inputs"]:
    assert column in musicbrainz_statements[f"{function_name} function"], column
key_index = musicbrainz_statements[f"{index_name} index"]
assert key_index.startswith(f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name.removeprefix('musicbrainz.')} ON musicbrainz.relationships")
assert f"{function_name}(" in key_index and all(column in key_index for column in relationship_key["key"]["inputs"])
retired_key = relationship_key["retired"]
assert retired_key["relation"] == "musicbrainz.relationships"
retire_statement = musicbrainz_statements[retired_key["statement"]]
assert f"DROP CONSTRAINT IF EXISTS {retired_key['constraint']}" in retire_statement
assert "indisunique AND indisvalid AND indisready" in retire_statement
# Never recreated: neither the table's own statement nor any migration declares the constraint.
for name, statement in _MUSICBRAINZ_TABLES:
    if name != retired_key["statement"]:
        assert f"ADD CONSTRAINT {retired_key['constraint']}" not in statement, name
        assert f"CONSTRAINT {retired_key['constraint']} UNIQUE" not in statement, name
# The order: the key exists (function, then index) before the constraint it replaces is dropped.
assert musicbrainz_order.index(f"{function_name} function") < musicbrainz_order.index(f"{index_name} index")
assert musicbrainz_order.index(f"{index_name} index") < musicbrainz_order.index(retired_key["statement"])
phases = [step["phase"] for step in relationship_key["rollout_order"]]
assert phases == ["expand", "migrate", "contract", "enable"], phases
assert "musicbrainz-sql-loader v0.6.0 or later" in relationship_key["rollout_order"][1]["requires"]

# extraction_history.source is an additive nullable column: pin its type, the
# NULL-tolerant CHECK, and the index to the statements that declare them.
source = contract["extraction_history_source"]
assert source["kind"] == "additive"
assert source["introduced_in_contract_version"] == contract["version"]
assert source["relation"] == "public.extraction_history"
assert user_statements["extraction_history.source column"] == (
    f"ALTER TABLE extraction_history ADD COLUMN IF NOT EXISTS {source['column']} VARCHAR(20)"
)
allowed = ", ".join(f"'{value}'" for value in source["check"]["allowed"])
assert source["check"]["null_allowed"] is True
assert f"c.conname = '{source['check']['constraint']}'" in user_statements["extraction_history.source check"]
assert f"CHECK ({source['column']} IN ({allowed}))" in user_statements["extraction_history.source check"]
assert source["index"] == user_statements["idx_extraction_history_source_created_at"].removeprefix("CREATE INDEX IF NOT EXISTS ")

# catalog-api ranks release titles by public.release_search (gm-database-schema-fi4a): pin
# its columns, index, vector, maintenance, and the procedures the operator calls.
release_search = contract["release_search"]
release_search_statements = dict(_RELEASE_SEARCH_STATEMENTS)
assert release_search["kind"] == "additive"
assert release_search["introduced_in_contract_version"] == contract["version"]
assert release_search["consumers"] == ["catalog-api"]
assert release_search["relation"] == RELEASE_SEARCH_TABLE
release_search_table = " ".join(release_search_statements["release_search table"].split())
for column, declaration in release_search["columns"].items():
    column_type = declaration.split(",", 1)[0]
    assert re.search(rf"\b{column}\s+{re.escape(column_type)}", release_search_table), column
assert release_search["index"] == release_search_statements[RELEASE_SEARCH_INDEX].removeprefix("CREATE INDEX IF NOT EXISTS ")
assert release_search["vector"].startswith(f"{RELEASE_TITLE_TSVECTOR} of the release's data")
assert release_search["backfill"].startswith("CALL public.release_search_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)")
assert (
    "CREATE OR REPLACE PROCEDURE public.release_search_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)"
    in (release_search_statements["release_search_backfill procedure"])
)
drift_signature = release_search["drift"].split(";", 1)[0]
assert drift_signature == "public.release_search_drift() RETURNS TABLE (missing bigint, orphaned bigint, stale bigint)"
assert (
    "CREATE OR REPLACE FUNCTION public.release_search_drift()\nRETURNS TABLE (missing bigint, orphaned bigint, stale bigint)"
    in (release_search_statements["release_search_drift function"])
)
assert "AFTER UPDATE OF data_id, data ON public.releases" in release_search_statements["releases release_search capture triggers"]
# catalog-api's facet and filter inputs (gm-database-schema-1sle): each column is the expression
# the contract names, added to a v0.11.0 table by a skippable nullable ADD COLUMN, and a media-only
# update is captured without reading the document.
for column, declaration, expression in RELEASE_SEARCH_ATTRIBUTES:
    contracted = release_search["columns"][column]
    assert contracted.startswith(f"{declaration}, "), column
    assert expression("r").removeprefix("r.") in contracted.replace("(media,", "(r.media,").removeprefix(f"{declaration}, "), column
    assert (
        release_search_statements[f"release_search.{column} column"]
        == f"ALTER TABLE {RELEASE_SEARCH_TABLE} ADD COLUMN IF NOT EXISTS {column} {declaration}"
    ), column
assert set(release_search["columns"]) == {"release_id", "title_tsv", *(column for column, _declaration, _expression in RELEASE_SEARCH_ATTRIBUTES)}
assert "release_search_capture_update_media" in release_search["maintenance"]
assert (
    "CREATE TRIGGER release_search_capture_update_media AFTER UPDATE OF media ON public.releases "
    "FOR EACH ROW WHEN (OLD.media IS DISTINCT FROM NEW.media)"
) in release_search_statements["releases release_search capture triggers"]

# catalog-api ranks and decade-facets masters by public.master_search (gm-database-schema-nu0c):
# pin its columns, index, values, maintenance, and the procedures the operator calls.
master_search = contract["master_search"]
master_search_statements = dict(_MASTER_SEARCH_STATEMENTS)
assert master_search["kind"] == "additive"
assert master_search["introduced_in_contract_version"] == contract["version"]
assert master_search["consumers"] == ["catalog-api"]
assert master_search["relation"] == MASTER_SEARCH_TABLE
master_search_table = " ".join(master_search_statements["master_search table"].split())
for column, declaration in master_search["columns"].items():
    column_type = declaration.split(",", 1)[0]
    assert re.search(rf"\b{column}\s+{re.escape(column_type)}", master_search_table), column
assert "year TEXT )" in master_search_table  # nullable
assert master_search["index"] == master_search_statements[MASTER_SEARCH_INDEX].removeprefix("CREATE INDEX IF NOT EXISTS ")
assert master_search["vector"].startswith(f"{MASTER_TITLE_TSVECTOR} of the master's data")
assert master_search["year"].startswith(f"{MASTER_YEAR} of the master's data verbatim")
assert master_search["backfill"].startswith("CALL public.master_search_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)")
assert (
    "CREATE OR REPLACE PROCEDURE public.master_search_backfill(batch_pages integer DEFAULT 1000, first_page bigint DEFAULT 0)"
    in (master_search_statements["master_search_backfill procedure"])
)
assert master_search["drift"].split(";", 1)[0] == "public.master_search_drift() RETURNS TABLE (missing bigint, orphaned bigint, stale bigint)"
assert (
    "CREATE OR REPLACE FUNCTION public.master_search_drift()\nRETURNS TABLE (missing bigint, orphaned bigint, stale bigint)"
    in (master_search_statements["master_search_drift function"])
)
assert "AFTER UPDATE OF data_id, data ON public.masters" in master_search_statements["masters master_search capture triggers"]

# discogs-sql-loader guards each entity upsert with the record's dump_version
# (gm-database-schema-af5t): every column the contract records is declared, nullable, on its table.
discogs_dump_version = contract["discogs_dump_version"]
assert discogs_dump_version["kind"] == "additive"
assert discogs_dump_version["introduced_in_contract_version"] == contract["version"]
assert discogs_dump_version["consumer"] == "discogs-sql-loader"
assert discogs_dump_version["columns"] == {f"public.{table}.dump_version": "TEXT NULL" for table in ("artists", "labels", "masters", "releases")}
entity_statements = dict(_entity_schema_statements())
for qualified_column in discogs_dump_version["columns"]:
    table = qualified_column.removeprefix("public.").removesuffix(".dump_version")
    assert entity_statements[f"{table} add dump_version column"] == f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS dump_version TEXT", table

# musicbrainz-sql-loader guards each entity upsert with the record's dump_version
# (gm-database-schema-ye1n): every column the contract records is declared, nullable, on its table.
dump_version = contract["musicbrainz_dump_version"]
assert dump_version["kind"] == "additive"
assert dump_version["introduced_in_contract_version"] == contract["version"]
assert dump_version["consumer"] == "musicbrainz-sql-loader"
assert dump_version["columns"] == {f"musicbrainz.{table}.dump_version": "TEXT NULL" for table in ("artists", "labels", "release_groups", "releases")}
for qualified_column in dump_version["columns"]:
    table = qualified_column.removesuffix(".dump_version")
    assert musicbrainz_statements[f"{qualified_column} column"] == f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS dump_version TEXT", table

# Both SQL loaders record what a reload saw in the loader_seen lists (gm-database-schema-uw6d):
# pin every list, its key, its storage, the crash-reset registry, and the functions they call.
seen_lists = contract["reload_seen_lists"]
seen_statements = dict(_SEEN_LIST_STATEMENTS)
assert seen_lists["kind"] == "additive"
assert seen_lists["introduced_in_contract_version"] == contract["version"]
assert seen_lists["consumers"] == ["discogs-sql-loader", "musicbrainz-sql-loader"]
assert seen_lists["schema"] == SEEN_LIST_SCHEMA
assert seen_statements[f"{SEEN_LIST_SCHEMA} schema"] == f"CREATE SCHEMA IF NOT EXISTS {SEEN_LIST_SCHEMA}"
assert set(seen_lists["lists"]) == {seen.relation for seen in SEEN_LISTS}
# gm-database-schema-6w1k: the four MusicBrainz entity kinds are reconciled by a list keyed on their mbid.
assert {seen.entity for seen in SEEN_LISTS if seen.row_id == "mbid"} == {
    f"musicbrainz.{t}" for t in ("artists", "labels", "release_groups", "releases")
}
for seen in SEEN_LISTS:
    entry = seen_lists["lists"][seen.relation]
    table = " ".join(seen_statements[f"{seen.relation} table"].split())
    assert entry["reconciles"] == seen.entity, seen.relation
    assert entry["seen_key"].startswith(f"{seen.key_type} NOT NULL"), seen.relation
    assert f"CREATE UNLOGGED TABLE {seen.relation} ( seen_at TIMESTAMPTZ NOT NULL DEFAULT now(), seen_key {seen.key_type} NOT NULL )" in table
    assert "WITH (autovacuum_vacuum_insert_threshold = -1)" in table
    assert "PRIMARY KEY" not in table and "UNIQUE" not in table, seen.relation
    assert not any(f" ON {seen.relation}" in statement for _name, statement in _SEEN_LIST_STATEMENTS), seen.relation  # index-free
    assert f"IF pg_catalog.to_regclass('{seen.relation}') IS NULL THEN" in table  # never recreated or emptied by a reapply
    if seen.row_id == "mbid":
        assert entry["seen_key"] == "UUID NOT NULL, the row's mbid", seen.relation
        assert seen.key == "e.mbid"
    elif seen.loader == "musicbrainz":
        assert entry["seen_key"].endswith(seen.key.replace("e.", "")), seen.relation
        assert seen.key.startswith(f"{SEEN_LIST_HASH_KEY}(")
    for function in (f"{seen.name}_stale", f"{seen.name}_shadow"):
        assert (
            f"CREATE OR REPLACE FUNCTION {SEEN_LIST_SCHEMA}.{function}(p_started_at timestamptz"
            in seen_statements[f"{SEEN_LIST_SCHEMA}.{function} function"]
        )
    stale = seen_statements[f"{SEEN_LIST_SCHEMA}.{seen.name}_stale function"]
    assert f"RETURNS TABLE ({seen.row_id} {seen.row_id_type})" in stale
    assert f"ERRCODE = '{SEEN_LIST_NOT_INTACT_SQLSTATE}'" in stale
    assert "stale.updated_at < p_started_at" in stale and "s.seen_at >= p_started_at" in stale
registry = seen_lists["registry"]
assert registry["relation"] == SEEN_LIST_REGISTRY
registry_table = " ".join(seen_statements[f"{SEEN_LIST_REGISTRY} table"].split())
assert registry_table.startswith(f"CREATE UNLOGGED TABLE IF NOT EXISTS {SEEN_LIST_REGISTRY} (")
for column, declaration in registry["columns"].items():
    assert f"{column} {declaration}" in registry_table, column
assert f"PRIMARY KEY ({', '.join(registry['primary_key'])})" in registry_table
assert f"opened_at <= started_at - {SEEN_LIST_CLOCK_MARGIN}" in registry["intact"]
assert f"p_started_at - interval '{SEEN_LIST_CLOCK_MARGIN}'" in seen_statements[f"{SEEN_LIST_SCHEMA}.intact function"]
for signature in seen_lists["functions"]:
    name = signature.split("(", 1)[0]
    if "<list>" in name:
        continue
    assert f"{name} function" in seen_statements, name
    assert f"CREATE OR REPLACE FUNCTION {signature.split(' RETURNS ', 1)[0]}" in seen_statements[f"{name} function"], signature
assert SEEN_LIST_ROLLBACK_STATEMENTS[0] == f"DROP SCHEMA IF EXISTS {SEEN_LIST_SCHEMA} CASCADE"
phases = [step["phase"] for step in seen_lists["consumer_rollout"]]
assert phases == ["expand", "shadow", "switch", "contract"], phases
# The lists follow the MusicBrainz tables whose key function they hash, and the registry precedes them.
order = [name for name, _statement in _schema_statements()]
assert order.index("musicbrainz.relationship_key function") < order.index(f"{SEEN_LIST_REGISTRY} table")
assert order.index(f"{SEEN_LIST_REGISTRY} table") < min(order.index(f"{seen.relation} table") for seen in SEEN_LISTS)

# Catalog-item supersession (ADR 0009's 2026-09-25 amendment) is consumed by
# catalog-api's merge steps, so every column, cause, key, and index the contract
# names must be in the statement that declares it.
supersession = contract["catalog_item_supersession"]
assert supersession["kind"] == "additive"
assert supersession["introduced_in_contract_version"] == contract["version"]
supersessions_statement = user_statements["catalog_item_supersessions table"]
assert supersession["supersessions"]["relation"] == "public.catalog_item_supersessions"
for column in supersession["supersessions"]["columns"]:
    assert f"\n            {column} " in supersessions_statement, column
causes = ", ".join(f"'{cause}'" for cause in supersession["supersessions"]["causes"])
assert f"CHECK (cause IN ({causes}))" in supersessions_statement
current_survivor = user_statements["idx_catalog_item_supersessions_superseded_id"]
assert current_survivor.startswith("CREATE UNIQUE INDEX IF NOT EXISTS")
assert current_survivor.endswith("ON catalog_item_supersessions (superseded_id) WHERE valid_to IS NULL")
ledger_statement = user_statements["catalog_item_moves table"]
assert supersession["ledger"]["relation"] == "public.catalog_item_moves"
for column in supersession["ledger"]["columns"]:
    assert f"\n            {column} " in ledger_statement, column
tables = ", ".join(f"'{table}'" for table in supersession["ledger"]["tables"])
assert f"CHECK (table_name IN ({tables}))" in ledger_statement
assert f"UNIQUE ({', '.join(supersession['ledger']['unique'])})" in ledger_statement
assert "CREATE OR REPLACE FUNCTION public.resolve_catalog_item(native_id UUID)" in user_statements["resolve_catalog_item function"]
for index in supersession["dependent_indexes"]:
    assert index in user_statements, index

# The Identity Ledger's dated link history is written by catalog-api (the
# full-export backfill) and musicbrainz-sql-loader (live loads). Pin its
# columns, closed CHECK sets, idempotence key, and indexes to the statements.
link_events = contract["identity_link_events"]
link_events_statement = user_statements["identity_link_events table"]
assert link_events["kind"] == "additive"
assert link_events["introduced_in_contract_version"] == contract["version"]
assert link_events["relation"] == "public.identity_link_events"
for column in link_events["columns"]:
    assert f"\n            {column} " in link_events_statement, column
for check, column in (("provider", "provider"), ("events", "event"), ("dated_from", "dated_from")):
    allowed = ", ".join(f"'{value}'" for value in link_events["checks"][check])
    if check == "provider":
        assert f"CHECK (provider = {allowed})" in link_events_statement
    else:
        assert f"CHECK ({column} IN ({allowed}))" in link_events_statement
assert f"CONSTRAINT {link_events['checks']['link_matches_event']['constraint']} CHECK" in link_events_statement
idempotence = link_events["idempotence_key"]
assert f"CONSTRAINT {idempotence['constraint']}\n                UNIQUE ({', '.join(idempotence['columns'])})" in link_events_statement
for index in link_events["indexes"]:
    name = index.split(" ", 1)[0]
    assert index == user_statements[name].removeprefix("CREATE INDEX IF NOT EXISTS "), name

# Event idempotency across activity.events' partitions is relied on by
# catalog-api's insert and erasure paths. Pin the key table's columns and key,
# its immutability rule, the claim trigger and its guarded backfill, the
# erasure and retention closures, and the occurrence key writers name.
event_keys = contract["activity_event_idempotency"]
activity_statements = dict(_ACTIVITY_STATEMENTS)
assert event_keys["kind"] == "additive"
assert event_keys["introduced_in_contract_version"] == contract["version"]
assert event_keys["consumers"] == ["catalog-api"]
assert event_keys["relation"] == "activity.event_idempotency"
event_keys_statement = activity_statements["activity.event_idempotency table"]
assert f"CREATE TABLE IF NOT EXISTS {event_keys['relation']} (" in event_keys_statement
for column in event_keys["columns"]:
    assert f"\n            {column} " in event_keys_statement, column
assert f"PRIMARY KEY ({', '.join(event_keys['primary_key'])})" in event_keys_statement
assert event_keys["primary_key"][0] == "subject_id"
assert event_keys["immutability"].startswith("activity.reject_key_mutation():")
assert "CREATE OR REPLACE FUNCTION activity.reject_key_mutation()" in activity_statements["activity.reject_key_mutation function"]
assert (
    f"ON {event_keys['relation']}\n            FOR EACH ROW EXECUTE FUNCTION activity.reject_key_mutation()"
    in activity_statements["activity.event_idempotency reject_mutation trigger"]
)
claim = event_keys["claim"]
assert f"CREATE OR REPLACE FUNCTION {claim['function']}" in activity_statements["activity.claim_idempotency_key function"]
claim_trigger_statement = activity_statements["activity.events claim_idempotency_key trigger"]
assert f"CREATE OR REPLACE TRIGGER {claim['trigger']}\n" in claim_trigger_statement
assert f"tgname = '{claim['trigger']}'" in claim_trigger_statement
assert f"EXECUTE FUNCTION {claim['function']};" in claim_trigger_statement
assert event_keys["retained_unique_key"] in activity_statements["activity.events table"]
erasure = event_keys["erasure"]
for release, statement_name, table in (
    ("event_release", "activity.events release_idempotency_key trigger", "activity.events"),
    ("subject_release", "activity.user_subjects release_idempotency_keys trigger", "activity.user_subjects"),
):
    trigger_name = erasure[release].split(",", 1)[0]
    assert f"CREATE OR REPLACE TRIGGER {trigger_name}\n            AFTER DELETE ON {table}\n" in activity_statements[statement_name], release
assert erasure["count"].startswith("activity.erasures.idempotency_keys_deleted,")
assert "idempotency_keys_deleted BIGINT" in activity_statements["activity.erasures table"]
assert activity_statements["activity.erasures add idempotency_keys_deleted"] == (
    "ALTER TABLE activity.erasures ADD COLUMN IF NOT EXISTS idempotency_keys_deleted BIGINT"
)
retention = event_keys["retention"]
purge_signature, purge_returns = retention["function"].split(" RETURNS ")
purge_statement = activity_statements["activity.purge_idempotency_keys function"]
assert f"CREATE OR REPLACE FUNCTION {purge_signature}\n        RETURNS {purge_returns}\n" in purge_statement
purge_index = retention["index"].split(" ", 1)[0]
assert retention["index"] == activity_statements[purge_index].removeprefix("CREATE INDEX IF NOT EXISTS ")

# The precomputed Identity Ledger is read and refreshed by catalog-api. Pin the
# maintenance order, every table's columns, unique key and read indexes, the state
# row, the sources, and the function's signature to the statements.
ledger = contract["identity_ledger_precompute"]
ledger_statements = dict(_IDENTITY_LEDGER_STATEMENTS)
assert ledger["kind"] == "additive"
assert ledger["introduced_in_contract_version"] == contract["version"]
assert ledger["consumers"] == ["catalog-api"]
assert ledger["refresh"]["order"] == list(IDENTITY_LEDGER_VIEWS)
assert list(ledger["views"]) == list(IDENTITY_LEDGER_VIEWS)
contracted_indexes = set()
for view, shape in ledger["views"].items():
    view_statement = ledger_statements[f"{view} table"]
    assert f"CREATE TABLE IF NOT EXISTS {view} (" in view_statement, view
    for column in shape["columns"]:
        assert re.search(rf"\b{column}\b", view_statement), (view, column)
    unique = shape["unique"]
    assert (
        ledger_statements[unique["index"]] == f"CREATE UNIQUE INDEX IF NOT EXISTS {unique['index']} ON public.{view} ({', '.join(unique['columns'])})"
    )
    contracted_indexes.add(unique["index"])
    for index in shape["indexes"]:
        name = index.split(" ", 1)[0]
        assert index == ledger_statements[name].removeprefix("CREATE INDEX IF NOT EXISTS "), name
        contracted_indexes.add(name)
for index in ledger["refresh"]["maintenance_indexes"]:
    name = index.split(" ", 1)[0]
    assert index == ledger_statements[name].removeprefix("CREATE INDEX IF NOT EXISTS "), name
    contracted_indexes.add(name)
assert contracted_indexes == {name for name in ledger_statements if name.startswith("idx_")}
assert ledger["refresh"]["sources"] == [table for table, _function in _LEDGER_SOURCES]
assert list(ledger["stores"]) == list(IDENTITY_LEDGER_STORES)
for store in IDENTITY_LEDGER_STORES:
    assert f"CREATE TABLE IF NOT EXISTS {store} (" in ledger_statements[f"{store} table"], store
for table, _function in _LEDGER_SOURCES:
    assert f"{table} identity ledger capture triggers" in ledger_statements, table
verify_signature = ledger["refresh"]["verify"].split(" runs ", 1)[0]
assert (
    f"CREATE OR REPLACE FUNCTION {verify_signature.split(' RETURNS ')[0]}\nRETURNS {verify_signature.split(' RETURNS ')[1]}\n"
    in ledger_statements["identity_ledger_verify function"]
)
refresh_state = ledger["refresh_state"]
refresh_state_statement = ledger_statements["identity_ledger_refresh_state table"]
assert refresh_state["relation"] == "public.identity_ledger_refresh_state"
assert "CREATE TABLE IF NOT EXISTS identity_ledger_refresh_state" in refresh_state_statement
for column in refresh_state["columns"]:
    assert f"\n            {column} " in refresh_state_statement, column
signature, returns = ledger["refresh"]["function"].split(" RETURNS ")
refresh_statement = ledger_statements["identity_ledger_refresh function"]
assert f"CREATE OR REPLACE FUNCTION {signature}\nRETURNS {returns}\n" in refresh_statement

# The graph schema is recorded as an additive object of contract v1. Every count
# and every relation below is read back from the statement list rather than
# restated, so a relation added, removed, or reshaped in `groovemap_schema.pg` fails this
# check instead of silently making the contract a stale description of the schema
# consumers read.
graph = contract["graph_schema"]
statement_names = [name for name, _ in _GRAPH_STATEMENTS]
view_statements = {name.removesuffix(" view"): body for name, body in _GRAPH_STATEMENTS if name.endswith(" view")}
table_statements = {name.removesuffix(" table"): body for name, body in _GRAPH_STATEMENTS if name.endswith(" table")}
declared_shapes = {
    **{name.removeprefix("graph."): "view" for name in view_statements},
    **{name.removeprefix("graph."): "table" for name in table_statements},
}

assert graph["schema"] == GRAPH_SCHEMA
assert graph["kind"] == "additive"
assert graph["availability"] == "unconditional"
assert graph["introduced_in_contract_version"] == contract["version"]
assert graph["views"] == len(view_statements)
assert graph["tables"] == len(table_statements)
assert graph["relation_count"] == len(declared_shapes)
assert graph["functions"] == sorted(name.removesuffix(" function") for name in statement_names if name.endswith(" function"))

# Every relation carries its shape and the service that writes it. A consumer
# reading a relation needs both: the shape says whether an index is available,
# and the owner says who to chase when the relation is empty. The owner is the
# one thing here the statement list cannot prove, so it is checked for being a
# known service rather than for being correct.
OWNERS = {
    "catalog-api",
    "discogs-sql-loader",
    "discogs-sql-loader, catalog-api",
    "discogs-sql-loader, musicbrainz-sql-loader",
    "musicbrainz-sql-loader",
}
relations = graph["relations"]
assert set(relations) == set(declared_shapes), set(relations) ^ set(declared_shapes)
for relation, recorded in relations.items():
    assert recorded["shape"] == declared_shapes[relation], relation
    assert recorded["owner"] in OWNERS, relation

# `graph.release_degree` is the one relation the coverage spike records as split
# across two owners, and it must stay recorded as such: a loader-written base
# count plus a live count over the personal tables catalog-api writes.
assert relations["release_degree"]["owner"] == "discogs-sql-loader, catalog-api"
assert relations["release_degree"]["shape"] == "view"
assert relations["release_degree_base"]["shape"] == "table"

# Four labels carry counters Neo4j carries as node properties of the same node,
# so each binds a view joining its storage relation to its counter relation
# rather than the storage relation itself. The counters recorded here are the
# parity claim, and every one is checked against the relation that publishes it.
counters = graph["counter_properties"]
assert counters["kind"] == "additive"
assert counters["availability"] == "unconditional"
for label, recorded in counters["labels"].items():
    element = recorded["element_table"]
    assert element == f"{GRAPH_SCHEMA}.{label}_vertex", label
    body = view_statements[element]
    assert f"{GRAPH_SCHEMA}.{recorded['counters'].removeprefix(f'{GRAPH_SCHEMA}.')}" in table_statements, label
    assert f"LEFT JOIN {recorded['counters']} AS" in body, label
    for column in recorded["properties"]:
        assert f"AS {column}" in body, f"{label}.{column}"

# Properties and edges Neo4j carries that the relational contract does not
# publish. They are recorded rather than left unmentioned, and the record is
# held to the same standard as the parity claim above: nothing may be listed as
# both published and Neo4j-only, and no Neo4j-only relationship may be a type
# the path function walks or a relation this schema declares.
neo4j_only = graph["neo4j_only"]
assert neo4j_only["kind"] == "additive"
assert neo4j_only["availability"] == "unconditional"
assert neo4j_only["decision"]
artist_only = neo4j_only["artist_properties"]
published = counters["labels"][artist_only["label"]]["properties"]
assert artist_only["published"] == published, "artist counters published != recorded"
assert not set(artist_only["neo4j_only"]) & set(published)
artist_view = view_statements[f"{GRAPH_SCHEMA}.{artist_only['label']}_vertex"]
for column in artist_only["neo4j_only"]:
    assert f"AS {column}" not in artist_view, f"{column} is published, so it is not Neo4j-only"
for edge, recorded in neo4j_only["relationships"].items():
    assert edge not in _PATH_RELATIONSHIP_TYPES.values(), edge
    assert recorded["in_shortest_path_types"] is False, edge
    assert not any(edge.lower() == name for name in declared_shapes), edge
# HAS_STYLE stays Neo4j-only for as long as the relation that would publish it is not declared: once
# graph.label_style exists this record is stale and must move to the published relations.
assert "label_style" not in declared_shapes, "graph.label_style is declared, so HAS_STYLE is no longer Neo4j-only"
assert f"{GRAPH_SCHEMA}.label_style" in neo4j_only["relationships"]["HAS_STYLE"]["would_publish_as"]
assert neo4j_only["node_properties"]["ExtractionCompletion.stats_version"]["reader"] == "catalog-api"
assert set(neo4j_only["node_properties"]) == {"ExtractionCompletion.stats_version", "MaintenanceCheckpoint.run_key"}

storage_only = {name for name, shape in declared_shapes.items() if shape == "table"}

# The cross-provenance MEMBER_OF union. It is a table the path functions read
# rather than a relationship type Neo4j carries, so it binds no label, and it is
# the one relation with a refresh owner distinct from the loader that writes the
# rows it reads: nothing writes it a row at a time, so the contract has to name
# who rebuilds it and on what.
union = graph["member_of_union"]
assert union["kind"] == "additive"
assert union["availability"] == "unconditional"
assert union["relation"] == f"{GRAPH_SCHEMA}.artist_member_of"
assert union["function"] == f"{GRAPH_SCHEMA}.refresh_artist_member_of"
assert union["function"] in graph["functions"]
assert union["refresh_owner"] in OWNERS
assert union["refresh_owner"] == "discogs-sql-loader"
# A second owner: musicbrainz-sql-loader refreshes on its own extraction_complete latch,
# so the refresh functions serialize on a transaction-scoped advisory lock.
assert union["refresh_owners"] == ["discogs-sql-loader", "musicbrainz-sql-loader"]
assert union["refresh_order"] == [union["function"], f"{GRAPH_SCHEMA}.refresh_vertex_degree"]
assert union["refresh_lock"]["kind"] == "pg_advisory_xact_lock"
assert f"pg_advisory_xact_lock({union['refresh_lock']['key']})" in dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.refresh_artist_member_of function"]
assert union["refresh_latch"] == "extraction_complete"
assert union["relation"].removeprefix(f"{GRAPH_SCHEMA}.") in storage_only
assert declared_shapes[union["relation"].removeprefix(f"{GRAPH_SCHEMA}.")] == "table"
assert relations["artist_member_of"]["owner"] == union["refresh_owner"]
# Both provenances are named, and both are read out of the relation body rather
# than restated: a source the union stopped reading fails this check.
union_body = dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.refresh_artist_member_of function"]
for source in union["sources"]:
    assert f"FROM {source} AS" in union_body or f"JOIN {source} AS" in union_body, source
assert union["key"] == ["member_artist_id", "group_artist_id", "source"]
assert f"PRIMARY KEY ({', '.join(union['key'])})" in table_statements[union["relation"]]
assert f"ON {union['relation']} {union['reverse_index']}" in "\n".join(statement for name, statement in _GRAPH_STATEMENTS if name.endswith(" index"))

# The per-vertex degree that orders frontier expansion. It is derived from ten
# relations rather than written a row at a time, so — like the MEMBER_OF union —
# the contract has to name who rebuilds it and on what latch. Every source and
# every vertex kind is read back out of the relation list rather than restated,
# so a path relation added to or dropped from the traversal surface fails this
# check instead of leaving the contract describing a surface that moved.
degree = graph["vertex_degree"]
assert degree["kind"] == "additive"
assert degree["availability"] == "unconditional"
assert degree["relation"] == f"{GRAPH_SCHEMA}.vertex_degree"
assert degree["function"] == f"{GRAPH_SCHEMA}.refresh_vertex_degree"
assert degree["function"] in graph["functions"]
assert degree["refresh_owner"] in OWNERS
assert degree["refresh_owner"] == "discogs-sql-loader"
assert degree["refresh_owners"] == union["refresh_owners"]
assert degree["refresh_order"] == union["refresh_order"]
assert degree["refresh_lock"]["kind"] == "pg_advisory_xact_lock"
assert f"pg_advisory_xact_lock({degree['refresh_lock']['key']})" in dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.refresh_vertex_degree function"]
assert degree["refresh_latch"] == "extraction_complete"
assert degree["refresh_latch"] == union["refresh_latch"]
assert degree["relation"].removeprefix(f"{GRAPH_SCHEMA}.") in storage_only
assert declared_shapes[degree["relation"].removeprefix(f"{GRAPH_SCHEMA}.")] == "table"
assert relations["vertex_degree"]["owner"] == degree["refresh_owner"]
assert degree["key"] == ["kind", "key"]
assert f"PRIMARY KEY ({', '.join(degree['key'])})" in table_statements[degree["relation"]]
# The ten relations it sums, both directions of each, and nothing else.
assert degree["sources"] == [f"{GRAPH_SCHEMA}.{relation}" for relation, _sk, _sc, _tk, _tc in _PATH_RELATIONS]
assert len(degree["sources"]) == 10
# The union is one of them, which is why the refresh runs after the union's.
assert f"{GRAPH_SCHEMA}.artist_member_of" in degree["sources"]
degree_body = dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.refresh_vertex_degree function"]
for source in degree["sources"]:
    assert degree_body.count(f"FROM {source}\n") == 2, source
assert degree["vertex_kinds"] == _VERTEX_KIND_NAMES
assert {kind for _r, source, _sc, target, _tc in _PATH_RELATIONS for kind in (source, target)} == set(degree["vertex_kinds"])
# The one judgement call the relation makes, recorded rather than inferred: the
# union keys on `source`, so a membership both provenances assert is two rows
# and an expansion of that vertex really does scan both.
assert degree["counts_a_dual_provenance_membership"] == "twice"

# The shortest-path function. It is the one declared object that READS the
# traversal surface rather than writing it, so what the contract has to record
# is not an owner but what it walks, what it returns, and the state it needs —
# and every one of those is read back out of the rendered function rather than
# restated, so a relation dropped from the surface or a bound moved in the clamp
# fails this check instead of leaving the contract describing a function that
# moved underneath it.
path_function = graph["path_function"]
path_body = dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.find_shortest_path function"]
assert path_function["kind"] == "additive"
assert path_function["availability"] == "unconditional"
assert path_function["function"] == f"{GRAPH_SCHEMA}.find_shortest_path"
assert path_function["function"] in graph["functions"]
assert path_function["declared_as"].startswith(f"{path_function['function']}(")
# The clamp `catalog-api` applies to the same argument, with the same bounds.
assert path_function["clamped_to"] == [PATH_MIN_DEPTH, PATH_MAX_DEPTH]
assert path_function["default_max_depth"] == PATH_DEFAULT_DEPTH
assert f"cap := greatest({PATH_MIN_DEPTH}, least(coalesce(max_depth, {PATH_DEFAULT_DEPTH}), {PATH_MAX_DEPTH}));" in path_body
assert f"max_depth int DEFAULT {PATH_DEFAULT_DEPTH}" in path_body
assert "RETURNS TABLE (found boolean, depth int, nodes text[], rels text[])" in path_body
# The same ten relations the degree sums, and both directions of each, because
# the surface is undirected and the degree that orders the walk is a sum over
# exactly what the walk traverses.
assert path_function["traverses"] == degree["sources"]
assert path_function["undirected"] is True
for source in path_function["traverses"]:
    assert path_body.count(f"FROM {source} AS edge\n") == 4, source
# It reads the degree to order its expansion, and writes nothing at all.
assert path_function["reads"] == [degree["relation"]]
assert path_function["writes"] == "nothing"
for relation in declared_shapes:
    for verb in ("INSERT INTO", "UPDATE", "DELETE FROM"):
        assert f"{verb} {GRAPH_SCHEMA}.{relation}" not in path_body, f"{verb} {relation}"
# One request-scoped relation, and the three properties the spike is emphatic
# about: session-scoped, emptied by the commit, and no second frontier relation.
seen_set = path_function["seen_set"]
assert seen_set["relation"] == f"pg_temp.{PATH_SEEN_RELATION}"
assert seen_set["shape"] == "TEMPORARY table, ON COMMIT DELETE ROWS"
assert f"CREATE TEMPORARY TABLE {PATH_SEEN_RELATION} (" in path_body
assert ") ON COMMIT DELETE ROWS;" in path_body
assert path_body.count("CREATE TEMPORARY TABLE") == 1
assert f"PRIMARY KEY ({', '.join(seen_set['key'])})" in path_body
assert f"CREATE INDEX {PATH_SEEN_RELATION}_level ON pg_temp.{PATH_SEEN_RELATION} {seen_set['secondary_index']};" in path_body
# Every one of the six relationship types `rels[]` can report is named, and each
# is a type a path query traverses rather than a provenance.
assert set(_PATH_RELATIONSHIP_TYPES) == {relation.removeprefix(f"{GRAPH_SCHEMA}.") for relation in path_function["traverses"]}
for relationship in set(_PATH_RELATIONSHIP_TYPES.values()):
    assert relationship in path_function["rels"], relationship
    assert f"'{relationship}'::text AS rel" in path_body, relationship
assert "edge.source" not in path_body

# The bounded Explore function walks the same surface with the same temporary
# relation, but it is a one-sided breadth-first walk and therefore does not read
# vertex_degree. Its row limit is a safety boundary: allowing NULL would restore
# the full three-hop traversal the spike measured at 21.4 seconds.
explore_function = graph["explore_function"]
explore_body = dict(_GRAPH_STATEMENTS)[f"{GRAPH_SCHEMA}.explore_traversal function"]
assert explore_function["kind"] == "additive"
assert explore_function["availability"] == "unconditional"
assert explore_function["function"] == f"{GRAPH_SCHEMA}.explore_traversal"
assert explore_function["function"] in graph["functions"]
assert explore_function["declared_as"].startswith(f"{explore_function['function']}(")
assert explore_function["clamped_to"] == [EXPLORE_MIN_HOPS, EXPLORE_MAX_HOPS]
assert explore_function["default_hops"] == EXPLORE_DEFAULT_HOPS
assert explore_function["default_row_limit"] == EXPLORE_DEFAULT_ROW_LIMIT
assert f"hops      int DEFAULT {EXPLORE_DEFAULT_HOPS}" in explore_body
assert f"row_limit int DEFAULT {EXPLORE_DEFAULT_ROW_LIMIT}" in explore_body
assert "RETURNS TABLE (id text, name text, type text, path_names text[], rel_types text[], dist int)" in explore_body
assert f"cap := greatest({EXPLORE_MIN_HOPS}, least(coalesce(hops, {EXPLORE_DEFAULT_HOPS}), {EXPLORE_MAX_HOPS}));" in explore_body
assert explore_function["traverses"] == degree["sources"]
assert explore_function["undirected"] is True
for source in explore_function["traverses"]:
    assert explore_body.count(f"FROM {source} AS edge\n") == 2, source
assert explore_function["seen_set"] == seen_set["relation"]
assert f"CREATE TEMPORARY TABLE {PATH_SEEN_RELATION} (" in explore_body
assert explore_body.count("CREATE TEMPORARY TABLE") == 1
assert explore_function["writes"] == "nothing"
for relation in declared_shapes:
    for verb in ("INSERT INTO", "UPDATE", "DELETE FROM"):
        assert f"{verb} {GRAPH_SCHEMA}.{relation}" not in explore_body, f"{verb} {relation}"
assert explore_function["row_limit"] == {"mandatory": True, "minimum": 0, "null_rejected": True}
assert "IF row_limit IS NULL THEN" in explore_body
assert "IF row_limit < 0 THEN" in explore_body
assert "EXIT walk WHEN qualifying >= row_limit;" in explore_body
assert "LIMIT row_limit" in explore_body
assert explore_function["qualifying_vertex_kinds"] == ["artist", "label", "genre", "style"]
assert "WITH RECURSIVE back AS" in explore_body
assert "graph.vertex_degree" not in explore_body

# Appending a column is the only view change safe to ship on its own; the engine
# enforces the rest by refusing the replacement.
evolution = graph["view_evolution"]
assert evolution["rule"] == "append-only"
assert contract["compatibility"]["consumer_rollout"] in evolution["migration"]
assert evolution["forbidden"] == [
    "dropping a column",
    "renaming a view or a view column",
    "reordering columns",
    "retyping a column",
]


def free_text_key_columns(key: str) -> list[str]:
    """Return the columns of one unique key, reading through the function hashing them."""
    return [member.strip() for member in re.sub(r"graph\.\w+\(([^)]*)\)", r"\1", key).split(",")]


# A free-text key is declared in one place and recorded in the other, so a relation
# moved onto the hash, or a key column dropped from it, has to be recorded.
free_text_keys = graph["free_text_keys"]
assert free_text_keys["kind"] == "additive"
assert free_text_keys["availability"] == "unconditional"
assert free_text_keys["function"] in graph["functions"]
assert free_text_keys["credit_key_function"] in graph["functions"]
assert sorted(free_text_keys["relations"]) == sorted(_FREE_TEXT_KEYS)
for relation, recorded in free_text_keys["relations"].items():
    entry = _FREE_TEXT_KEYS[relation]
    assert recorded["key"] == free_text_key_columns(entry.key), relation
    assert recorded["lookup"] == entry.lookup, relation
    assert recorded["not_null_restored"] == entry.not_null, relation

# Every vertex key is a published column now, not an appended restatement. The
# contract records the retirement; this is what proves it happened.
keys = graph["key_columns"]
assert keys["kind"] == "additive"
assert keys["availability"] == "unconditional"
assert "type" not in keys, "key columns are not all text; the per-type record is key_columns.types"
key_types = keys["types"]
assert sorted(key_types) == ["bigint", "char", "text", "uuid"]


def table_columns(statement: str) -> dict[str, str]:
    """Return `column -> declared type` for one `CREATE TABLE` body."""
    columns: dict[str, str] = {}
    for line in statement.splitlines():
        match = re.match(r'\s+(\w+)\s+("char"|\w+)', line)
        if match and match.group(1).upper() not in {"PRIMARY", "UNIQUE", "CONSTRAINT"}:
            columns[match.group(1)] = match.group(2).lower()
    return columns


def table_key(relation: str, statement: str, columns: dict[str, str]) -> list[str]:
    """Return the key columns of one `CREATE TABLE` body, or of its free-text unique index."""
    free_text_key = _FREE_TEXT_KEYS.get(relation.removeprefix("graph."))
    if free_text_key:
        return free_text_key_columns(free_text_key.key)
    composite = re.search(r"PRIMARY KEY \(([^)]*)\)", statement)
    if composite:
        return [name.strip() for name in composite.group(1).split(",")]
    return [name for name in columns if re.search(rf"\b{name}\s+\S+\s+PRIMARY KEY", statement)]


# Tables: every primary-key column's declared type is derived from the DDL, so a
# table key that is not text cannot go unrecorded here.
derived_table_keys: dict[str, set[str]] = {}
for relation, statement in table_statements.items():
    declared = table_columns(statement)
    for column in table_key(relation, statement, declared):
        derived_table_keys.setdefault(declared[column], set()).add(f"{relation}.{column}")
assert set(derived_table_keys) <= {"text", "bigint", '"char"'}, sorted(derived_table_keys)
assert derived_table_keys["bigint"] == {name for name in key_types["bigint"] if "mb_rel_*" not in name}
assert key_types["char"] == sorted(derived_table_keys['"char"'])

# Views: a published key column is an alias of a source column, so pin the alias
# in the view body and the source column's type in the DDL it reads.
public_ddl = {**user_statements, **dict(_MUSICBRAINZ_TABLES)}
VIEW_KEYS = {
    "graph.app_user.user_id": ("users", "id", "uuid"),
    "graph.catalog_item.item_id": ("catalog_items", "id", "uuid"),
    "graph.collected.collection_id": ("user_collections", "id", "uuid"),
    "graph.collected.user_id": ("user_collections", "user_id", "uuid"),
    "graph.wants.wantlist_id": ("user_wantlists", "id", "uuid"),
    "graph.wants.user_id": ("user_wantlists", "user_id", "uuid"),
    "graph.owns.owned_copy_id": ("owned_copies", "id", "uuid"),
    "graph.owns.user_id": ("owned_copies", "user_id", "uuid"),
    "graph.owns.item_id": ("owned_copies", "item_id", "uuid"),
    "graph.owns.artifact_id": ("owned_copies", "artifact_id", "uuid"),
    "graph.owns.collection_row_id": ("owned_copies", "collection_row_id", "uuid"),
    "graph.mb_artist.mbid": ("musicbrainz.artists", "mbid", "uuid"),
    "graph.mb_label.mbid": ("musicbrainz.labels", "mbid", "uuid"),
    "graph.mb_release.mbid": ("musicbrainz.releases", "mbid", "uuid"),
    "graph.mb_release_group.mbid": ("musicbrainz.release_groups", "mbid", "uuid"),
    # A Discogs entity key is varchar at rest and published as text, so the view
    # body must carry the cast.
    "graph.collected.release_id": ("releases", "data_id", "text"),
    "graph.wants.release_id": ("releases", "data_id", "text"),
}
CAST_TO_TEXT = {"graph.collected.release_id", "graph.wants.release_id"}
for view in (name for name in view_statements if name.startswith("graph.mb_rel_")):
    VIEW_KEYS[f"{view}.source_mbid"] = ("musicbrainz.relationships", "source_mbid", "uuid")
    VIEW_KEYS[f"{view}.target_mbid"] = ("musicbrainz.relationships", "target_mbid", "uuid")
    VIEW_KEYS[f"{view}.relationship_id"] = ("musicbrainz.relationships", "id", "bigint")


def source_type(table: str, column: str) -> str:
    """Return the declared type of `column` in `table`, a public or `musicbrainz.`-qualified table."""
    if table == "releases":  # a Discogs entity table, built from a template rather than a literal
        assert "data_id    VARCHAR PRIMARY KEY" in repr(
            next(statement for name, statement in _entity_schema_statements() if name == "releases table")
        )
        return "varchar"
    statement = public_ddl[f"{table} table"]
    return table_columns(statement)[column]


def contract_names(kind: str) -> set[str]:
    """Expand the contract's `graph.mb_rel_*` wildcard against the declared views."""
    names: set[str] = set()
    for entry in key_types[kind]:
        if "mb_rel_*" in entry:
            suffix = entry.rsplit(".", 1)[1]
            names |= {f"{view}.{suffix}" for view in view_statements if view.startswith("graph.mb_rel_")}
        else:
            names.add(entry)
    return names


for kind in ("uuid",):
    assert contract_names(kind) == {name for name, (*_, declared) in VIEW_KEYS.items() if declared == kind}, kind
assert contract_names("bigint") == derived_table_keys["bigint"] | {name for name, (*_, declared) in VIEW_KEYS.items() if declared == "bigint"}
for name, (table, column, kind) in VIEW_KEYS.items():
    view, alias = name.rsplit(".", 1)
    if name in CAST_TO_TEXT:
        assert source_type(table, column) == "varchar", name
        assert re.search(rf"\b\w+\.{column}::text\s+AS\s+{alias}\b", view_statements[view]), name
        continue
    assert source_type(table, column) == kind, name
    assert re.search(rf"\b\w+\.{column}\s+AS\s+{alias}\b", view_statements[view]), name

# Every Discogs vertex view casts its id to text; the retired restatements stay retired.
for entity, view in (("artists", "artist"), ("labels", "label"), ("masters", "master"), ("releases", "release")):
    assert f"{entity}.data_id::text" in view_statements[f"graph.{view}"], view
assert derived_table_keys["text"]
for body in (*view_statements.values(), *table_statements.values()):
    for retired in ("artist_key", "label_key", "master_key", "release_key"):
        assert retired not in body, retired

# The bootstrap fill is recorded as the one declared object that writes a graph
# row, and as writing none of them authoritatively. What it fills is read back
# from the fill order rather than restated, so a relation that becomes a table
# without being added to the fill fails this check rather than shipping as a
# table the bootstrap silently leaves empty.
bootstrap = graph["bootstrap"]
assert bootstrap["kind"] == "additive"
assert bootstrap["availability"] == "unconditional"
assert bootstrap["authority"] == "none"
assert bootstrap["function"] == "graph.bootstrap_fill"
assert bootstrap["function"] in graph["functions"]
assert bootstrap["fills"] == sorted(_BOOTSTRAP_FILL_ORDER)
assert set(bootstrap["fills"]) == {relation for relation, shape in declared_shapes.items() if shape == "table"}
assert "NOT authoritative" in bootstrap["note"]

assert "property_graph" not in contract["graph_schema"]

assert __version__ == version

# The applied-version record names the relation the initializer writes, with the declared columns.
schema_version = contract["schema_version"]
assert schema_version["kind"] == "additive"
assert schema_version["relation"] == SCHEMA_VERSION_TABLE
assert schema_version["writer"] == "database-schema"
declared_version_columns = load_declared_columns()[SCHEMA_VERSION_TABLE].columns
assert {f"database_schema_version.{column}" for column in declared_version_columns} == set(schema_version["columns"])
assert all(shape.not_null for shape in declared_version_columns.values())
