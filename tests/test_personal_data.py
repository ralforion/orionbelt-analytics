# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Personal data: columns whose names say they hold it, and results that return it.

Tagged from names only, recorded in the ontology as oba:personalData, shown by
discover_schema and get_table_details, and warned of by OBQC when a query's
result includes one, followed back through derived tables, CTEs, set
operations and stars.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from rdflib import Graph, Literal
from rdflib.namespace import OWL, RDF

import src.main as main_module
import src.server_state as state_module
from src.database_manager import ColumnInfo, TableInfo
from src.group_grain import as_re2
from src.handlers import connection as connection_handler
from src.handlers.schema import (
    MAX_LISTED_PERSONAL_TABLES,
    _columns,
    _personal_data_section,
)
from src.main import mcp
from src.obqc_validator import OBQCIssueType, OBQCValidator
from src.ontology_generator import OntologyGenerator
from src.personal_data import DETECT_VARIABLE, category, tagged
from src.server_state import ServerState

# --- Names --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "column", "expected"),
    [
        # Personal anywhere, under any spelling.
        ("customers", "email", "email"),
        ("customers", "EmailAddress", "email"),
        ("customers", "e_mail", "email"),
        ("CUSTOMER", "FIRST_NAME", "name"),
        ("people", "dob", "birth_date"),
        ("users", "IPAddress", "network_id"),
        ("users", "password_hash", "credential"),
        ("payments", "card_number", "payment_card"),
        ("guests", "phone_number_2", "phone"),
        # After words saying whose or which it is.
        ("orders", "customer_email", "email"),
        ("orders", "billing_address", "address"),
        ("orders", "shipping_address_line_2", "address"),
        ("orders", "customer_name", "name"),
        ("contacts", "primary_email", "email"),
        # Personal only of a person: in a table of people, or naming one.
        ("customers", "name", "name"),
        ("DIM_CUSTOMER", "NAME", "name"),
        ("hotel_guests", "name", "name"),
        ("customers", "address", "address"),
        ("customer_addresses", "street", "address"),
        ("employees", "salary", "financial"),
        ("patients", "age", "personal_attribute"),
        ("users", "gender", "personal_attribute"),
        ("users", "lat", "location"),
        ("users", "mobile", "phone"),
        ("customers", "tax_id", "government_id"),
        ("customers", "account_number", "bank_account"),
    ],
)
def test_a_name_says_what_personal_data_it_holds(
    table: str, column: str, expected: str
) -> None:
    assert category(table, column) == expected


@pytest.mark.parametrize(
    ("table", "column"),
    [
        # About a field, not the field.
        ("users", "email_verified"),
        ("users", "has_email"),
        ("users", "email_count"),
        ("users", "password_changed_at"),
        ("users", "last_password_change"),
        ("patients", "age_group"),
        # Something else's.
        ("customer_segments", "name"),
        ("user_roles", "name"),
        ("products", "product_name"),
        ("companies", "legal_name"),
        ("stores", "address"),
        ("stores", "business_address"),
        ("job_postings", "salary"),
        ("inventory", "age"),
        ("products", "gender"),
        ("stores", "lat"),
        ("devices", "mobile"),
        ("suppliers", "tax_id"),
        ("accounts", "account_number"),
        ("map_markers", "pin"),
        # Keys and plain business columns.
        ("customers", "customer_id"),
        ("orders", "order_date"),
        ("users", "username"),
    ],
)
def test_a_name_that_says_nothing_personal_is_not_tagged(
    table: str, column: str
) -> None:
    assert category(table, column) is None


def test_a_boolean_is_a_flag_not_the_data() -> None:
    assert category("users", "email", "BOOLEAN") is None
    assert category("users", "email", "bit") is None
    assert category("users", "email", "VARCHAR(255)") == "email"


def test_tagging_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    columns = [("email", "VARCHAR"), ("id", "INTEGER")]
    assert tagged("customers", columns) == {"email": "email"}
    monkeypatch.setenv(DETECT_VARIABLE, "false")
    assert tagged("customers", columns) == {}


# --- The ontology -------------------------------------------------------------------


def _table(name: str, columns: list[str], pk: str = "id") -> TableInfo:
    return TableInfo(
        name,
        "main",
        [
            ColumnInfo(
                c, "INTEGER" if c.endswith("id") else "VARCHAR", True, c == pk, False
            )
            for c in columns
        ],
        [pk],
        [],
    )


SHOP = [
    _table("customers", ["id", "name", "email", "segment", "created_at"]),
    _table("orders", ["id", "customer_id", "total", "billing_address"]),
]


def _ontology(tables: list[TableInfo]) -> OntologyGenerator:
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(tables)
    return generator


def _recorded(generator: OntologyGenerator) -> dict[str, str]:
    graph = generator.graph
    return {
        f"{graph.value(s, generator.oba_ns.tableName)}."
        f"{graph.value(s, generator.oba_ns.columnName)}": str(o)
        for s, o in graph.subject_objects(generator.oba_ns.personalData)
    }


def test_the_ontology_records_each_columns_personal_data() -> None:
    assert _recorded(_ontology(SHOP)) == {
        "customers.name": "name",
        "customers.email": "email",
        "orders.billing_address": "address",
    }


def test_an_ontology_with_personal_data_conforms_to_the_shapes() -> None:
    from src.shacl_validator import shacl_available, validate_ontology

    if not shacl_available():
        pytest.skip("pyshacl not installed")
    ttl = OntologyGenerator(
        base_uri="http://example.com/ontology/"
    ).generate_from_schema(SHOP)
    report = validate_ontology(ttl)
    assert report["conforms"], report.get("report")


# --- OBQC ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def shop() -> OBQCValidator:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(SHOP).graph, "http://example.com/ontology/")
    return validator


