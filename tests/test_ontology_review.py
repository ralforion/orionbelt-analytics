# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Review status: what a person checked in the ontology.

A generated ontology is a draft. review_ontology marks tables, columns and
relationships reviewed or rejected; OBQC treats a reviewed relationship as a
firm key and a rejected one as no join, name suggestions leave reviewed
elements alone, and reviews survive regeneration.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from rdflib.namespace import RDFS

import src.main as main_module
import src.server_state as state_module
from src.database_manager import ColumnInfo, TableInfo
from src.handlers import connection as connection_handler
from src.main import mcp
from src.obqc_validator import OBQCIssueType, OBQCSeverity, OBQCValidator
from src.ontology_generator import OntologyGenerator
from src.ontology_review import (
    DRAFT,
    OBA,
    REJECTED,
    REVIEWED,
    Review,
    elements,
    inventory,
    mark,
    reapply,
    record,
    status_of,
)
from src.server_state import ServerState

BASE = "http://example.com/ontology/"


def _table(name: str, columns: dict[str, str], pk: str = "id") -> TableInfo:
    return TableInfo(
        name,
        "main",
        [ColumnInfo(c, t, True, c == pk, False) for c, t in columns.items()],
        [pk],
        [],
    )


# customers.credit summed across orders: a fan-out on a relationship only
# inferred from customer_id's name.
SHOP = [
    _table("customers", {"id": "INTEGER", "nm": "VARCHAR", "credit": "INTEGER"}),
    _table("orders", {"id": "INTEGER", "customer_id": "INTEGER", "total": "INTEGER"}),
]
FAN_TRAP = "SELECT SUM(c.credit) FROM customers c JOIN orders o ON o.customer_id = c.id"


def _generator() -> OntologyGenerator:
    generator = OntologyGenerator(base_uri=BASE)
    generator.generate_from_schema(SHOP)
    return generator


def _review(**kwargs: Any) -> Review:
    defaults: dict[str, Any] = {"column": None, "to_table": None, "status": REVIEWED}
    return Review(**{**defaults, **kwargs})


# --- Marking --------------------------------------------------------------------


def test_a_review_marks_a_table_a_column_or_a_relationship() -> None:
    graph = _generator().graph
    table = _review(table="customers", note="checked", reviewer="analyst")
    column = _review(table="orders", column="total")
    relationship = _review(
        table="orders", column="customer_id", to_table="customers", status=REJECTED
    )
    for review in (table, column, relationship):
        assert record(graph, review) == 1
    assert [table.kind, column.kind, relationship.kind] == [
        "table",
        "column",
        "relationship",
    ]
    (customers,), (total,), (link,) = (
        elements(graph, r) for r in (table, column, relationship)
    )
    assert status_of(graph, customers) == REVIEWED
    assert status_of(graph, total) == REVIEWED
    assert status_of(graph, link) == REJECTED
    assert str(graph.value(customers, OBA.reviewNote)) == "checked"
    assert str(graph.value(customers, OBA.reviewedBy)) == "analyst"
    # Nothing else was marked.
    assert set(graph.subjects(OBA.reviewStatus, None)) == {customers, total, link}


def test_draft_takes_a_review_back_and_unknown_elements_are_left_alone() -> None:
    graph = _generator().graph
    record(graph, _review(table="customers", note="x"))
    assert record(graph, _review(table="customers", status=DRAFT)) == 1
    assert not list(graph.subjects(OBA.reviewStatus, None))
    assert not list(graph.subjects(OBA.reviewNote, None))
    assert record(graph, _review(table="nowhere")) == 0
    assert record(graph, _review(table="orders", column="missing")) == 0


def _stored(reviews: list[Review]) -> dict[str, dict[str, Any]]:
    """Reviews as the workspace keeps them."""
    return {review.key(): review.as_dict() for review in reviews}


