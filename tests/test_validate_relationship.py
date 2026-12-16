# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""validate_relationship checks a relationship against the data and records it.

A model asked to confirm inferred relationships ran its own queries and wrote
free-form triples into a side graph nothing reads: the relationship stayed
"inferred, medium", the result was not in the ontology file, and a
regeneration forgot it. The tool measures a relationship the same way every
time and records the verdict in the ontology, in the workspace, and on joins.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import sqlglot
from fastmcp import Client
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS
from sqlglot import exp

import src.main as main_module
import src.server_state as state_module
from src.handlers import connection as connection_handler
from src.handlers.graphrag import _attach_validations
from src.main import mcp
from src.relationship_validation import (
    STATUS_CONFIRMED,
    STATUS_NO_DATA,
    STATUS_PARTIAL,
    STATUS_REFUTED,
    STATUS_TARGET_NOT_UNIQUE,
    RelationshipRef,
    build_check_queries,
    classify,
    find_relationships,
    is_composite_key,
    relationship_key,
)
from src.server_state import ServerState

OBA = Namespace("https://ralforion.com/ns/oba#")


class TestClassify:
    @pytest.mark.parametrize(
        ("counts", "status"),
        [
            ((100, 100, 10, 10), STATUS_CONFIRMED),
            ((1000, 991, 10, 10), STATUS_CONFIRMED),
            ((100, 95, 10, 10), STATUS_PARTIAL),
            ((100, 40, 10, 10), STATUS_REFUTED),
            ((100, 100, 12, 10), STATUS_TARGET_NOT_UNIQUE),
            ((0, 0, 10, 10), STATUS_NO_DATA),
        ],
    )
    def test_the_verdict_for_measured_counts(self, counts, status):
        assert classify(*counts)[0] == status


class TestQueries:
    REF = RelationshipRef(
        from_table="Purchases",
        column="SupplierID",
        to_table="Suppliers",
        to_column="ID",
        from_schema="Gold",
        to_schema="Gold",
        property_uri="http://e/p",
    )

    def test_identifiers_keep_their_case_in_each_dialect(self):
        postgres, _ = build_check_queries(self.REF, "postgresql")
        mysql, _ = build_check_queries(self.REF, "mysql")
        bigquery, _ = build_check_queries(self.REF, "bigquery")

        assert '"Gold"."Purchases"' in postgres and '"SupplierID"' in postgres
        assert "`Gold`.`Purchases`" in mysql
        assert "`Gold`.`Purchases`" in bigquery

    def test_a_name_from_an_uploaded_ontology_cannot_break_out(self):
        hostile = RelationshipRef(
            from_table='p"; DROP TABLE x; --',
            column="c",
            to_table="t",
            to_column="id",
            from_schema="main",
            to_schema="main",
            property_uri="http://e/p",
        )

        coverage, _ = build_check_queries(hostile, "postgresql")

        # Parsed back: one SELECT, whose source table is the name verbatim.
        statements = sqlglot.parse(coverage, dialect="postgres")
        assert len(statements) == 1
        assert isinstance(statements[0], exp.Select)
        tables = {t.name for t in statements[0].find_all(exp.Table)}
        assert 'p"; DROP TABLE x; --' in tables

    def test_the_match_is_counted_with_case_in_every_dialect(self):
        """IF(...) is how some dialects write a condition, and Dremio rejects it."""
        for db_type in ("postgresql", "mysql", "clickhouse", "dremio", "databricks"):
            coverage, _ = build_check_queries(self.REF, db_type)
            assert "CASE WHEN" in coverage and "IF(" not in coverage, db_type

    def test_a_dremio_schema_is_a_path(self):
        """space.folder is two names in Dremio, as its driver reads them."""
        ref = RelationshipRef(
            from_table="orders",
            column="customer_id",
            to_table="customers",
            to_column="id",
            from_schema="lake.sales",
            to_schema="lake.sales",
            property_uri="http://e/p",
        )
        coverage, uniqueness = build_check_queries(ref, "dremio")
        assert '"lake"."sales"."orders"' in coverage
        assert '"lake"."sales"."customers"' in coverage
        assert '"lake"."sales"."customers"' in uniqueness
        # Elsewhere a dot is part of the name.
        postgres, _ = build_check_queries(ref, "postgresql")
        assert '"lake.sales"."orders"' in postgres

    def test_the_match_is_counted_without_a_join(self):
        coverage, uniqueness = build_check_queries(self.REF, "clickhouse")

        assert " IN (SELECT " in coverage and "JOIN" not in coverage
        assert "COUNT(DISTINCT" in uniqueness