def _returned(validator: OBQCValidator, sql: str, dialect: str = "duckdb") -> list[str]:
    issues = [
        i
        for i in validator.validate(sql, dialect=dialect).issues
        if i.issue_type == OBQCIssueType.PERSONAL_DATA
    ]
    assert len(issues) <= 1
    return issues[0].related_entities if issues else []


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT name, email FROM customers", ["customers.email", "customers.name"]),
        ("SELECT * FROM customers", ["customers.email", "customers.name"]),
        ("SELECT c.* FROM customers c", ["customers.email", "customers.name"]),
        ("SELECT * EXCLUDE (email) FROM customers", ["customers.name"]),
        # Through a derived table, a CTE, a set operation, a scalar subquery.
        (
            "SELECT x.e FROM (SELECT lower(email) AS e FROM customers) x",
            ["customers.email"],
        ),
        (
            "WITH c AS (SELECT * FROM customers) SELECT c.name FROM c",
            ["customers.name"],
        ),
        (
            "SELECT id FROM customers UNION ALL SELECT email FROM customers",
            ["customers.email"],
        ),
        (
            "SELECT o.total, (SELECT c.email FROM customers c "
            "WHERE c.id = o.customer_id) AS e FROM orders o",
            ["customers.email"],
        ),
        # A whole row, and an earlier output used again.
        ("SELECT to_json(c) FROM customers c", ["customers.email", "customers.name"]),
        ("SELECT lower(email) AS e, upper(e) AS f FROM customers", ["customers.email"]),
        (
            "SELECT o.billing_address, c.segment FROM orders o "
            "JOIN customers c ON c.id = o.customer_id",
            ["orders.billing_address"],
        ),
        # The branch an IF returns, not the one it tests.
        ("SELECT IF(email IS NULL, 'x', name) AS v FROM customers", ["customers.name"]),
        (
            "SELECT to_json(c.*) AS j FROM customers c",
            ["customers.email", "customers.name"],
        ),
        # Correlated: the subquery returns the outer table's column.
        (
            "SELECT (SELECT c.email FROM orders o WHERE o.customer_id = c.id "
            "LIMIT 1) AS e FROM customers c",
            ["customers.email"],
        ),
        # A CTE read twice, and one that reads itself.
        (
            "WITH c AS (SELECT id, email FROM customers) "
            "SELECT a.email, b.id FROM c a JOIN c b ON a.id = b.id",
            ["customers.email"],
        ),
        (
            "WITH RECURSIVE r AS (SELECT email, 1 AS n FROM customers UNION ALL "
            "SELECT email, n + 1 FROM r WHERE n < 3) SELECT r.email FROM r",
            ["customers.email"],
        ),
        (
            "SELECT id FROM customers INTERSECT SELECT email FROM customers",
            ["customers.email"],
        ),
        # A star over a table the ontology lacks hides the positions: every
        # branch's columns, under the first branch's names or another's.
        (
            "SELECT * FROM unknown_t UNION ALL SELECT id, email FROM customers",
            ["customers.email"],
        ),
        (
            "WITH u AS (SELECT * FROM unknown_t UNION ALL "
            "SELECT id, email FROM customers) SELECT u.email FROM u",
            ["customers.email"],
        ),
    ],
)
def test_a_result_with_personal_data_is_warned(
    shop: OBQCValidator, sql: str, expected: list[str]
) -> None:
    assert _returned(shop, sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        # Counted, compared, tested or filtered on: no value is returned.
        "SELECT COUNT(DISTINCT email) FROM customers",
        "SELECT approx_count_distinct(email) AS n FROM customers",
        "SELECT segment, COUNT(*) FROM customers "
        "WHERE email LIKE '%@x.com' GROUP BY segment",
        "SELECT CASE WHEN email IS NULL THEN 'none' ELSE 'some' END AS has FROM customers",
        "SELECT row_number() OVER (PARTITION BY email) AS n FROM customers",
        "SELECT o.id FROM orders o WHERE o.customer_id IN "
        "(SELECT id FROM customers WHERE email = 'a')",
        "SELECT COUNT(*) FROM (SELECT email FROM customers) t",
        "SELECT * EXCLUDE (name, email) FROM customers",
        "SELECT segment FROM customers",
        "SELECT r.range FROM range(3) r",
    ],
)
def test_a_result_without_personal_data_is_not_warned(
    shop: OBQCValidator, sql: str
) -> None:
    assert _returned(shop, sql) == []


# --- Places and names -----------------------------------------------------------------


def _loaded(strip_ordinals: bool = False) -> OBQCValidator:
    """A validator on the ontology as saved and read back: RDF keeps no order."""
    ttl = OntologyGenerator(
        base_uri="http://example.com/ontology/"
    ).generate_from_schema(SHOP)
    graph = Graph().parse(data=ttl, format="turtle")
    if strip_ordinals:
        for triple in list(graph):
            if str(triple[1]).endswith("columnOrdinal"):
                graph.remove(triple)
    validator = OBQCValidator()
    validator.load_ontology(graph, "http://example.com/ontology/")
    return validator


@pytest.fixture(scope="module")
def loaded() -> OBQCValidator:
    return _loaded()


def test_the_ontology_records_each_columns_place() -> None:
    generator = _ontology(SHOP)
    graph = generator.graph
    places = {
        str(graph.value(s, generator.oba_ns.columnName)): int(o)
        for s, o in graph.subject_objects(generator.oba_ns.columnOrdinal)
        if str(graph.value(s, generator.oba_ns.tableName)) == "customers"
    }
    assert places == {"id": 1, "name": 2, "email": 3, "segment": 4, "created_at": 5}