def test_reviews_are_reapplied_by_element() -> None:
    result = mark(
        _generator().graph,
        [
            _review(table="customers"),
            _review(
                table="orders",
                column="customer_id",
                to_table="customers",
                status=REJECTED,
            ),
            _review(table="gone"),
        ],
    )
    assert result.missing == ["gone"]
    # The relationship is recorded with the key it references, and schemas.
    assert [
        (r.schema, r.to_schema, r.to_column) for r in result.recorded if r.to_table
    ] == [("main", "main", "id")]
    kept = _stored(result.recorded)
    kept['["gone", "", "", ""]'] = _review(table="gone").as_dict()  # dropped since
    regenerated = _generator().graph
    assert reapply(regenerated, kept) == 2
    (customers,) = elements(regenerated, _review(table="customers"))
    assert status_of(regenerated, customers) == REVIEWED


def test_a_relationship_review_is_for_its_referenced_key() -> None:
    marked = mark(
        _generator().graph,
        [_review(table="orders", column="customer_id", to_table="customers")],
    ).recorded
    # customers keyed by legacy_id: customer_id is now guessed to reference
    # that -- another join, which nobody reviewed.
    rekeyed = OntologyGenerator(base_uri=BASE)
    rekeyed.generate_from_schema(
        [
            _table(
                "customers",
                {"id": "INTEGER", "legacy_id": "INTEGER", "credit": "INTEGER"},
                pk="legacy_id",
            ),
            SHOP[1],
        ]
    )
    graph = rekeyed.graph
    assert reapply(graph, _stored(marked)) == 0
    assert not list(graph.subjects(OBA.reviewStatus, None))
    # Named with a key the column does not reference, nothing is marked.
    wrong_key = mark(
        _generator().graph,
        [
            _review(
                table="orders",
                column="customer_id",
                to_table="customers",
                to_column="legacy_id",
            )
        ],
    )
    assert wrong_key.recorded == []
    assert wrong_key.missing == ["orders.customer_id -> customers.legacy_id"]
    # A record without its key cannot say which join it is for.
    unkeyed = _review(table="orders", column="customer_id", to_table="customers")
    assert reapply(_generator().graph, _stored([unkeyed])) == 0


def test_a_reviewed_element_keeps_the_name_it_was_reviewed_with() -> None:
    generator = _generator()
    generator.apply_semantic_names(
        {
            "properties": [
                {
                    "original_name": "nm",
                    "table_name": "customers",
                    "suggested_name": "Customer Name",
                    "description": "Full name",
                }
            ]
        }
    )
    marked = mark(generator.graph, [_review(table="customers", column="nm")]).recorded
    ((nm, kept),) = [
        (r.column, (r.name, r.semantic_name, r.description)) for r in marked
    ]
    assert (nm, kept) == ("nm", ("Customer Name", "Customer Name", "Full name"))
    regenerated = _generator().graph  # starts from the database's names
    reapply(regenerated, _stored(marked))
    (node,) = elements(regenerated, _review(table="customers", column="nm"))
    assert str(regenerated.value(node, RDFS.label)) == "Customer Name"
    assert str(regenerated.value(node, OBA.semanticName)) == "Customer Name"
    assert str(regenerated.value(node, RDFS.comment)) == "Full name"
    # A rejected element keeps no name: rejecting approves nothing.
    rejected = mark(
        _generator().graph,
        [_review(table="customers", column="nm", status=REJECTED)],
    ).recorded
    assert [r.name for r in rejected] == [None]


def _shop(referenced_schema: str) -> OntologyGenerator:
    """SHOP, with orders.customer_id declared onto customers in a schema."""
    orders = TableInfo(
        "orders",
        "main",
        SHOP[1].columns,
        ["id"],
        [
            {
                "column": "customer_id",
                "referenced_table": "customers",
                "referenced_column": "id",
                "referenced_schema": referenced_schema,
            }
        ],
    )
    generator = OntologyGenerator(base_uri=BASE)
    generator.generate_from_schema([SHOP[0], orders])
    return generator