def test_joins_show_their_recorded_verdict_in_either_direction():
    verdicts = {
        relationship_key(
            "main", "purchases", "supplier_id", "main", "suppliers", "id"
        ): {
            "status": "confirmed",
            "match_ratio": 1.0,
            "checked_at": "2026-10-03T00:00:00+00:00",
        }
    }
    forward = [
        {
            "from_table": "main.purchases",
            "from_column": "supplier_id",
            "to_table": "main.suppliers",
            "to_column": "id",
        }
    ]
    backward = [
        {
            "from_table": "main.suppliers",
            "from_column": "id",
            "to_table": "main.purchases",
            "to_column": "supplier_id",
        }
    ]

    _attach_validations(forward, verdicts)
    _attach_validations(backward, verdicts)

    assert forward[0]["validation"]["status"] == "confirmed"
    assert backward[0]["validation"]["status"] == "confirmed"

    # The same table names in another schema are other tables.
    elsewhere = [
        {
            "from_table": "archive.purchases",
            "from_column": "supplier_id",
            "to_table": "archive.suppliers",
            "to_column": "id",
        }
    ]
    _attach_validations(elsewhere, verdicts)
    assert "validation" not in elsewhere[0]


def _graph_with_relationship(ref_schema: str | None, ref_column: str = "id") -> Graph:
    """purchases.supplier_id -> suppliers, with a local suppliers class as range."""
    from rdflib import URIRef
    from rdflib.namespace import OWL, RDF, RDFS

    graph = Graph()
    purchases, suppliers, prop = (
        URIRef("http://e/Purchases"),
        URIRef("http://e/Suppliers"),
        URIRef("http://e/purchases_has_suppliers"),
    )
    graph.add((purchases, RDF.type, OWL.Class))
    graph.add((purchases, OBA.tableName, Literal("purchases")))
    graph.add((purchases, OBA.schemaName, Literal("sales")))
    graph.add((suppliers, RDF.type, OWL.Class))
    graph.add((suppliers, OBA.tableName, Literal("suppliers")))
    graph.add((suppliers, OBA.schemaName, Literal("sales")))
    graph.add((prop, RDF.type, OWL.ObjectProperty))
    graph.add((prop, RDFS.domain, purchases))
    graph.add((prop, RDFS.range, suppliers))
    graph.add((prop, OBA.foreignKeyColumn, Literal("supplier_id")))
    graph.add((prop, OBA.referencedTable, Literal("suppliers")))
    graph.add((prop, OBA.referencedColumn, Literal(ref_column)))
    if ref_schema:
        graph.add((prop, OBA.referencedSchema, Literal(ref_schema)))
    return graph


def test_the_relationships_own_target_schema_wins():
    from src.relationship_validation import find_relationships

    (ref,) = find_relationships(
        _graph_with_relationship("crm"), "purchases", "supplier_id"
    )

    assert (ref.from_schema, ref.to_schema) == ("sales", "crm")
    coverage, _ = build_check_queries(ref, "postgresql")
    assert '"crm"."suppliers"' in coverage


def test_a_verdict_is_not_reapplied_once_the_target_column_changed():
    from src.relationship_validation import ValidationRecord, apply_recorded

    record = ValidationRecord(
        from_schema="sales",
        from_table="purchases",
        column="supplier_id",
        to_schema="sales",
        to_table="suppliers",
        to_column="id",
        status=STATUS_CONFIRMED,
        match_ratio=1.0,
        checked_rows=4,
        matched_rows=4,
        target_rows=3,
        target_distinct=3,
        checked_at="2026-10-03T00:00:00+00:00",
    )
    renamed = _graph_with_relationship(None, ref_column="legacy_id")
    unchanged = _graph_with_relationship(None)

    assert apply_recorded(renamed, {record.key(): record.as_dict()}) == 0
    assert apply_recorded(unchanged, {record.key(): record.as_dict()}) == 1