def _star(in_star: list[bool | None]) -> tuple[dict[str, int], list[int]]:
    """The places an ontology gives *in_star*'s columns, and its count of *."""
    table = _table("events", ["id", "v", "m", "al"][: len(in_star)])
    for column, shown in zip(table.columns, in_star, strict=True):
        column.in_star = shown
    generator = _ontology([table])
    graph = generator.graph
    places = {
        str(graph.value(s, generator.oba_ns.columnName)): int(o)
        for s, o in graph.subject_objects(generator.oba_ns.columnOrdinal)
    }
    counts = [int(o) for o in graph.objects(None, generator.oba_ns.starColumnCount)]
    return places, counts


def test_a_column_select_star_leaves_out_has_no_place() -> None:
    """ClickHouse's MATERIALIZED and ALIAS columns: * returns id and v only."""
    assert _star([True, True, False, False]) == ({"id": 1, "v": 2}, [2])
    assert _star([True, False, True]) == ({"id": 1, "m": 2}, [2])
    assert _star([True, True]) == ({"id": 1, "v": 2}, [2])


def test_no_column_has_a_place_where_one_is_not_known() -> None:
    assert _star([True, None, True]) == ({}, [])


@pytest.mark.parametrize(
    ("in_star", "expected"),
    # As discover_schema saved it; one saying nothing is from before it did.
    [([True, False], ({"id": 1}, [1])), ([None, None], ({}, []))],
)
def test_a_schema_given_to_generate_ontology_keeps_what_star_returns(
    in_star: list[bool | None], expected: tuple[dict[str, int], list[int]]
) -> None:
    from src.handlers.ontology_generation import tables_from_schema_info

    columns: list[dict[str, Any]] = [
        {"name": "id", "data_type": "UInt32"},
        {"name": "m", "data_type": "UInt32"},
    ]
    for column, shown in zip(columns, in_star, strict=True):
        if shown is not None:
            column["in_star"] = shown
    tables = tables_from_schema_info(
        {"tables": [{"name": "t", "columns": columns}]}, None
    )
    generator = _ontology(tables)
    graph, oba = generator.graph, generator.oba_ns
    places = {
        str(graph.value(s, oba.columnName)): int(o)
        for s, o in graph.subject_objects(oba.columnOrdinal)
    }
    assert (places, [int(o) for o in graph.objects(None, oba.starColumnCount)]) == (
        expected
    )


@pytest.mark.parametrize(
    ("count", "ordered"),
    # An ontology from before the count numbered the columns * leaves out as
    # well; one without it is not read by its ordinals.
    [(5, True), (None, False), (4, False)],
)
def test_a_star_is_read_by_its_places_only_where_the_ontology_counts_it(
    count: int | None, ordered: bool
) -> None:
    generator = _ontology(SHOP)
    graph, oba = generator.graph, generator.oba_ns
    graph.remove((None, oba.starColumnCount, None))
    if count is not None:
        (table,) = (
            t
            for t in graph.subjects(oba.tableName, Literal("customers"))
            if (t, RDF.type, OWL.Class) in graph
        )
        graph.add((table, oba.starColumnCount, Literal(count)))
    validator = OBQCValidator()
    validator.load_ontology(graph, "http://example.com/ontology/")
    schema = validator._schema_cache
    assert schema is not None
    assert (schema.tables["customers"].star_width() == 5) is ordered


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # Column alias lists: of a CTE, a derived table, a table.
        ("WITH c(e) AS (SELECT email FROM customers) SELECT e FROM c", ["email"]),
        ("SELECT e FROM (SELECT email FROM customers) AS d(e)", ["email"]),
        ("SELECT e FROM customers AS c(i, n, e)", ["email"]),
        ("SELECT n FROM customers AS c(i, n)", ["name"]),
        (
            "WITH c(x) AS (SELECT segment, email FROM customers) SELECT email FROM c",
            ["email"],
        ),
        ("WITH c(x) AS (SELECT segment, email FROM customers) SELECT x FROM c", []),
        ("WITH c(a, b, x) AS (SELECT * FROM customers) SELECT x FROM c", ["email"]),
        ("WITH c(a, b, x) AS (SELECT * FROM customers) SELECT a FROM c", []),
        # A star's place, by the recorded order, read back from a saved ontology.
        (
            "SELECT segment FROM (SELECT * FROM customers UNION ALL "
            "SELECT id, segment, segment, email, created_at FROM customers) u",
            ["email"],
        ),
        (
            "SELECT segment FROM (SELECT * FROM customers UNION ALL "
            "SELECT * FROM customers) u",
            [],
        ),
        # REPLACE gives an output the replacement's value; RENAME a new name.
        (
            "SELECT * EXCLUDE (name, email) REPLACE (email AS segment) FROM customers",
            ["email"],
        ),
        ("SELECT * REPLACE ('x' AS email, 'y' AS name) FROM customers", []),
        ("SELECT x FROM (SELECT * RENAME (email AS x) FROM customers) t", ["email"]),
        # BY NAME lines branches up by name, not place.
        (
            "SELECT addr FROM (SELECT segment AS addr, segment AS unused "
            "FROM customers UNION ALL BY NAME "
            "SELECT segment AS unused, email AS addr FROM customers) u",
            ["email"],
        ),
        (
            "SELECT unused FROM (SELECT segment AS addr, segment AS unused "
            "FROM customers UNION ALL BY NAME "
            "SELECT segment AS unused, email AS addr FROM customers) u",
            [],
        ),
        # A branch BY NAME adds a field: the others keep their own columns.
        (
            "WITH u AS (SELECT id FROM customers UNION ALL BY NAME "
            "SELECT id, email FROM customers) SELECT id FROM u",
            [],
        ),
        (
            "WITH u AS (SELECT id FROM customers UNION ALL BY NAME "
            "SELECT id, email FROM customers) SELECT email FROM u",
            ["email"],
        ),
        # A repeated output, as DuckDB names it when read: email, email_1, ...
        (
            "WITH c AS (SELECT segment AS email, email FROM customers) "
            "SELECT email_1 FROM c",
            ["email"],
        ),
        (
            "WITH c AS (SELECT segment AS email, email FROM customers) "
            "SELECT email FROM c",
            [],
        ),
        (
            "SELECT d.email_1 FROM (SELECT segment AS email, email FROM customers) d",
            ["email"],
        ),
        (
            "WITH c AS (SELECT segment AS email, segment AS email, name AS email "
            "FROM customers) SELECT email_2 FROM c",
            ["name"],
        ),
        (
            "WITH c AS (SELECT segment AS email, email, name AS email_1 "
            "FROM customers) SELECT email_1_1 FROM c",
            ["name"],
        ),
        # EXCEPT returns its first branch's rows only.
        ("SELECT segment FROM customers EXCEPT SELECT email FROM customers", []),
        # A recursive CTE, to a fixed point: email reaches c in the third round.
        (
            "WITH RECURSIVE r(a, b, c) AS (SELECT email, NULL, NULL FROM customers "
            "UNION ALL SELECT NULL, a, b FROM r WHERE a IS NOT NULL OR b IS NOT NULL) "
            "SELECT c FROM r",
            ["email"],
        ),
        (
            "WITH RECURSIVE r(i, e) AS (SELECT id, email FROM customers "
            "UNION ALL SELECT e, i FROM r WHERE i < 0) SELECT i FROM r",
            ["email"],
        ),
        (
            "WITH RECURSIVE r(i, e) AS (SELECT id, email FROM customers "
            "UNION ALL SELECT * FROM r WHERE i < 0) SELECT i FROM r",
            [],
        ),
        # Stars a pattern picks from, or that a USING join folds: places open,
        # names hold.
        ("SELECT * LIKE 'e%' FROM customers", ["email", "name"]),
        ("SELECT COLUMNS('e.*') FROM customers", ["email", "name"]),
        (
            "SELECT * FROM customers JOIN orders USING (id)",
            ["email", "name", "billing_address"],
        ),
    ],
)
def test_places_and_names_are_followed(
    loaded: OBQCValidator, sql: str, expected: list[str]
) -> None:
    assert [e.split(".", 1)[1] for e in _returned(loaded, sql)] == expected