def test_a_relationship_review_is_for_its_referenced_schema() -> None:
    rejected = mark(
        _shop("main").graph,
        [
            _review(
                table="orders",
                column="customer_id",
                to_table="customers",
                status=REJECTED,
            )
        ],
    ).recorded
    assert [r.label() for r in rejected] == [
        "main.orders.customer_id -> main.customers.id"
    ]
    # The key now references archive.customers: another join, unreviewed.
    moved = _shop("archive")
    assert reapply(moved.graph, _stored(rejected)) == 0
    validator = OBQCValidator()
    validator.load_ontology(moved.graph, BASE)
    assert validator._schema_cache is not None
    assert validator._schema_cache.relationships
    assert not validator._schema_cache.refuted_links
    # The schema chooses, when given.
    assert (
        mark(
            _shop("main").graph,
            [
                _review(
                    table="orders",
                    column="customer_id",
                    to_table="customers",
                    to_schema="archive",
                )
            ],
        ).recorded
        == []
    )


def _shipments(order_id_onto: str, line_no_onto: str) -> OntologyGenerator:
    """shipments' composite key onto order_lines, its columns paired as given."""
    columns = ("order_id", "line_no")
    generator = OntologyGenerator(base_uri=BASE)
    generator.generate_from_schema(
        [
            TableInfo(
                "order_lines",
                "main",
                [ColumnInfo(c, "INTEGER", False, True, False) for c in columns],
                list(columns),
                [],
            ),
            TableInfo(
                "shipments",
                "main",
                [
                    ColumnInfo(c, "INTEGER", False, c == "id", False)
                    for c in ("id", *columns)
                ],
                ["id"],
                [
                    {
                        "column": column,
                        "referenced_table": "order_lines",
                        "referenced_column": onto,
                        "constraint_name": "fk_shipment_line",
                    }
                    for column, onto in zip(columns, (order_id_onto, line_no_onto))
                ],
            ),
        ]
    )
    return generator


def test_a_composite_key_is_reviewed_as_listed_and_by_its_pairs() -> None:
    graph = _shipments("order_id", "line_no").graph
    (listed,) = inventory(graph)["relationships"]
    assert (listed["column"], listed["to_column"]) == (
        "line_no,order_id",
        "line_no,order_id",
    )
    # What the listing gives can be passed back.
    identity = {
        k: listed[k] for k in ("table", "column", "to_table", "to_column", "to_schema")
    }
    result = mark(graph, [_review(**identity, schema=listed["schema_name"])])
    assert result.missing == []
    assert inventory(graph)["counts"]["relationships"][REVIEWED] == 1
    # Named by its columns alone, too -- in any order.
    assert mark(
        _shipments("order_id", "line_no").graph,
        [_review(table="shipments", column="order_id,line_no", to_table="order_lines")],
    ).recorded
    # One of its columns names no relationship: the key is named whole.
    assert not mark(
        _shipments("order_id", "line_no").graph,
        [_review(table="shipments", column="order_id", to_table="order_lines")],
    ).recorded
    # Its columns paired the other way round: another join, unreviewed.
    swapped = _shipments("line_no", "order_id").graph
    assert reapply(swapped, _stored(result.recorded)) == 0
    assert not list(swapped.subjects(OBA.reviewStatus, None))
    # Listed paired as the ontology pairs them.
    (listed,) = inventory(swapped)["relationships"]
    assert (listed["column"], listed["to_column"]) == (
        "line_no,order_id",
        "order_id,line_no",
    )


def test_a_request_naming_several_elements_marks_none() -> None:
    graph = _generator().graph
    duplicate = OntologyGenerator(base_uri="http://example.com/archive/")
    duplicate.generate_from_schema(
        [
            TableInfo(
                "customers",
                "archive",
                SHOP[0].columns,
                ["id"],
                [],
            )
        ]
    )
    graph += duplicate.graph  # main.customers and archive.customers
    result = mark(graph, [_review(table="customers")])
    assert result.recorded == []
    assert result.ambiguous == [
        {"item": "customers", "matches": ["archive.customers", "main.customers"]}
    ]
    chosen = mark(graph, [_review(table="customers", schema="archive")])
    assert [r.label() for r in chosen.recorded] == ["archive.customers"]


def test_the_inventory_lists_relationships_with_their_evidence() -> None:
    graph = _generator().graph
    listing = inventory(graph)
    (rel,) = listing["relationships"]
    assert rel == {
        "relationship": "main.orders.customer_id -> main.customers.id",
        "schema_name": "main",
        "table": "orders",
        "column": "customer_id",
        "to_schema": "main",
        "to_table": "customers",
        "to_column": "id",
        "source": "inferred (embedded_table_name)",
        "checked": None,
        "review": DRAFT,
    }
    assert listing["counts"]["tables"] == {REVIEWED: 0, REJECTED: 0, DRAFT: 2}
    record(graph, _review(table="orders", column="customer_id", to_table="customers"))
    assert inventory(graph)["counts"]["relationships"][REVIEWED] == 1