# --- end to end over MCP, against a DuckDB file ---


@pytest.fixture
def shop(monkeypatch, tmp_path):
    """A DuckDB file whose keys are not declared; one holds, one does not."""
    import duckdb

    path = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE suppliers (id INTEGER PRIMARY KEY, name VARCHAR)")
    con.execute("INSERT INTO suppliers VALUES (1,'a'),(2,'b'),(3,'c')")
    con.execute("CREATE TABLE purchases (id INTEGER PRIMARY KEY, supplier_id INTEGER)")
    con.execute("INSERT INTO purchases VALUES (10,1),(11,2),(12,3),(13,1),(14,NULL)")
    con.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR)")
    con.execute("INSERT INTO customers VALUES (1,'x'),(2,'y')")
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER)")
    con.execute("INSERT INTO orders VALUES (20,1),(21,7),(22,8),(23,9)")
    con.close()
    yield from _serve_duckdb(monkeypatch, tmp_path, path)


def _serve_duckdb(monkeypatch, tmp_path, path):
    """Point a fresh server at the DuckDB file *path*, workspace in tmp_path."""
    fresh = ServerState()
    monkeypatch.setattr(state_module, "_server_state", fresh)
    monkeypatch.setattr(main_module, "_server_state", fresh)
    for module in ("src.paths", "src.handlers.ontology_validation"):
        monkeypatch.setattr(f"{module}.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "detect_workspace", lambda _cid: None)
    monkeypatch.setenv("AUTO_GRAPHRAG", "false")
    monkeypatch.setenv("OBA_SHACL_VALIDATE", "false")
    monkeypatch.delenv("OBA_DATABASES", raising=False)
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    yield tmp_path
    fresh.cleanup()


def _text(result: Any) -> str:
    return result.data if isinstance(result.data, str) else json.dumps(result.data)


def _active_ontology(workdir: Path) -> Graph:
    files = sorted(workdir.rglob("ontology_*.ttl"), key=lambda p: p.stat().st_mtime)
    graph = Graph()
    graph.parse(files[-1], format="turtle")
    return graph


def _status_of(graph: Graph, column: str) -> str | None:
    for prop in graph.subjects(OBA.foreignKeyColumn, Literal(column)):
        value = graph.value(prop, OBA.validationStatus)
        if value is not None:
            return str(value)
    return None


async def test_a_verdict_is_measured_recorded_and_kept(shop):
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        held = (
            await client.call_tool(
                "validate_relationship",
                {**on, "from_table": "purchases", "column": "supplier_id"},
            )
        ).data
        broken = (
            await client.call_tool(
                "validate_relationship",
                {**on, "from_table": "orders", "column": "customer_id"},
            )
        ).data

        # Measured: NULL keys are not counted, unmatched ones are.
        assert (held["status"], held["checked_rows"], held["matched_rows"]) == (
            STATUS_CONFIRMED,
            4,
            4,
        )
        assert (broken["status"], broken["match_ratio"]) == (STATUS_REFUTED, 0.25)

        # Recorded in the ontology file itself...
        graph = _active_ontology(shop)
        assert _status_of(graph, "supplier_id") == STATUS_CONFIRMED
        assert _status_of(graph, "customer_id") == STATUS_REFUTED

        # ...and still there after the ontology is generated again.
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        regenerated = _active_ontology(shop)
        assert _status_of(regenerated, "supplier_id") == STATUS_CONFIRMED
        assert _status_of(regenerated, "customer_id") == STATUS_REFUTED


async def test_a_relationship_the_ontology_does_not_state_is_refused(shop):
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        result = await client.call_tool(
            "validate_relationship",
            {**on, "from_table": "purchases", "column": "nope"},
            raise_on_error=False,
        )

    assert "relationship_not_found" in _text(result)


async def test_the_verdict_lands_in_the_active_ontologys_own_graph(shop):
    graph = "urn:review:active-ontology"
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool(
            "generate_ontology", {**on, "schema_name": "main", "graph_uri": graph}
        )

        verdict = (
            await client.call_tool(
                "validate_relationship",
                {**on, "from_table": "purchases", "column": "supplier_id"},
            )
        ).data
        found = (
            await client.call_tool(
                "query_sparql",
                {
                    **on,
                    "sparql_query": (
                        "PREFIX oba: <https://ralforion.com/ns/oba#> "
                        f"SELECT ?s WHERE {{ GRAPH <{graph}> "
                        "{ ?p oba:validationStatus ?s } }"
                    ),
                },
            )
        ).data

    assert verdict["recorded_in"]["rdf_graph"] == graph
    assert {row["s"] for row in found["results"]} == {STATUS_CONFIRMED}


async def test_a_replaced_ontology_takes_its_own_graph(shop):
    first, second = "urn:review:a", "urn:review:b"
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool(
            "generate_ontology", {**on, "schema_name": "main", "graph_uri": first}
        )
        await client.call_tool("reset_cache", {**on, "cache_type": "ontology"})
        await client.call_tool(
            "generate_ontology",
            {**on, "schema_name": "main", "graph_uri": second, "auto_persist": False},
        )

        verdict = (
            await client.call_tool(
                "validate_relationship",
                {**on, "from_table": "purchases", "column": "supplier_id"},
            )
        ).data
        in_first = (
            await client.call_tool(
                "query_sparql",
                {
                    **on,
                    "sparql_query": (
                        "PREFIX oba: <https://ralforion.com/ns/oba#> "
                        f"ASK {{ GRAPH <{first}> {{ ?p oba:validationStatus ?s }} }}"
                    ),
                },
            )
        ).data

    assert verdict["recorded_in"]["rdf_graph"] == second
    assert in_first["result"] is False


class TestPhysicalIdentity:
    def _record(self, **changes: Any) -> Any:
        from src.relationship_validation import ValidationRecord

        values = {
            "from_schema": "main",
            "from_table": "orders",
            "column": "customer_id",
            "to_schema": "main",
            "to_table": "customers",
            "to_column": "id",
            "status": STATUS_REFUTED,
            "match_ratio": 0.25,
            "checked_rows": 4,
            "matched_rows": 1,
            "target_rows": 2,
            "target_distinct": 2,
            "checked_at": "2026-10-03T00:00:00+00:00",
        }
        values.update(changes)
        return ValidationRecord(**values)

    def _ref(self, **changes: Any) -> RelationshipRef:
        values = {
            "from_table": "orders",
            "column": "customer_id",
            "to_table": "customers",
            "to_column": "id",
            "from_schema": None,
            "to_schema": None,
            "property_uri": "http://e/p",
        }
        values.update(changes)
        return RelationshipRef(**values)

    def test_a_schema_less_ontology_resolves_to_the_physical_schema(self):
        from types import SimpleNamespace

        from src.graphrag.retriever import GraphRetriever
        from src.handlers.ontology_validation import _physical_schema

        graph = GraphRetriever()
        graph.build_graph(
            [
                {"name": "orders", "schema": "main", "columns": [], "foreign_keys": []},
                {
                    "name": "customers",
                    "schema": "main",
                    "columns": [],
                    "foreign_keys": [],
                },
            ]
        )
        session = SimpleNamespace(
            graphrag_manager=SimpleNamespace(graph_retriever=graph),
            current_schema="elsewhere",
        )

        assert _physical_schema(session, "orders", None) == "main"
        assert _physical_schema(session, "orders", "stated") == "stated"
        assert _physical_schema(session, "unknown", None) == "elsewhere"

    def test_its_verdict_is_shown_on_the_physical_join(self):
        record = self._record()
        joins = [
            {
                "from_table": "main.orders",
                "from_column": "customer_id",
                "to_table": "main.customers",
                "to_column": "id",
            }
        ]

        _attach_validations(joins, {record.key(): record.as_dict()})

        assert joins[0]["validation"]["status"] == STATUS_REFUTED

    def test_a_schema_less_ontology_still_takes_the_verdict_back(self):
        from src.relationship_validation import states

        assert states(self._ref(), self._record())
        assert not states(self._ref(from_schema="other"), self._record())

    def test_columns_differing_only_in_case_are_different(self):
        from src.relationship_validation import states

        assert self._record().key() != self._record(to_column="ID").key()
        assert not states(self._ref(to_column="ID"), self._record())


async def test_background_generation_leaves_an_active_uploads_graph(shop, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    import src.handlers.graphrag as graphrag_handler

    upload_graph = "urn:review:active-upload"
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool(
            "generate_ontology", {**on, "schema_name": "main", "auto_persist": False}
        )
        # The user's own ontology: here, the generated one uploaded back.
        uploaded = _active_ontology(shop).serialize(format="turtle")
        await client.call_tool(
            "load_my_ontology",
            {
                **on,
                "ontology_content": uploaded,
                "file_name": "mine.ttl",
                "import_folder": str(shop / "import"),
                "graph_uri": upload_graph,
            },
        )

        # The background generation finishes after the upload.
        session = main_module._server_state.session_for_handle(handle)
        monkeypatch.setattr(graphrag_handler, "notify_client", AsyncMock())
        await graphrag_handler._auto_generate_ontology_background(
            "main", session.get_cached_schema("main"), session, Mock()
        )
        assert session.loaded_ontology is not None  # the upload is still active

        verdict = (
            await client.call_tool(
                "validate_relationship",
                {**on, "from_table": "purchases", "column": "supplier_id"},
            )
        ).data

    assert verdict["recorded_in"]["active_ontology"] == "uploaded"
    assert verdict["recorded_in"]["rdf_graph"] == upload_graph


def _composite_relationship(constraints: list[str]) -> Graph:
    """shipments (order_id, line_no) -> order_lines, with given constraints."""
    graph = Graph()
    shipments = URIRef("http://example.com/ontology/shipments")
    prop = URIRef("http://example.com/ontology/shipments_has_order_lines")
    graph.add((shipments, OBA.tableName, Literal("shipments")))
    graph.add((prop, RDF.type, OWL.ObjectProperty))
    graph.add((prop, RDFS.domain, shipments))
    graph.add((prop, OBA.referencedTable, Literal("order_lines")))
    for column in ("order_id", "line_no"):
        graph.add((prop, OBA.foreignKeyColumn, Literal(column)))
        graph.add((prop, OBA.referencedColumn, Literal(column)))
    for name in constraints:
        graph.add((prop, OBA.constraintName, Literal(name)))
    return graph


def test_composite_key_is_recognised_by_its_single_constraint():
    prop = URIRef("http://example.com/ontology/shipments_has_order_lines")
    assert is_composite_key(_composite_relationship(["line_fk"]), prop)
    # Without a constraint, or with several, the columns are separate keys.
    assert not is_composite_key(_composite_relationship([]), prop)
    assert not is_composite_key(_composite_relationship(["a_fk", "b_fk"]), prop)


def test_any_key_column_finds_its_relationship():
    graph = _composite_relationship(["line_fk"])
    for column in ("order_id", "LINE_NO"):
        (ref,) = find_relationships(graph, "shipments", column)
        assert ref.column.lower() == column.lower()


@pytest.fixture
def lines(monkeypatch, tmp_path):
    """A DuckDB file with a declared two-column foreign key."""
    import duckdb

    path = tmp_path / "lines.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE order_lines (order_id INTEGER, line_no INTEGER, "
        "qty INTEGER, PRIMARY KEY (order_id, line_no))"
    )
    con.execute("INSERT INTO order_lines VALUES (1,1,5),(1,2,3),(2,1,4)")
    con.execute(
        "CREATE TABLE shipments (id INTEGER PRIMARY KEY, order_id INTEGER, "
        "line_no INTEGER, FOREIGN KEY (order_id, line_no) "
        "REFERENCES order_lines (order_id, line_no))"
    )
    con.execute("INSERT INTO shipments VALUES (10,1,1),(11,1,2),(12,2,1)")
    con.close()
    yield from _serve_duckdb(monkeypatch, tmp_path, path)


async def test_a_composite_key_is_one_key_end_to_end(lines):
    """Generated, read by OBQC as one key, and not validated by one column."""
    from src.obqc_validator import OBQCValidator

    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        refused = await client.call_tool(
            "validate_relationship",
            {**on, "from_table": "shipments", "column": "line_no"},
            raise_on_error=False,
        )

    # order_id repeats in this unique key: a one-column check would have
    # recorded target_not_unique and condemned every join on the full key.
    assert "composite_key_not_supported" in _text(refused)
    graph = _active_ontology(lines)
    assert _status_of(graph, "order_id") is None

    validator = OBQCValidator()
    validator.load_ontology(graph, "http://example.com/ontology/")
    (rel,) = validator._schema_cache.relationships.values()
    assert rel.pairs == (("line_no", "line_no"), ("order_id", "order_id"))


async def test_a_saved_composite_key_without_its_constraint_is_refused(lines):
    """Older ontologies lack oba:constraintName; one column must not decide."""
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool(
            "generate_ontology", {**on, "schema_name": "main", "auto_persist": False}
        )
        legacy = _active_ontology(lines)
        legacy.remove((None, OBA.constraintName, None))
        await client.call_tool(
            "load_my_ontology",
            {
                **on,
                "ontology_content": legacy.serialize(format="turtle"),
                "file_name": "saved.ttl",
                "import_folder": str(lines / "import"),
            },
        )

        refused = await client.call_tool(
            "validate_relationship",
            {**on, "from_table": "shipments", "column": "order_id"},
            raise_on_error=False,
        )

    assert "ambiguous_key_columns" in _text(refused)
    assert all(
        _status_of(_active_ontology(lines), column) is None
        for column in ("order_id", "line_no")
    )


# --- Opt-in: generate_ontology checks inferred relationships itself ----------


def test_only_unchecked_inferred_relationships_are_picked():
    from src.relationship_validation import inferred_relationships_to_check

    declared = _graph_with_relationship("sales")
    assert inferred_relationships_to_check(declared) == []

    inferred = _graph_with_relationship("sales")
    prop = URIRef("http://e/purchases_has_suppliers")
    inferred.add((prop, OBA.isInferredRelationship, Literal(True)))
    (ref,) = inferred_relationships_to_check(inferred)
    assert (ref.from_table, ref.column, ref.to_table) == (
        "purchases",
        "supplier_id",
        "suppliers",
    )

    inferred.add((prop, OBA.validationStatus, Literal(STATUS_CONFIRMED)))
    assert inferred_relationships_to_check(inferred) == []


async def test_generate_ontology_checks_inferred_relationships_when_asked(
    shop, monkeypatch
):
    monkeypatch.setenv("AUTO_VALIDATE_RELATIONSHIPS", "true")
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        generated = _text(
            await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        )

        # Measured during generation, no validate_relationship call needed.
        assert "INFERRED RELATIONSHIPS CHECKED AGAINST THE DATA: 2" in generated
        assert f"1 {STATUS_CONFIRMED}" in generated
        assert f"1 {STATUS_REFUTED}" in generated
        graph = _active_ontology(shop)
        assert _status_of(graph, "supplier_id") == STATUS_CONFIRMED
        assert _status_of(graph, "customer_id") == STATUS_REFUTED

        # A regeneration keeps the verdicts and does not measure them again.
        again = _text(
            await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        )
        assert "INFERRED RELATIONSHIPS CHECKED" not in again
        regenerated = _active_ontology(shop)
        assert _status_of(regenerated, "supplier_id") == STATUS_CONFIRMED
        assert _status_of(regenerated, "customer_id") == STATUS_REFUTED


async def test_inferred_relationships_stay_unchecked_by_default(shop, monkeypatch):
    monkeypatch.delenv("AUTO_VALIDATE_RELATIONSHIPS", raising=False)
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        generated = _text(
            await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        )

        assert "INFERRED RELATIONSHIPS CHECKED" not in generated
        graph = _active_ontology(shop)
        assert _status_of(graph, "supplier_id") is None
        assert _status_of(graph, "customer_id") is None


async def test_a_cached_ontology_is_checked_once_the_setting_is_on(shop, monkeypatch):
    monkeypatch.delenv("AUTO_VALIDATE_RELATIONSHIPS", raising=False)
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        assert _status_of(_active_ontology(shop), "supplier_id") is None

        # Turned on later: the next call returns the cached ontology, checked.
        monkeypatch.setenv("AUTO_VALIDATE_RELATIONSHIPS", "true")
        cached = _text(
            await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        )
        assert "ALREADY CACHED" in cached
        assert "INFERRED RELATIONSHIPS CHECKED AGAINST THE DATA: 2" in cached
        graph = _active_ontology(shop)
        assert _status_of(graph, "supplier_id") == STATUS_CONFIRMED
        assert _status_of(graph, "customer_id") == STATUS_REFUTED

        # Checked once: a further call finds nothing left to measure.
        again = _text(
            await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        )
        assert "INFERRED RELATIONSHIPS CHECKED" not in again


async def test_background_generation_checks_inferred_relationships(shop, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    import src.handlers.graphrag as graphrag_handler

    monkeypatch.setenv("AUTO_VALIDATE_RELATIONSHIPS", "true")
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        await client.call_tool(
            "discover_schema", {"connection": handle, "schema_name": "main"}
        )
        # AUTO_ONTOLOGY's path: generated after GraphRAG, without a tool call.
        session = main_module._server_state.session_for_handle(handle)
        monkeypatch.setattr(graphrag_handler, "notify_client", AsyncMock())
        await graphrag_handler._auto_generate_ontology_background(
            "main", session.get_cached_schema("main"), session, Mock()
        )

    graph = _active_ontology(shop)
    assert _status_of(graph, "supplier_id") == STATUS_CONFIRMED
    assert _status_of(graph, "customer_id") == STATUS_REFUTED


@pytest.fixture
def credit(monkeypatch, tmp_path):
    """A customer measure that a join to orders would multiply; keys undeclared."""
    import duckdb

    path = tmp_path / "credit.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE customers (id INTEGER, credit_limit DECIMAL(10, 2))")
    con.execute("INSERT INTO customers VALUES (1, 100), (2, 200)")
    con.execute("CREATE TABLE orders (id INTEGER, customer_id INTEGER)")
    con.execute("INSERT INTO orders VALUES (10, 1), (11, 1), (12, 2)")
    con.close()
    yield from _serve_duckdb(monkeypatch, tmp_path, path)


FAN_TRAP = (
    "SELECT SUM(customers.credit_limit) AS total FROM customers "
    "JOIN orders ON orders.customer_id = customers.id"
)


async def test_background_verdicts_reach_a_validator_already_built(credit, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    import src.handlers.graphrag as graphrag_handler

    monkeypatch.delenv("AUTO_VALIDATE_RELATIONSHIPS", raising=False)
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        handle = re.search(r"(ob_[a-z0-9]{6})", _text(connected)).group(1)
        on = {"connection": handle}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        query = {"sql_query": FAN_TRAP, "checklist_completed": True, **on}

        # The relationship is only guessed: the fan-trap warns, and the query
        # builds the session's validator from this ontology.
        first = (await client.call_tool("execute_sql_query", query)).data
        assert first["obqc_fan_trap"]["detected"]
        assert not first["obqc_fan_trap"]["blocking"]

        # Background generation confirms it against the data...
        monkeypatch.setenv("AUTO_VALIDATE_RELATIONSHIPS", "true")
        session = main_module._server_state.session_for_handle(handle)
        monkeypatch.setattr(graphrag_handler, "notify_client", AsyncMock())
        await graphrag_handler._auto_generate_ontology_background(
            "main", session.get_cached_schema("main"), session, Mock()
        )
        assert _status_of(_active_ontology(credit), "customer_id") == STATUS_CONFIRMED

        # ...and the next query is checked against it, not the old validator.
        second = (await client.call_tool("execute_sql_query", query)).data
        assert second["success"] is False
        assert second["obqc_fan_trap"]["blocking"] is True