def test_without_recorded_places_a_star_may_put_anything_anywhere() -> None:
    # An ontology loaded without oba:columnOrdinal: a star's places are unknown,
    # so a union by place lends every output every column.
    unknown = _loaded(strip_ordinals=True)
    sql = (
        "SELECT segment FROM (SELECT * FROM customers UNION ALL "
        "SELECT * FROM customers) u"
    )
    assert _returned(unknown, sql) == ["customers.email", "customers.name"]
    # So does an alias list, which names by place.
    listed = "WITH c(a, b, x) AS (SELECT * FROM customers) SELECT a FROM c"
    assert _returned(unknown, listed) == ["customers.email", "customers.name"]
    # By name it still knows.
    assert _returned(unknown, "SELECT segment FROM (SELECT * FROM customers) t") == []


@pytest.fixture(scope="module")
def email_left_out() -> OBQCValidator:
    """SHOP with customers.email a column * leaves out: a ClickHouse ALIAS."""
    customers = _table("customers", ["id", "name", "email", "segment", "created_at"])
    customers.columns[2].in_star = False
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([customers, SHOP[1]]).graph, "http://example.com/ontology/"
    )
    return validator


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # No star returns it: not the union's id, nor its third output.
        (
            "SELECT id FROM (SELECT * FROM customers UNION ALL "
            "SELECT * FROM customers) c",
            [],
        ),
        ("SELECT * FROM customers", ["name"]),
        ("SELECT c.* FROM customers c", ["name"]),
        ("SELECT x.c3 FROM (SELECT * FROM customers) AS x(c1, c2, c3)", []),
        # A name reads it all the same.
        ("SELECT email FROM customers", ["email"]),
        ("SELECT c.email FROM customers c", ["email"]),
        ("SELECT x.email FROM (SELECT email FROM customers) x", ["email"]),
        ("SELECT * FROM (SELECT *, email FROM customers) x", ["email", "name"]),
        # COLUMNS() matches it in ClickHouse, and only what its pattern does.
        ("SELECT COLUMNS('email') FROM customers", ["email"]),
        ("SELECT c.COLUMNS('mail') FROM customers c", ["email"]),
        # Not of a derived table, whose star returned none -- and there any
        # column may be one the pattern matches.
        ("SELECT COLUMNS('email') FROM (SELECT * FROM customers) x", ["name"]),
    ],
)
def test_a_column_star_leaves_out_is_returned_by_name_only(
    email_left_out: OBQCValidator, sql: str, expected: list[str]
) -> None:
    returned = [
        e.split(".", 1)[1]
        for i in email_left_out.validate(sql, dialect="clickhouse").issues
        if i.issue_type == OBQCIssueType.PERSONAL_DATA
        for e in i.related_entities
    ]
    assert returned == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # A function's arguments: one output, under its alias. ClickHouse
        # 25.8 returns concat(name, ' <', email, '>') as label.
        (
            "SELECT label FROM (SELECT concat(c.COLUMNS('^name$'), ' <', "
            "c.email, '>') AS label FROM customers c)",
            ["email", "name"],
        ),
        (
            "SELECT label FROM (SELECT concat(COLUMNS('^name$'), ' <', "
            "email, '>') AS label FROM customers)",
            ["email", "name"],
        ),
        (
            "SELECT id FROM (SELECT concat(COLUMNS('mail'), '!') AS label, id "
            "FROM customers)",
            [],
        ),
        # A subquery's: of the subquery's one output.
        (
            "SELECT id FROM (SELECT (SELECT max(COLUMNS('^name$')) FROM customers) "
            "AS n, c.id FROM customers c)",
            [],
        ),
        # With APPLY, an output each, through the function: a count of each
        # returns none of its values (checked on ClickHouse 25.8).
        ("SELECT COLUMNS('mail') APPLY(upper) FROM customers", ["email"]),
        ("SELECT * APPLY(upper) FROM customers", ["name"]),
        ("SELECT c.* APPLY(max) FROM customers c", ["name"]),
        ("SELECT * APPLY(count) FROM customers", []),
        ("SELECT * APPLY(uniq) FROM customers", []),
        ("SELECT COLUMNS('mail') APPLY(count) FROM customers", []),
        ("SELECT * APPLY(count) APPLY(toString) FROM customers", []),
        # Each named as ClickHouse names it: count(name), not name.
        (
            "SELECT name FROM (SELECT * APPLY(count), argMax(c.name, c.id) "
            "AS name FROM customers c)",
            ["name"],
        ),
        ("SELECT `count(name)` FROM (SELECT * APPLY(count) FROM customers)", []),
        ("SELECT `upper(name)` FROM (SELECT * APPLY(upper) FROM customers)", ["name"]),
    ],
)
def test_clickhouse_reads_columns_and_apply_where_they_stand(
    email_left_out: OBQCValidator, sql: str, expected: list[str]
) -> None:
    returned = [
        e.split(".", 1)[1]
        for i in email_left_out.validate(sql, dialect="clickhouse").issues
        if i.issue_type == OBQCIssueType.PERSONAL_DATA
        for e in i.related_entities
    ]
    assert returned == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # DuckDB repeats the output for each column COLUMNS() matches, named
        # after it -- or all after the alias.
        (
            "SELECT email FROM (SELECT lower(COLUMNS('name|email')) FROM customers)",
            ["customers.email"],
        ),
        # Both named x: read as x and x_1, in the table's order.
        (
            "SELECT x FROM (SELECT lower(COLUMNS('name|email')) AS x FROM customers)",
            ["customers.name"],
        ),
        (
            "SELECT x_1 FROM (SELECT lower(COLUMNS('name|email')) AS x "
            "FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT label FROM (SELECT concat(COLUMNS('^name$'), ' <', email, '>') "
            "AS label FROM customers)",
            ["customers.email", "customers.name"],
        ),
        # Counted, each returns none of its values.
        (
            "SELECT id FROM (SELECT count(COLUMNS('name|email')), max(id) AS id "
            "FROM customers)",
            [],
        ),
        # Unpacked, the columns are the function's arguments: one output.
        (
            "SELECT segment FROM (SELECT concat(*COLUMNS('name|email'), '!') AS l, "
            "segment FROM customers)",
            [],
        ),
        # The alias a template: \0 the column's name, \1 a captured group.
        (
            r"""SELECT email FROM (SELECT lower(COLUMNS('name|email')) AS "\0" """
            "FROM customers)",
            ["customers.email"],
        ),
        (
            r"""SELECT mail_e FROM (SELECT lower(COLUMNS('(e)(mail)')) AS "\2_\1" """
            "FROM customers)",
            ["customers.email"],
        ),
        (
            r"""SELECT d.x_email FROM (SELECT COLUMNS('(.*)') AS "x_\1" """
            "FROM customers) d",
            ["customers.email"],
        ),
        # No name the template makes: segment is the column's own.
        (
            r"""SELECT segment FROM (SELECT lower(COLUMNS('(e)(mail)')) AS "\2_\1", """
            "segment FROM customers)",
            [],
        ),
    ],
)
def test_duckdb_repeats_an_output_for_each_column_matched(
    shop: OBQCValidator, sql: str, expected: list[str]
) -> None:
    assert _returned(shop, sql) == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # A group's name, renamed: contact holds the addresses.
        (
            r"""WITH raw AS (SELECT lower(COLUMNS('^(.*)mail$')) AS "\1mail" """
            "FROM customers), renamed AS (SELECT * RENAME (email AS contact) "
            "FROM raw) SELECT contact FROM renamed",
            ["customers.email"],
        ),
        # n is no name the pattern makes: ^(e)mail$ captures e.
        (
            r"""SELECT n FROM (SELECT lower(COLUMNS('^(e)mail$')) AS "\1", """
            "COUNT(*) OVER () AS n FROM customers)",
            [],
        ),
        # Nor is segment a column 'mail' matches.
        (
            "SELECT segment FROM (SELECT lower(COLUMNS('mail')), segment "
            "FROM customers)",
            [],
        ),
        # Each output holds its own column.
        (
            r"""SELECT x_segment FROM (SELECT COLUMNS('(.*)') AS "x_\1" """
            "FROM customers)",
            [],
        ),
        ("SELECT COLUMNS('^id$') FROM customers", []),
        ("SELECT count(COLUMNS('name|email')) FROM customers", []),
        # Case and all, as RE2 matches; (?i) folds it.
        (
            r"""SELECT e FROM (SELECT lower(COLUMNS('^(E)mail$')) AS "\1" """
            "FROM customers)",
            [],
        ),
        (
            r"""SELECT e FROM (SELECT lower(COLUMNS('(?i)^(E)mail$')) AS "\1" """
            "FROM customers)",
            ["customers.email"],
        ),
        # A pattern Python does not read as RE2 does: any column, any group.
        (
            r"""WITH raw AS (SELECT lower(COLUMNS('^([[:alpha:]]*)mail$')) """
            r"""AS "\1mail" FROM customers) SELECT contact FROM """
            "(SELECT * RENAME (email AS contact) FROM raw)",
            ["customers.email", "customers.name"],
        ),
        (
            "SELECT COLUMNS('[[:alpha:]]') FROM customers",
            ["customers.email", "customers.name"],
        ),
        # Nor where the catalog does not spell the names: a derived table.
        (
            r"""SELECT e FROM (SELECT lower(COLUMNS('^(e)mail$')) AS "\1" """
            "FROM (SELECT * FROM customers))",
            ["customers.email", "customers.name"],
        ),
        # Two outputs of one name are read apart: value (id), value_1 (email).
        (
            "SELECT value_1 FROM (SELECT COLUMNS('id|email') AS value "
            "FROM customers)",
            ["customers.email"],
        ),
        ("SELECT value FROM (SELECT COLUMNS('id|email') AS value FROM customers)", []),
        (
            "SELECT b FROM (SELECT COLUMNS('id|email') AS value FROM customers) "
            "t(a, b)",
            ["customers.email"],
        ),
        # Where the pattern is not read, which is which is open.
        (
            "SELECT value_1 FROM (SELECT COLUMNS('[[:alpha:]]+') AS value "
            "FROM customers)",
            ["customers.email", "customers.name"],
        ),
        # Still, n is b's: DuckDB refuses a name two relations have.
        (
            r"""SELECT n FROM (SELECT COLUMNS('([[:alpha:]]+)') AS "\1" """
            "FROM customers) a, (SELECT 1 AS n) b",
            [],
        ),
    ],
)
def test_duckdb_reads_a_pattern_as_the_database_does(
    shop: OBQCValidator, sql: str, expected: list[str]
) -> None:
    """Checked on DuckDB: RE2, anywhere in the name, case and all."""
    assert _returned(shop, sql) == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # An output by itself, it is its star: the replacement's value.
        (
            "SELECT segment FROM (SELECT COLUMNS(* REPLACE (email AS segment)) "
            "FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT email FROM (SELECT (COLUMNS(* REPLACE (segment AS email))) "
            "FROM customers)",
            [],
        ),
        (
            "SELECT x FROM (SELECT COLUMNS(* RENAME (email AS x)) FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT * FROM (SELECT COLUMNS(* EXCLUDE (email, name)) FROM customers)",
            [],
        ),
        (
            "SELECT segment FROM (SELECT COLUMNS(* REPLACE (lower(email) AS segment)) "
            "FROM customers)",
            ["customers.email"],
        ),
        # In a function each is named after the column it is made of: the
        # second email, email_1, is the segment's place.
        (
            "SELECT email_1 FROM (SELECT upper(COLUMNS(* EXCLUDE (id, name) "
            "REPLACE (email AS segment))) FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT segment FROM (SELECT upper(COLUMNS(* EXCLUDE (id, name) "
            "REPLACE (segment AS email))) FROM customers)",
            [],
        ),
        (
            "SELECT email FROM (SELECT upper(COLUMNS(* EXCLUDE (id) "
            "RENAME (email AS x))) FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT segment FROM (SELECT upper(COLUMNS(* EXCLUDE (id) "
            "REPLACE (lower(name) AS name))) FROM customers)",
            [],
        ),
        # COALESCE is named after the column it takes first.
        (
            "SELECT email FROM (SELECT lower(COLUMNS(* EXCLUDE (id, email) "
            "REPLACE (coalesce(email, '') AS segment))) FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT email FROM (SELECT lower(COLUMNS(* EXCLUDE (id, email) "
            "REPLACE (ifnull((email), '') AS segment))) FROM customers)",
            ["customers.email"],
        ),
        (
            "SELECT s FROM (SELECT struct_pack(*COLUMNS(* EXCLUDE (email, name))) "
            "AS s FROM customers)",
            [],
        ),
    ],
)
def test_columns_of_a_star_holds_what_the_star_returns(
    shop: OBQCValidator, sql: str, expected: list[str]
) -> None:
    """Names and values checked on DuckDB."""
    assert _returned(shop, sql) == expected