# --- What it changes ------------------------------------------------------------


def _fan_trap(generator: OntologyGenerator) -> Any:
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, BASE)
    return validator.validate(FAN_TRAP, dialect="duckdb")


def test_a_reviewed_relationship_is_a_firm_key_to_obqc() -> None:
    generator = _generator()
    guessed = _fan_trap(generator)
    # Only names back it: warned, not blocked.
    assert guessed.is_valid
    assert any(i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED for i in guessed.issues)
    record(
        generator.graph,
        _review(table="orders", column="customer_id", to_table="customers"),
    )
    reviewed = _fan_trap(generator)
    assert not reviewed.is_valid
    assert any(
        i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
        and i.severity == OBQCSeverity.ERROR
        for i in reviewed.issues
    )


def test_a_rejected_relationship_is_no_join_to_obqc() -> None:
    generator = _generator()
    record(
        generator.graph,
        _review(
            table="orders", column="customer_id", to_table="customers", status=REJECTED
        ),
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, BASE)
    assert validator._schema_cache is not None
    assert not validator._schema_cache.relationships
    assert ("orders", "customers") in validator._schema_cache.refuted_links
    result = validator.validate(FAN_TRAP, dialect="duckdb")
    assert not any(
        i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED for i in result.issues
    )


def test_reviewed_names_are_neither_suggested_nor_renamed() -> None:
    generator = _generator()
    record(generator.graph, _review(table="customers", column="nm"))
    names = generator.extract_names_for_review()
    (nm,) = [
        p
        for p in names["properties"]
        if p.get("column_name") == "nm" and p.get("table_name") == "customers"
    ]
    assert nm["needs_review"]["is_cryptic"] is False
    assert nm["needs_review"]["reviewed"] is True
    generator.apply_semantic_names(
        {
            "properties": [
                {
                    "original_name": "nm",
                    "table_name": "customers",
                    "suggested_name": "Customer Name",
                },
                {
                    "original_name": "credit",
                    "table_name": "customers",
                    "suggested_name": "Credit Limit",
                },
            ]
        }
    )
    assert generator.skipped_reviewed_names() == ["nm"]
    assert [a["original_name"] for a in generator.applied_semantic_names()] == [
        "credit"
    ]


def test_an_ontology_with_reviews_conforms_to_the_shapes() -> None:
    from src.shacl_validator import shacl_available, validate_ontology

    if not shacl_available():
        pytest.skip("pyshacl not installed")
    generator = _generator()
    record(
        generator.graph,
        _review(
            table="customers",
            note="ok",
            reviewer="analyst",
            at="2026-11-24T10:00:00+00:00",
        ),
    )
    record(
        generator.graph,
        _review(
            table="orders", column="customer_id", to_table="customers", status=REJECTED
        ),
    )
    report = validate_ontology(generator.serialize_ontology())
    assert report["conforms"], report.get("report")


# --- Through the tools ----------------------------------------------------------


@pytest.fixture
def shop_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    import duckdb

    path = tmp_path / "shop.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""
        CREATE TABLE customers (id INTEGER PRIMARY KEY, nm VARCHAR, credit INTEGER);
        INSERT INTO customers VALUES (1, 'Ada', 100), (2, 'Bo', 200);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, total INTEGER);
        INSERT INTO orders VALUES (10, 1, 5), (11, 1, 7), (12, 2, 9);
        """)
    con.close()
    fresh = ServerState()
    monkeypatch.setattr(state_module, "_server_state", fresh)
    monkeypatch.setattr(main_module, "_server_state", fresh)
    for module in ("src.paths", "src.handlers.ontology_validation"):
        monkeypatch.setattr(f"{module}.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "detect_workspace", lambda _cid: None)
    monkeypatch.setenv("AUTO_GRAPHRAG", "false")
    monkeypatch.delenv("OBA_DATABASES", raising=False)
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    yield tmp_path
    fresh.cleanup()


def _data(result: Any) -> Any:
    return result.data if not isinstance(result.data, str) else json.loads(result.data)


def _latest_ontology(folder: Path) -> str:
    files = sorted(folder.rglob("ontology_*.ttl"), key=lambda p: p.stat().st_mtime)
    return files[-1].read_text()


async def test_through_the_tools(shop_db: Path) -> None:
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        text = (
            connected.data
            if isinstance(connected.data, str)
            else json.dumps(connected.data)
        )
        match = re.search(r"(ob_[a-z0-9]{6})", text)
        assert match
        on = {"connection": match.group(1)}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        async def run(sql: str) -> Any:
            return _data(
                await client.call_tool(
                    "execute_sql_query",
                    {**on, "checklist_completed": True, "sql_query": sql},
                )
            )

        fan_trap = FAN_TRAP.replace("customers", "main.customers").replace(
            "orders", "main.orders"
        )
        assert (await run(fan_trap))["success"] is True  # a guess: warned only

        listing = _data(await client.call_tool("review_ontology", on))
        assert listing["relationships"][0]["relationship"] == (
            "main.orders.customer_id -> main.customers.id"
        )
        marked = _data(
            await client.call_tool(
                "review_ontology",
                {
                    **on,
                    "items": [
                        {
                            "table": "orders",
                            "column": "customer_id",
                            "to_table": "customers",
                            "note": "checked with finance",
                        },
                        {"table": "customers"},
                        {"table": "nowhere"},
                    ],
                    "reviewer": "analyst",
                },
            )
        )
        assert [m["kind"] for m in marked["marked"]] == ["relationship", "table"]
        assert marked["not_found"] == ["nowhere"]
        assert marked["ambiguous"] == []
        assert marked["counts"]["relationships"]["reviewed"] == 1

        blocked = await run(fan_trap)
        assert blocked["success"] is False  # reviewed: a firm key, so it blocks

        # Regenerated, the reviews are still there.
        await client.call_tool("reset_cache", {**on, "cache_type": "ontology"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        regenerated = _latest_ontology(shop_db)
        assert '"reviewed"' in regenerated
        assert "checked with finance" in regenerated
        assert (await run(fan_trap))["success"] is False

        # Taken back, it is a guess again.
        await client.call_tool(
            "review_ontology",
            {
                **on,
                "items": [
                    {
                        "table": "orders",
                        "column": "customer_id",
                        "to_table": "customers",
                        "status": "draft",
                    }
                ],
            },
        )
        assert (await run(fan_trap))["success"] is True


# --- Review findings ------------------------------------------------------------


async def _connect(client: Client) -> dict[str, str]:
    connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
    text = (
        connected.data
        if isinstance(connected.data, str)
        else json.dumps(connected.data)
    )
    match = re.search(r"(ob_[a-z0-9]{6})", text)
    assert match
    on = {"connection": match.group(1)}
    await client.call_tool("discover_schema", {**on, "schema_name": "main"})
    await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
    return on


def _reviews_in(ttl: str) -> dict[str, str]:
    """Each reviewed node's local name, with its status."""
    from rdflib import Graph

    graph = Graph().parse(data=ttl, format="turtle")
    return {
        str(node).rsplit("/", 1)[-1]: str(status)
        for node, status in graph.subject_objects(OBA.reviewStatus)
    }


async def test_a_relationship_review_stays_with_its_referenced_key(
    shop_db: Path,
) -> None:
    import duckdb

    async with Client(mcp) as client:
        on = await _connect(client)
        await client.call_tool(
            "review_ontology",
            {
                **on,
                "items": [
                    {
                        "table": "orders",
                        "column": "customer_id",
                        "to_table": "customers",
                    }
                ],
            },
        )
        assert "orders_has_customers" in _reviews_in(_latest_ontology(shop_db))
        # customers is now keyed by legacy_id: customer_id is guessed to
        # reference that -- a join nobody reviewed.
        con = duckdb.connect(str(shop_db / "shop.duckdb"))
        con.execute("""
            DROP TABLE customers;
            CREATE TABLE customers (
                id INTEGER, legacy_id INTEGER PRIMARY KEY, nm VARCHAR, credit INTEGER
            );
            INSERT INTO customers VALUES (1, 1, 'Ada', 100), (2, 2, 'Bo', 200);
            """)
        con.close()
        await client.call_tool("reset_cache", {**on, "cache_type": "all"})
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        regenerated = _latest_ontology(shop_db)
        assert "legacy_id" in regenerated
        assert "orders_has_customers" not in _reviews_in(regenerated)