@pytest.mark.parametrize(
    ("pattern", "read"),
    [
        ("mail", True),
        ("^(.*)mail$", True),
        ("(?i)^e", True),
        ("name|email", True),
        (r"^\w+_id$", True),
        ("[a-z]{2,5}", True),
        ("(?:e)(mail)", True),
        ("a.*?b", True),
        ("", True),
        # RE2's own, or Python's: read otherwise, or refused by one.
        ("[[:alpha:]]", False),
        (r"\pL", False),
        (r"\Qa.b\E", False),
        (r"a\z", False),
        (r"(a)\1", False),
        ("(?=a)", False),
        ("(?P<n>a)", False),
        ("a(?i)b", False),
        ("a{,3}", False),
        ("a*+", False),
        ("[a", False),
        ("é", False),
        # Backtracking Python would take long over.
        ("(a*)*b", False),
        (".*.*.*b", False),
        ("x" * 201, False),
    ],
)
def test_a_pattern_is_read_only_where_python_reads_it_as_re2(
    pattern: str, read: bool
) -> None:
    assert (as_re2(pattern) is not None) is read


@pytest.fixture(scope="module")
def mixed_case() -> OBQCValidator:
    """SHOP with accounts.Email, another column than customers.email, people
    with both, and users with an id alone."""
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology(
            [
                *SHOP,
                _table("accounts", ["id", "Email", "note"]),
                _table("people", ["id", "Email", "email"]),
                _table("users", ["id", "note"]),
            ]
        ).graph,
        "http://example.com/ontology/",
    )
    return validator