async def test_a_reviewed_name_survives_regeneration(shop_db: Path) -> None:
    async with Client(mcp) as client:
        on = await _connect(client)
        rename = {
            "properties": [
                {
                    "original_name": "nm",
                    "table_name": "customers",
                    "suggested_name": "Customer Name",
                    "description": "The customer's full name",
                }
            ]
        }
        await client.call_tool(
            "apply_semantic_names", {**on, "suggestions": json.dumps(rename)}
        )
        await client.call_tool(
            "review_ontology",
            {**on, "items": [{"table": "customers", "column": "nm"}]},
        )
        await client.call_tool("reset_cache", {**on, "cache_type": "ontology"})
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})
        from rdflib import Graph
        from rdflib.namespace import RDFS

        graph = Graph().parse(data=_latest_ontology(shop_db), format="turtle")
        (nm,) = [
            node
            for node in graph.subjects(OBA.columnName, None)
            if str(graph.value(node, OBA.columnName)) == "nm"
        ]
        # Reviewed under the name a person approved, it keeps that name.
        assert str(graph.value(nm, RDFS.label)) == "Customer Name"
        assert str(graph.value(nm, RDFS.comment)) == "The customer's full name"
        assert str(graph.value(nm, OBA.reviewStatus)) == REVIEWED


async def test_semantic_names_never_go_into_another_databases_index(
    shop_db: Path,
) -> None:
    """Mirroring applied names into GraphRAG waits for any indexing first.

    A connect_database during that wait binds the session to another
    database, whose index every session on it shares: the names must not
    land there, nor in the index left behind.
    """
    from src.session import ConnectionRuntime

    written: dict[str, list[str]] = {"old": [], "new": []}

    class Index:
        def __init__(self, name: str, during_wait: Any = None) -> None:
            self.name, self.during_wait = name, during_wait

        async def settled(self) -> None:
            if self.during_wait is not None:
                self.during_wait()

        def add_semantic_context(self, target, context, source="client"):
            written[self.name].append(target)
            return {"element_id": target, "searchable": True}

    async with Client(mcp) as client:
        on = await _connect(client)
        session = state_module._server_state.peek_handle(on["connection"])

        def reconnect() -> None:
            session.unbind_runtime()
            other = ConnectionRuntime("another-database")
            other.graphrag.graphrag_manager = Index("new")
            other.graphrag.graphrag_initialized = True
            session.bind_runtime(other)
            session.connection_id = "another-database"

        session.graphrag.graphrag_manager = Index("old", during_wait=reconnect)
        session.graphrag_initialized = True
        rename = {
            "properties": [
                {
                    "original_name": "nm",
                    "table_name": "customers",
                    "suggested_name": "Customer Name",
                }
            ]
        }
        applied = await client.call_tool(
            "apply_semantic_names", {**on, "suggestions": json.dumps(rename)}
        )

    assert written == {"old": [], "new": []}
    assert "the connection changed before the names were indexed" in str(applied.data)


async def test_marking_reviews_runs_off_the_event_loop(
    shop_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from rdflib import Graph

    on_loop: list[bool] = []
    add = Graph.add

    def watched(self: Graph, triple: Any) -> Any:
        if triple[1] == OBA.reviewStatus:
            on_loop.append(threading.current_thread() is threading.main_thread())
        return add(self, triple)

    async with Client(mcp) as client:
        on = await _connect(client)
        monkeypatch.setattr(Graph, "add", watched)
        await client.call_tool(
            "review_ontology",
            {
                **on,
                "items": [
                    {"table": "customers", "column": c} for c in ("id", "nm", "credit")
                ],
            },
        )
    assert on_loop and not any(on_loop)