@pytest.mark.parametrize(
    ("sql", "dialect", "expected"),
    [
        # A USING or NATURAL join returns id once: contact is email (DuckDB).
        (
            "SELECT contact FROM (SELECT COLUMNS('id|email') FROM users u "
            "JOIN customers c USING (id)) t(k, contact)",
            "duckdb",
            ["customers.email"],
        ),
        (
            "SELECT contact FROM (SELECT COLUMNS('id|email') FROM users u "
            "NATURAL JOIN customers c) t(k, contact)",
            "duckdb",
            ["customers.email"],
        ),
        (
            "SELECT contact FROM (SELECT COLUMNS('id|email') FROM users u "
            "JOIN customers c ON u.id = c.id) t(k, j, contact)",
            "duckdb",
            ["customers.email"],
        ),
        # Across a union whose places are open, value is still there twice.
        (
            "SELECT value_1 FROM (SELECT COLUMNS('name|email') AS value FROM users "
            "JOIN customers USING (id) UNION ALL SELECT 'n', 'e')",
            "duckdb",
            ["customers.email", "customers.name"],
        ),
        # A folded column comes once: value_1 and id_1 are the email.
        (
            "SELECT value_1 FROM (SELECT COLUMNS('^id$') AS value, email AS value_1 "
            "FROM users JOIN customers USING (id))",
            "duckdb",
            ["customers.email"],
        ),
        (
            "SELECT value FROM (SELECT COLUMNS('^id$') AS value, email AS value_1 "
            "FROM users JOIN customers USING (id))",
            "duckdb",
            [],
        ),
        (
            "SELECT id_1 FROM (SELECT *, email AS id_1 FROM users "
            "JOIN customers USING (id))",
            "duckdb",
            ["customers.email"],
        ),
        (
            "SELECT id_1 FROM (SELECT *, email AS id_1 FROM users "
            "NATURAL JOIN customers)",
            "duckdb",
            ["customers.email"],
        ),
        # A third relation's email is its own: email_1 (DuckDB).
        (
            "SELECT email_1 FROM (SELECT * FROM customers c JOIN customers d "
            "USING (email) JOIN customers e ON e.id = c.id)",
            "duckdb",
            ["customers.email"],
        ),
        (
            "SELECT email_1 FROM (SELECT COLUMNS('email') FROM customers c "
            "JOIN customers d USING (email) JOIN customers e ON e.id = c.id)",
            "duckdb",
            ["customers.email"],
        ),
        # A derived table folds as a table does.
        (
            "SELECT value_1 FROM (SELECT COLUMNS('^id$') AS value, email AS value_1 "
            "FROM (SELECT id FROM users) u NATURAL JOIN customers c)",
            "duckdb",
            ["customers.email"],
        ),
        # ClickHouse reads a string in EXCEPT as a pattern: b is email.
        (
            "SELECT b FROM (SELECT * EXCEPT ('^id$') FROM customers) t(a, b)",
            "clickhouse",
            ["customers.email"],
        ),
        ("SELECT * EXCEPT ('mail') FROM customers", "clickhouse", ["customers.name"]),
        # One not read here: any may be left out, and b any column.
        (
            "SELECT b FROM (SELECT * EXCEPT ('[[:alpha:]]d') FROM customers) "
            "t(a, b)",
            "clickhouse",
            ["customers.email", "customers.name"],
        ),
    ],
)
def test_a_star_or_columns_keeps_each_output_in_its_place(
    mixed_case: OBQCValidator, sql: str, dialect: str, expected: list[str]
) -> None:
    """Checked on DuckDB and ClickHouse 25.8."""
    assert _returned(mixed_case, sql, dialect) == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # Email and email are two names: neither is qualified.
        (
            "SELECT email FROM (SELECT d.email FROM accounts c "
            "JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT email FROM (SELECT * FROM accounts c "
            "JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT Email FROM (SELECT * FROM accounts c "
            "JOIN customers d ON c.id = d.id)",
            ["accounts.Email"],
        ),
        (
            "SELECT `toString(email)` FROM (SELECT * APPLY(toString) "
            "FROM accounts c JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT `UPPER(Email)` FROM (SELECT COLUMNS('mail') APPLY(UPPER) "
            "FROM accounts)",
            ["accounts.Email"],
        ),
        # Two of one table.
        ("SELECT Email FROM people", ["people.Email"]),
        ("SELECT email FROM people", ["people.email"]),
        ("SELECT * FROM people", ["people.Email", "people.email"]),
        # EXCEPT (email) keeps Email, REPLACE (... AS email) leaves it be.
        (
            "SELECT * EXCEPT (email) FROM accounts c JOIN customers d "
            "ON c.id = d.id",
            ["accounts.Email", "customers.name"],
        ),
        (
            "SELECT Email FROM (SELECT * REPLACE (1 AS email) FROM accounts c "
            "JOIN customers d ON c.id = d.id)",
            ["accounts.Email"],
        ),
    ],
)
def test_clickhouse_tells_names_apart_by_case(
    mixed_case: OBQCValidator, sql: str, expected: list[str]
) -> None:
    """Checked on ClickHouse 25.8: Email, email, UPPER(email) as written."""
    assert _returned(mixed_case, sql, "clickhouse") == expected


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        # A column two relations have: d.email of the second (ClickHouse 25.8).
        (
            "SELECT `toString(d.email)` FROM (SELECT * APPLY(toString) "
            "FROM customers c JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT `d.email` FROM (SELECT * FROM customers c "
            "JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT d.email FROM (SELECT * FROM customers c "
            "JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT `d.email` FROM (SELECT c.id, d.email FROM customers c "
            "JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        (
            "SELECT `toString(d.email)` FROM (SELECT COLUMNS('mail') "
            "APPLY(toString) FROM customers c JOIN customers d ON c.id = d.id)",
            ["customers.email"],
        ),
        # Of more than two, each one's -- and before 24.3 every column.
        (
            "SELECT `c.email` FROM (SELECT * FROM customers c JOIN orders o "
            "ON o.customer_id = c.id JOIN customers d ON d.id = c.id)",
            ["customers.email"],
        ),
        (
            "SELECT `c.name` FROM (SELECT * FROM customers c JOIN orders o "
            "ON o.customer_id = c.id JOIN customers d ON d.id = c.id)",
            ["customers.name"],
        ),
        # A USING column is one; the rest are still two.
        (
            "SELECT `d.name` FROM (SELECT * FROM customers c "
            "JOIN customers d USING (id))",
            ["customers.name"],
        ),
        # A column one relation has keeps its name.
        (
            "SELECT `toString(billing_address)` FROM (SELECT * APPLY(toString) "
            "FROM customers c JOIN orders o ON o.customer_id = c.id)",
            ["orders.billing_address"],
        ),
        (
            "SELECT `d.email` FROM (SELECT c.id, d.segment AS email "
            "FROM customers c JOIN customers d ON c.id = d.id)",
            [],
        ),
    ],
)
def test_clickhouse_names_a_column_two_relations_have_by_its_relation(
    shop: OBQCValidator, sql: str, expected: list[str]
) -> None:
    """Checked on ClickHouse 25.8, and with enable_analyzer = 0."""
    assert _returned(shop, sql, "clickhouse") == expected


def test_a_replacement_in_a_table_the_ontology_lacks_is_still_returned(
    loaded: OBQCValidator,
) -> None:
    sql = (
        "SELECT u.* REPLACE ((SELECT email FROM customers LIMIT 1) AS note) "
        "FROM unknown_t u"
    )
    assert _returned(loaded, sql) == ["customers.email"]


def test_the_warning_names_each_column_and_its_kind(shop: OBQCValidator) -> None:
    (warning,) = [
        i
        for i in shop.validate("SELECT name, email FROM customers").issues
        if i.issue_type == OBQCIssueType.PERSONAL_DATA
    ]
    assert warning.severity.value == "warning"
    assert warning.message.endswith("customers.email (email), customers.name (name)")
    assert "COUNT(DISTINCT" in (warning.suggestion or "")


def test_a_query_that_cannot_be_scoped_is_judged_by_names(
    shop: OBQCValidator, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: Any) -> Any:
        raise RuntimeError("no scope")

    monkeypatch.setattr("src.obqc_validator.result_columns", fail)
    assert _returned(shop, "SELECT email FROM customers") == ["customers.email"]
    assert _returned(shop, "SELECT * FROM customers") == [
        "customers.email",
        "customers.name",
    ]
    assert _returned(shop, "SELECT segment FROM customers") == []


def test_no_warning_when_switched_off(
    shop: OBQCValidator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DETECT_VARIABLE, "false")
    assert _returned(shop, "SELECT email FROM customers") == []


def test_an_ontology_without_the_tags_warns_of_none() -> None:
    generator = _ontology(SHOP)
    for triple in list(
        generator.graph.triples((None, generator.oba_ns.personalData, None))
    ):
        generator.graph.remove(triple)
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    assert _returned(validator, "SELECT email FROM customers") == []


# --- Discovery ----------------------------------------------------------------------


def test_discovery_lists_the_personal_data() -> None:
    section = _personal_data_section(SHOP)
    assert section["personal_data"] == {
        "customers": {"name": "name", "email": "email"},
        "orders": {"billing_address": "address"},
    }
    assert "personal_data_note" in section
    assert _personal_data_section([_table("orders", ["id", "total"])]) == {}


def test_discovery_lists_a_few_tables_and_counts_the_rest() -> None:
    tables = [_table(f"users_{i:03d}", ["id", "email"]) for i in range(40)]
    section = _personal_data_section(tables)
    assert len(section["personal_data"]) == MAX_LISTED_PERSONAL_TABLES
    assert section["more_personal_data_tables"] == 40 - MAX_LISTED_PERSONAL_TABLES


def test_table_details_mark_each_column() -> None:
    columns = {c["name"]: c.get("personal_data") for c in _columns(SHOP[0])}
    assert columns == {
        "id": None,
        "name": "name",
        "email": "email",
        "segment": None,
        "created_at": None,
    }


# --- Through the tools --------------------------------------------------------------


@pytest.fixture
def crm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    import duckdb

    path = tmp_path / "crm.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR, "
        "email VARCHAR, segment VARCHAR)"
    )
    con.execute(
        "INSERT INTO customers VALUES (1, 'Ada', 'ada@example.com', 'A'), "
        "(2, 'Bo', 'bo@example.com', 'B')"
    )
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
    monkeypatch.delenv(DETECT_VARIABLE, raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    yield tmp_path
    fresh.cleanup()


def _data(result: Any) -> Any:
    return result.data if not isinstance(result.data, str) else json.loads(result.data)


async def test_through_the_tools(crm: Path) -> None:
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

        found = _data(
            await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        )
        assert found["personal_data"] == {
            "customers": {"name": "name", "email": "email"}
        }
        details = _data(
            await client.call_tool(
                "get_table_details", {**on, "table_name": "customers"}
            )
        )
        assert {c["name"]: c.get("personal_data") for c in details["columns"]}[
            "email"
        ] == "email"

        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        async def run(sql: str) -> Any:
            return _data(
                await client.call_tool(
                    "execute_sql_query",
                    {**on, "checklist_completed": True, "sql_query": sql},
                )
            )

        listed = await run("SELECT name, email FROM main.customers")
        assert listed["success"] is True, listed  # a warning, not a refusal
        assert any(
            "personal data" in w and "customers.email (email)" in w
            for w in listed["warnings"]
        )
        counted = await run("SELECT COUNT(DISTINCT email) AS n FROM main.customers")
        assert counted["success"] is True
        assert not any("personal data" in w for w in counted.get("warnings", []))
