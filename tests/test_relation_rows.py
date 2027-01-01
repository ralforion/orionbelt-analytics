# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A relation that groups, limits or de-duplicates, joined to an order.

Each verdict is checked against DuckDB: a relation with several rows per order
repeats its total, one with a single row does not.
"""

from pathlib import Path
from typing import Any

import duckdb
import pytest

from src.database_manager import ColumnInfo, DatabaseManager, TableInfo
from src.obqc_validator import OBQCSeverity, OBQCValidator
from src.ontology_generator import OntologyGenerator

COLUMNS = {
    "customers": ["customer_id", "name", "region"],
    "products": ["product_id", "label"],
    "orders": ["order_id", "customer_id", "status", "total"],
    "lines": ["line_id", "order_id", "product_id", "qty"],
    "scales": ["scale_id", "weight", "amount", "width"],
    "loads": ["load_id", "scale_id"],
    "accounts": ["account_id", "funds"],
    "entries": ["entry_id", "account_id"],
    "prices": ["price", "amount"],
    "sales": ["sale_id", "price"],
    "ticks": ["tick", "amount"],
    "reads": ["read_id", "tick"],
    "hours": ["hour", "amount"],
    "shifts": ["shift_id", "hour"],
    "days": ["day", "amount"],
    "events": ["event_id", "order_id"],
    "visits": ["visit_id", "day"],
    "notes": ["order_id", "note"],
}
#: Tables that declare no primary key.
KEYLESS = {"notes"}
FOREIGN = {
    "orders": {"customer_id": "customers"},
    "lines": {"order_id": "orders", "product_id": "products"},
    "loads": {"scale_id": "scales"},
    "entries": {"account_id": "accounts"},
    "sales": {"price": "prices"},
    "reads": {"tick": "ticks"},
    "shifts": {"hour": "hours"},
    "visits": {"day": "days"},
    "events": {"order_id": "orders"},
    "notes": {"order_id": "orders"},
}
TYPES = dict.fromkeys(("name", "region", "label", "status", "note"), "VARCHAR")
TYPES |= {"weight": "FLOAT", "width": "DOUBLE", "account_id": "BIGINT"}
TYPES |= {"price": "DECIMAL(12,2)", "tick": "TIMESTAMP_NS", "hour": "TIMESTAMPTZ"}
TYPES |= {"day": "DATE", "event_id": "BIGINT"}


@pytest.fixture(scope="module")
def shop() -> tuple[Any, OBQCValidator]:
    """Two orders, the first with three lines of two products."""
    connection = duckdb.connect()
    connection.execute("""
        CREATE TABLE customers (customer_id INT PRIMARY KEY, name TEXT, region TEXT);
        INSERT INTO customers VALUES (1, 'a', 'x'), (2, 'b', 'x');
        CREATE TABLE products (product_id INT PRIMARY KEY, label TEXT);
        INSERT INTO products VALUES (1, 'p'), (2, 'q');
        CREATE TABLE orders (order_id INT PRIMARY KEY, customer_id INT, status TEXT,
                             total INT);
        INSERT INTO orders VALUES (1, 1, 's', 10), (2, 2, 's', 20);
        CREATE TABLE lines (line_id INT PRIMARY KEY, order_id INT, product_id INT,
                            qty INT);
        INSERT INTO lines VALUES (1, 1, 1, 1), (2, 1, 2, 1), (3, 1, 2, 2), (4, 2, 1, 1);
        CREATE TABLE scales (scale_id INT PRIMARY KEY, weight FLOAT, amount INT,
                             width DOUBLE);
        INSERT INTO scales VALUES (1, 1, 10, 16777217);
        CREATE TABLE loads (load_id INT PRIMARY KEY, scale_id INT);
        CREATE TABLE accounts (account_id BIGINT PRIMARY KEY, funds INT);
        INSERT INTO accounts VALUES (9007199254740992, 30), (9007199254740993, 30);
        CREATE TABLE entries (entry_id INT PRIMARY KEY, account_id BIGINT);
        INSERT INTO entries VALUES (1, 9007199254740992), (2, 9007199254740993);
        CREATE TABLE prices (price DECIMAL(12,2) PRIMARY KEY, amount INT);
        INSERT INTO prices VALUES (1.01, 10), (1.02, 20);
        CREATE TABLE sales (sale_id INT PRIMARY KEY, price DECIMAL(12,2));
        INSERT INTO sales VALUES (1, 1.01), (2, 1.02);
        SET TimeZone = 'Europe/Berlin';
        CREATE TABLE ticks (tick TIMESTAMP_NS PRIMARY KEY, amount INT);
        INSERT INTO ticks VALUES ('2024-01-01 00:00:00.000000001', 10),
                                 ('2024-01-01 00:00:00.000000002', 20);
        CREATE TABLE reads AS SELECT row_number() OVER () AS read_id, tick FROM ticks;
        CREATE TABLE hours (hour TIMESTAMPTZ PRIMARY KEY, amount INT);
        INSERT INTO hours VALUES ('2024-10-27 00:30:00+00', 10),
                                 ('2024-10-27 01:30:00+00', 20);
        CREATE TABLE shifts AS SELECT row_number() OVER () AS shift_id, hour FROM hours;
        CREATE TABLE days (day DATE PRIMARY KEY, amount INT);
        INSERT INTO days VALUES ('2011-12-30', 10), ('2011-12-31', 20);
        CREATE TABLE visits AS SELECT row_number() OVER () AS visit_id, day FROM days;
        CREATE TABLE events (event_id BIGINT PRIMARY KEY, order_id INT);
        CREATE TABLE notes AS SELECT order_id, 'n' AS note FROM lines;
        INSERT INTO events VALUES (9007199254740992, 1), (9007199254740993, 1);
        """)
    tables = []
    for table, columns in COLUMNS.items():
        key = columns[0] if table not in KEYLESS else ""
        infos = [
            ColumnInfo(
                c,
                TYPES.get(c, "INTEGER"),
                True,
                c == key,
                c in FOREIGN.get(table, {}),
            )
            for c in columns
        ]
        foreign = [
            {"column": c, "referenced_table": t, "referenced_column": c}
            for c, t in FOREIGN.get(table, {}).items()
        ]
        tables.append(TableInfo(table, "main", infos, [key] if key else [], foreign))
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(tables)
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return connection, validator


def _queries(relation: str, condition: str = "", key: str = "") -> list[str]:
    outputs = f"{key or 1}, SUM(o.total), COUNT(o.order_id), COUNT(DISTINCT o.order_id)"
    on = f"ON i.order_id = o.order_id{condition}"
    group = f" GROUP BY {key}" if key else ""
    return [
        f"WITH i AS ({relation}) SELECT {outputs} FROM orders o JOIN i {on}{group}",
        f"SELECT {outputs} FROM orders o LEFT JOIN ({relation}) i {on}{group}",
        f"WITH lines AS ({relation.replace('FROM lines', 'FROM main.lines')}) "
        f"SELECT {outputs} FROM orders o JOIN lines i {on}{group}",
    ]


def _repeats(connection: Any, sql: str) -> bool:
    return any(row[2] > row[3] for row in connection.execute(sql).fetchall())


SEVERAL = [
    "SELECT order_id FROM lines LIMIT 100",
    "SELECT order_id FROM lines ORDER BY qty LIMIT 3",
    "SELECT order_id FROM (SELECT order_id FROM lines LIMIT 100) z",
    "SELECT order_id, SUM(qty) OVER (PARTITION BY order_id) AS q FROM lines",
    "SELECT order_id, product_id, SUM(qty) AS q FROM lines GROUP BY 1, 2",
    "SELECT order_id, SUM(qty) AS q FROM lines GROUP BY order_id, product_id",
    "SELECT order_id, product_id, SUM(qty) AS q FROM lines GROUP BY ALL",
    "SELECT order_id, line_id FROM lines GROUP BY 1, 2 HAVING COUNT(*) > 0",
    "SELECT DISTINCT order_id, product_id FROM lines",
    "SELECT DISTINCT ON (line_id) order_id FROM lines",
    "SELECT order_id FROM lines GROUP BY order_id, uuid()",
    "SELECT order_id FROM lines ORDER BY qty LIMIT 90%",
    "SELECT order_id, product_id FROM lines UNION SELECT order_id, 9 FROM lines",
    "SELECT order_id, line_id FROM lines EXCEPT SELECT 9, 9",
    "SELECT order_id FROM lines EXCEPT ALL SELECT 9",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) <= 2",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY line_id ORDER BY qty) = 1",
    "SELECT order_id, SUM(qty) AS q, UNNEST([1, 2]) AS n FROM lines GROUP BY order_id",
    "SELECT MAX(order_id) AS order_id FROM lines GROUP BY order_id, product_id",
    "SELECT order_id, UNNEST([1, 2]) AS n FROM lines GROUP BY order_id, UNNEST([1, 2])",
    "SELECT order_id, SUM(qty) AS q FROM lines GROUP BY order_id "
    "ORDER BY UNNEST([1, 2])",
    "SELECT order_id FROM (SELECT order_id, ROW_NUMBER() OVER "
    "(PARTITION BY line_id ORDER BY qty) AS n FROM lines) z WHERE z.n = 1",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) BETWEEN 1 AND 2",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) IN (1, 2)",
    "SELECT order_id FROM lines " "QUALIFY COUNT(*) OVER (PARTITION BY order_id) >= 1",
    # Two queries with one row per order each, that no two of are equal.
    "SELECT order_id, 'a' AS s FROM lines UNION SELECT order_id, 'b' FROM lines",
    "SELECT order_id, 'a' AS s FROM lines GROUP BY 1 "
    "UNION ALL SELECT order_id, 'a' FROM lines GROUP BY 1",
    "SELECT order_id, 'a' AS s FROM main.orders "
    "UNION SELECT order_id, 'b' FROM main.orders",
    "SELECT order_id, 'a' AS s FROM main.orders "
    "UNION ALL SELECT order_id, 'b' FROM main.orders",
]

ONE = [
    "SELECT order_id, SUM(qty) AS q FROM lines GROUP BY order_id",
    "SELECT order_id, SUM(qty) AS q FROM lines GROUP BY ALL",
    "SELECT order_id FROM lines ORDER BY qty LIMIT 1",
    "SELECT order_id FROM lines LIMIT (1)",
    "SELECT DISTINCT order_id, UNNEST([7, 7]) AS n FROM lines",
    "SELECT MAX(order_id) AS order_id FROM lines",
    "SELECT MAX(order_id) AS order_id, SUM(qty) AS q FROM lines GROUP BY order_id",
    "SELECT DISTINCT order_id FROM lines",
    "SELECT DISTINCT ON (order_id) order_id, qty FROM lines",
    # DISTINCT comes after what sorts the rows.
    "SELECT DISTINCT order_id FROM lines ORDER BY UNNEST([1, 2])",
    "(SELECT DISTINCT order_id FROM lines) ORDER BY UNNEST([1, 2])",
    "SELECT order_id FROM lines UNION SELECT order_id FROM lines",
    "SELECT order_id FROM lines EXCEPT SELECT 9",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) = 1",
    "SELECT z.order_id FROM (SELECT order_id, ROW_NUMBER() OVER "
    "(PARTITION BY order_id ORDER BY qty) AS n FROM lines) z WHERE z.n = 1",
    # What the order fixes, by keys: its customer, and the customer's name.
    "SELECT b.order_id, b.status, k.name, SUM(l.qty) AS q FROM lines l "
    "JOIN orders b ON b.order_id = l.order_id "
    "JOIN customers k ON k.customer_id = b.customer_id GROUP BY 1, 2, 3",
    "SELECT DISTINCT l.order_id, b.total FROM lines l "
    "JOIN orders b ON b.order_id = l.order_id",
    "SELECT order_id FROM orders LIMIT 100",
    # The prior period's row, one for each.
    "SELECT order_id + 1 AS order_id, SUM(qty) AS q FROM lines GROUP BY order_id",
    "SELECT order_id, 'a' AS s FROM lines UNION SELECT order_id, 'a' FROM lines",
    # One row per order before the window picks of them, or by HAVING.
    "SELECT order_id, SUM(qty) AS q FROM lines GROUP BY order_id "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY SUM(qty)) <= 2",
    "SELECT order_id FROM lines "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) BETWEEN 1 AND 1",
    "SELECT order_id FROM lines "
    "QUALIFY RANK() OVER (PARTITION BY order_id ORDER BY line_id) = 1",
    "SELECT order_id FROM lines GROUP BY order_id, product_id HAVING product_id = 1",
]


@pytest.mark.parametrize("relation", SEVERAL)
def test_several_rows_per_order_are_blocked(
    shop: tuple[Any, OBQCValidator], relation: str
) -> None:
    connection, validator = shop
    for sql in _queries(relation):
        assert _repeats(connection, sql), sql
        result = validator.validate(sql, "duckdb")
        assert not result.is_valid and result.fan_trap_findings, sql


@pytest.mark.parametrize("relation", ONE)
def test_one_row_per_order_passes(
    shop: tuple[Any, OBQCValidator], relation: str
) -> None:
    connection, validator = shop
    for sql in _queries(relation):
        assert not _repeats(connection, sql), sql
        result = validator.validate(sql, "duckdb")
        assert result.is_valid and not result.fan_trap_findings, sql


@pytest.mark.parametrize(
    ("relation", "condition", "key"),
    [
        # Pinned, or grouped by, what the relation has a row for.
        (SEVERAL[4], " AND i.product_id = 2", ""),
        (SEVERAL[4], "", "i.product_id"),
        (SEVERAL[8], "", "i.product_id"),
        (
            "SELECT order_id, UNNEST([1, 2]) AS n FROM lines GROUP BY order_id",
            " AND i.n = 1",
            "",
        ),
        ("SELECT DISTINCT order_id, UNNEST([1, 2]) AS n FROM lines", "", "i.n"),
        (
            "SELECT order_id, ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty) "
            "AS n FROM lines",
            " AND i.n = 1",
            "",
        ),
        (
            "SELECT order_id, 1 AS one, ROW_NUMBER() OVER (PARTITION BY order_id "
            "ORDER BY qty) AS n FROM lines",
            " AND i.n <= i.one",
            "",
        ),
        (
            "SELECT order_id, 1 AS one, ROW_NUMBER() OVER (PARTITION BY order_id "
            "ORDER BY qty) AS n FROM lines",
            " AND i.n = i.one",
            "",
        ),
    ],
)
def test_a_join_or_a_group_that_fixes_the_row_passes(
    shop: tuple[Any, OBQCValidator], relation: str, condition: str, key: str
) -> None:
    connection, validator = shop
    for sql in _queries(relation, condition, key):
        assert not _repeats(connection, sql), sql
        assert not validator.validate(sql, "duckdb").fan_trap_findings, sql


def test_a_column_of_no_key_left_open_warns(shop: tuple[Any, OBQCValidator]) -> None:
    """One quantity per order, or several: no key says."""
    _, validator = shop
    for sql in _queries("SELECT DISTINCT order_id, qty FROM lines"):
        result = validator.validate(sql, "duckdb")
        assert result.is_valid and result.fan_trap_findings, sql
        (issue,) = [i for i in result.issues if "an-trap" in i.message]
        assert issue.severity == OBQCSeverity.WARNING
        assert "whether qty can have more than one value" in issue.message


def test_a_measure_of_the_relation_itself_is_not_judged_by_its_joins(
    shop: tuple[Any, OBQCValidator],
) -> None:
    """Each order's total once: the relation undid the join inside it."""
    _, validator = shop
    joined = "FROM orders o JOIN lines l ON l.order_id = o.order_id"
    for relation in (
        f"SELECT DISTINCT o.order_id, o.total {joined}",
        f"SELECT o.order_id, MAX(o.total) AS total {joined} GROUP BY o.order_id",
        f"SELECT o.total {joined} QUALIFY "
        "ROW_NUMBER() OVER (PARTITION BY o.order_id ORDER BY l.qty) = 1",
    ):
        sql = f"SELECT SUM(total) FROM ({relation}) x"
        assert validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    ("condition", "repeats"),
    [
        ("i.order_id BETWEEN o.order_id AND o.order_id", False),
        ("i.order_id IN (o.order_id)", False),
        ("i.order_id >= o.order_id AND i.order_id <= o.order_id", False),
        ("(i.order_id = o.order_id AND i.q > 1) OR (o.order_id = i.order_id)", False),
        ("CAST(i.order_id AS BIGINT) = o.order_id", False),
        ("COALESCE(i.order_id, 0) = COALESCE(o.order_id, 0)", False),
        ("i.order_id + 1 = o.order_id + 1", False),
        ("i.order_id = (SELECT MAX(y.order_id) FROM main.orders y)", False),
        (
            "i.order_id = (SELECT MIN(y.order_id) FROM main.orders y "
            "WHERE y.order_id = o.order_id)",
            False,
        ),
        ("i.order_id >= o.order_id", True),
        ("i.order_id = o.order_id OR i.q > 0", True),
    ],
)
def test_what_a_condition_fixes(
    shop: tuple[Any, OBQCValidator], condition: str, repeats: bool
) -> None:
    connection, validator = shop
    sql = (
        "SELECT 1, SUM(o.total), COUNT(o.order_id), COUNT(DISTINCT o.order_id) "
        f"FROM orders o JOIN ({ONE[0]}) i ON {condition}"
    )
    assert _repeats(connection, sql) is repeats, sql
    assert validator.validate(sql, "duckdb").is_valid is not repeats, sql


PRODUCTS = "JOIN products p ON p.product_id = i.product_id"


@pytest.mark.parametrize("relation", [SEVERAL[4], SEVERAL[8]])
@pytest.mark.parametrize(
    ("more", "key", "repeats"),
    [
        (PRODUCTS, "", True),
        (f"LEFT {PRODUCTS}", "", True),
        ("CROSS JOIN products p WHERE p.product_id = i.product_id", "", True),
        # One product, or a total for each.
        (f"{PRODUCTS} AND p.product_id = 1", "", False),
        (f"{PRODUCTS} WHERE p.product_id = 1", "", False),
        (PRODUCTS, "p.product_id", False),
    ],
)
def test_a_lookup_joined_by_the_relation_fixes_none_of_its_columns(
    shop: tuple[Any, OBQCValidator], relation: str, more: str, key: str, repeats: bool
) -> None:
    connection, validator = shop
    outputs = f"{key or 1}, SUM(o.total), COUNT(o.order_id), COUNT(DISTINCT o.order_id)"
    inner = relation.replace("FROM lines", "FROM main.lines")
    sql = (
        f"WITH lines AS ({inner}) SELECT {outputs} FROM orders o "
        f"JOIN lines i ON i.order_id = o.order_id {more}"
        + (f" GROUP BY {key}" if key else "")
    )
    assert _repeats(connection, sql) is repeats, sql
    assert validator.validate(sql, "duckdb").is_valid is not repeats, sql


@pytest.mark.parametrize(
    ("relation", "condition"),
    [
        # Rows that tie; two keys that are one FLOAT; NULL and 2.
        (
            "SELECT order_id, RANK() OVER (PARTITION BY order_id ORDER BY qty) AS n "
            "FROM lines",
            "i.order_id = o.order_id AND i.n = 1",
        ),
        (ONE[0], "CAST(i.order_id AS FLOAT) = o.order_id"),
        (
            "SELECT CAST(order_id AS FLOAT) AS order_id FROM lines GROUP BY order_id",
            "i.order_id = o.order_id",
        ),
        (
            "SELECT COALESCE(order_id, 2) AS order_id FROM lines GROUP BY order_id",
            "i.order_id = o.order_id",
        ),
    ],
)
def test_what_may_be_several_rows_warns(
    shop: tuple[Any, OBQCValidator], relation: str, condition: str
) -> None:
    _, validator = shop
    sql = f"SELECT SUM(o.total) FROM orders o JOIN ({relation}) i ON {condition}"
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and result.fan_trap_findings, sql


def test_another_aggregate_does_not_turn_a_warning_into_an_error(
    shop: tuple[Any, OBQCValidator],
) -> None:
    _, validator = shop
    read = "FROM orders o JOIN (SELECT DISTINCT order_id, qty FROM lines) i"
    joined = f"{read} ON i.order_id = o.order_id"
    several = "SELECT DISTINCT order_id, product_id FROM lines"
    for scalar, valid in (
        ("SELECT MAX(total) FROM orders", True),
        (
            f"SELECT MAX(z.total) FROM orders z JOIN ({several}) y USING (order_id)",
            True,
        ),
        (
            f"SELECT SUM(z.total) FROM orders z JOIN ({several}) y "
            "ON y.order_id = z.order_id",
            False,
        ),
    ):
        sql = f"SELECT ({scalar}), SUM(o.total) {joined}"
        result = validator.validate(sql, "duckdb")
        assert result.is_valid is valid and result.fan_trap_findings, sql


def _judge(shop: tuple[Any, OBQCValidator], join: str) -> tuple[bool, str]:
    """Whether DuckDB repeats an order in *join*, and what OBQC says of its total."""
    connection, validator = shop
    counts = "1, 1, COUNT(o.order_id), COUNT(DISTINCT o.order_id)"
    repeats = _repeats(connection, f"SELECT {counts} FROM main.orders o {join}")
    sql = f"SELECT SUM(o.total) FROM main.orders o {join}"
    result = validator.validate(sql, "duckdb")
    if not result.is_valid:
        # For the fan-out, not for SQL that does not parse.
        assert result.fan_trap_blocking, [issue.message for issue in result.issues]
        return repeats, "blocks"
    return repeats, "warns" if result.fan_trap_findings else "passes"


_ON = "i.order_id = o.order_id"
_UUID = "a0000000-0000-0000-0000-000000000000"
_NTH = "ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY qty)"
_NUMBERED = f"(SELECT order_id, {_NTH} AS n FROM main.lines)"
_TWICE = "SELECT order_id FROM main.orders{} UNION ALL SELECT order_id FROM main.orders"


def _picked(test: str) -> str:
    return f"JOIN (SELECT order_id FROM main.lines QUALIFY {test}) i ON {_ON}"


def _union(one: str, other: str, all_: str = "") -> str:
    return f"JOIN ({one} UNION{all_} {other}) i ON {_ON}"


@pytest.mark.parametrize(
    ("join", "verdict"),
    [
        # An inequality joins several products to an order.
        *(
            (
                f"JOIN ({SEVERAL[8].replace('lines', 'main.lines')}) i ON {_ON} "
                f"JOIN products p ON p.product_id = i.product_id AND {test}",
                "blocks",
            )
            for test in ("p.product_id <= o.total", "p.label <> o.status")
        ),
        # Several numbers pass, though one is written.
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n IN (1, o.customer_id + 1)", "blocks"),
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n BETWEEN '1' AND '2'", "blocks"),
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n BETWEEN '1' AND '1'", "passes"),
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n <= '1'", "passes"),
        (
            f"JOIN {_NUMBERED} i ON {_ON} JOIN products p ON p.product_id = i.n",
            "blocks",
        ),
        (_picked(f"{_NTH} IN (line_id)"), "blocks"),
        # A window that reads the row itself counts one in each.
        (
            _picked("COUNT(*) OVER (PARTITION BY order_id ROWS CURRENT ROW) = 1"),
            "blocks",
        ),
        (
            _picked("COUNT(*) OVER (PARTITION BY order_id ORDER BY line_id) = 1"),
            "passes",
        ),
        # Two queries of the same outputs, over other rows.
        (
            _union(
                "SELECT order_id, SUM(qty) FROM main.lines WHERE line_id < 2 GROUP BY 1",
                "SELECT order_id, SUM(qty) FROM main.lines WHERE line_id > 2 GROUP BY 1",
            ),
            "warns",
        ),
        (
            _union(
                "SELECT order_id, product_id FROM main.lines WHERE product_id = 1",
                "SELECT order_id, product_id FROM main.lines WHERE product_id = 2",
            ),
            "warns",
        ),
        (
            "JOIN (SELECT order_id, '1' AS s FROM main.lines UNION "
            f"SELECT order_id, '01' FROM main.lines) i ON {_ON} AND i.s = 1",
            "warns",
        ),
        (
            "JOIN (SELECT order_id, '1' AS s FROM main.lines UNION "
            f"SELECT order_id, '01' FROM main.lines) i ON {_ON} AND i.s = '1'",
            "passes",
        ),
        # Orders twice, unless what the two filter is apart.
        (f"JOIN ({_TWICE.format('')}) i ON {_ON}", "blocks"),
        (
            f"JOIN ({_TWICE.format(' WHERE total > 1')} WHERE total > 1) i ON {_ON}",
            "blocks",
        ),
        (
            f"JOIN ({_TWICE.format(' WHERE total > 1')} WHERE total > 5) i ON {_ON}",
            "warns",
        ),
        (
            f"JOIN ({_TWICE.format(' WHERE total < 15')} WHERE total >= 15) i ON {_ON}",
            "passes",
        ),
        # A join that repeats no row, whatever it reads.
        *(
            (f"{kind} JOIN ({relation}) i ON {_ON}", "passes")
            for kind in ("SEMI", "ANTI")
            for relation in (
                _TWICE.format(""),
                "SELECT order_id FROM main.lines LIMIT 9",
            )
        ),
        (f"LEFT JOIN ({_TWICE.format('')}) i ON {_ON} AND FALSE", "passes"),
        (
            f"LEFT JOIN ({_TWICE.format('')}) i ON {_ON} WHERE i.order_id IS NULL",
            "passes",
        ),
        (f"LEFT JOIN ({_TWICE.format('')}) i ON {_ON}", "blocks"),
        # What another join finds no row for says nothing of this one.
        (
            f"JOIN ({_TWICE.format('')}) i ON {_ON} ANTI JOIN products p ON FALSE",
            "blocks",
        ),
        # Only a constant added keeps two values apart.
        (
            "JOIN (SELECT DISTINCT order_id, line_id, qty FROM main.lines) i "
            f"ON {_ON} AND i.line_id - CAST(i.qty AS INT) = 1",
            "blocks",
        ),
        (
            "JOIN (SELECT DISTINCT order_id, line_id, qty FROM main.lines) i "
            f"ON {_ON} AND i.line_id - 1 = 1",
            "passes",
        ),
        # DuckDB compares with '1.9' as with 2.
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n <= '1.9'", "blocks"),
        (f"JOIN {_NUMBERED} i ON {_ON} AND i.n = (SELECT 1)", "passes"),
        (
            f"JOIN {_NUMBERED} i ON {_ON} "
            "AND i.n = (SELECT MIN(product_id) FROM products)",
            "passes",
        ),
        (
            f"JOIN {_NUMBERED} i ON {_ON} "
            "AND i.n IN (SELECT product_id FROM products)",
            "blocks",
        ),
        # Two orders under one key, and one order by two spellings of it.
        (
            "JOIN (SELECT order_id FROM main.orders WHERE order_id < 2 UNION ALL "
            "SELECT order_id - 1 FROM main.orders WHERE order_id >= 2) i "
            f"ON {_ON}",
            "warns",
        ),
        (
            f"JOIN ({_TWICE.format(' WHERE order_id = 1')} WHERE order_id = 1.0) i "
            f"ON {_ON}",
            "warns",
        ),
        (
            _union(
                "SELECT order_id, 'a' AS s FROM main.orders WHERE order_id = '1'",
                "SELECT order_id, 'b' FROM main.orders WHERE order_id = '01'",
            ),
            "warns",
        ),
    ],
)
def test_what_a_join_to_a_relation_repeats(
    shop: tuple[Any, OBQCValidator], join: str, verdict: str
) -> None:
    repeats, said = _judge(shop, join)
    assert said == verdict, join
    assert repeats is (verdict != "passes"), join


@pytest.mark.parametrize(
    "condition",
    ["i.order_id = o.order_id::FLOAT", "o.order_id + 0::FLOAT = i.order_id"],
)
def test_a_key_compared_with_a_rounded_measure_side_warns(
    shop: tuple[Any, OBQCValidator], condition: str
) -> None:
    relation = "SELECT order_id FROM main.lines GROUP BY order_id"
    _, said = _judge(shop, f"JOIN ({relation}) i ON {condition}")
    assert said == "warns"


@pytest.mark.parametrize("kind", ["RIGHT", "LEFT"])
def test_an_anti_join_repeats_nothing_from_either_side(
    shop: tuple[Any, OBQCValidator], kind: str
) -> None:
    _, validator = shop
    twice = f"({_TWICE.format('')}) i"
    sides = [twice, "main.orders o"] if kind == "RIGHT" else ["main.orders o", twice]
    joined = f"SELECT SUM(o.total) FROM {sides[0]} {kind} JOIN {sides[1]} ON {_ON}"
    assert not validator.validate(joined, "duckdb").is_valid
    unmatched = f"{joined} WHERE i.order_id IS NULL"
    result = validator.validate(unmatched, "duckdb")
    assert result.is_valid and not result.fan_trap_findings


@pytest.mark.parametrize(
    ("value", "warns"),
    [
        ("w.weight", True),
        ("ROUND(w.weight)", True),
        ("GREATEST(w.weight, 1)", True),
        ("(SELECT w.weight)", True),
        ("CASE WHEN w.amount > 1 THEN w.scale_id ELSE w.weight END", True),
        ("CASE WHEN w.weight > 1 THEN w.scale_id ELSE w.amount END", False),
        ("ROUND(w.scale_id)", False),
        ("CAST(w.scale_id AS DOUBLE)", False),
    ],
)
def test_a_key_compared_with_what_holds_a_float_warns(
    shop: tuple[Any, OBQCValidator], value: str, warns: bool
) -> None:
    """16777216 and 16777217 are one FLOAT."""
    _, validator = shop
    sql = (
        "SELECT SUM(w.amount) FROM scales w JOIN (SELECT scale_id FROM loads "
        f"GROUP BY scale_id) i ON i.scale_id = {value}"
    )
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and bool(result.fan_trap_findings) is warns, sql


@pytest.mark.parametrize(
    "key",
    [
        "(SELECT o.order_id)",
        "(SELECT MAX(y.order_id) FROM main.orders y WHERE y.order_id = o.order_id)",
    ],
)
@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        ("l.order_id, l.product_id FROM {} GROUP BY 1, 2", "blocks"),
        ("l.order_id, l.product_id FROM {}", "blocks"),
        ("l.order_id, SUM(l.qty) AS q FROM {} GROUP BY 1", "passes"),
    ],
)
def test_a_relation_of_joins_is_judged_beside_a_scalar_subquery(
    shop: tuple[Any, OBQCValidator], key: str, outputs: str, verdict: str
) -> None:
    joined = "main.lines l JOIN main.orders b ON b.order_id = l.order_id"
    relation = f"SELECT {outputs.format(joined)}"
    repeats, said = _judge(shop, f"JOIN ({relation}) i ON i.order_id = {key}")
    assert said == verdict and repeats is (verdict == "blocks")


_OF_ORDER = "FROM main.lines z WHERE z.order_id = o.order_id"


@pytest.mark.parametrize("outputs", ["", "DISTINCT "])
@pytest.mark.parametrize(
    "test",
    [
        "i.qty = 1",
        "i.qty = (SELECT 1)",
        "i.qty = (SELECT MIN(product_id) FROM main.products)",
        "i.qty <= (SELECT 2)",
        f"i.line_id >= (SELECT MIN(z.line_id) {_OF_ORDER})",
        f"i.line_id <> (SELECT MIN(z.line_id) {_OF_ORDER} AND o.total > 0)",
        "i.line_id IN (SELECT line_id FROM main.lines)",
        "EXISTS (SELECT 1 FROM main.lines l WHERE l.line_id = i.line_id)",
        # The subquery's l is not the relation's.
        "i.line_id = (SELECT MAX(l.line_id) FROM main.lines l "
        "WHERE l.line_id = i.line_id)",
        "EXISTS (SELECT 1 FROM (SELECT l.line_id FROM main.lines l) l "
        "WHERE l.line_id = i.line_id)",
    ],
)
def test_a_subquery_in_a_condition_hides_no_relation_of_joins(
    shop: tuple[Any, OBQCValidator], outputs: str, test: str
) -> None:
    relation = (
        f"SELECT {outputs}l.order_id, l.line_id, l.qty FROM main.lines l "
        "JOIN main.orders b ON b.order_id = l.order_id"
    )
    join = f"JOIN ({relation}) i ON {_ON} AND {test}"
    assert _judge(shop, join) == (True, "blocks")


@pytest.mark.parametrize(
    ("one", "other", "repeats"),
    [
        ("status = 's'", "status <> 'S'", True),
        ("status = 's'", "status <> ' s '", True),
        ("status = 's'", "status <> 's'", False),
        ("status = 's'", "status = 't'", False),
    ],
)
def test_a_union_split_by_a_text_is_split_by_it_as_written(
    shop: tuple[Any, OBQCValidator], one: str, other: str, repeats: bool
) -> None:
    """Whether a database ignores case or not."""
    sides = [f"SELECT order_id FROM main.orders WHERE {t}" for t in (one, other)]
    repeated, said = _judge(shop, _union(*sides, " ALL"))
    assert repeated is repeats and (said == "passes") is not repeats


@pytest.mark.parametrize(
    ("one", "other", "repeats"),
    [
        ("width < 16777218", "width >= 16777217", True),
        ("width <= 16777217", "width > 16777216", True),
        ("width < 16777217", "width >= 16777217", False),
        ("width < 5", "width >= 5", False),
    ],
)
def test_a_union_split_by_a_double_is_split_as_a_double(
    shop: tuple[Any, OBQCValidator], one: str, other: str, repeats: bool
) -> None:
    connection, validator = shop
    sides = [f"SELECT scale_id FROM main.scales WHERE {t}" for t in (one, other)]
    union = " UNION ALL ".join(sides)
    joined = f"FROM scales w JOIN ({union}) i ON i.scale_id = w.scale_id"
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(w.amount) {joined}", "duckdb")
    clean = result.is_valid and not result.fan_trap_findings
    assert (rows > 1) is repeats and clean is not repeats


@pytest.mark.parametrize(
    ("key", "value", "repeats"),
    [
        ("account_id", "a.account_id", False),
        ("account_id", "a.account_id + 0", False),
        ("account_id", "a.account_id / 1", True),
        ("account_id", "a.account_id::DOUBLE", True),
        ("CAST(account_id AS BIGINT)", "a.account_id::DOUBLE", True),
        ("account_id + 0", "a.account_id / 1", True),
        ("MAX(account_id)", "a.account_id / 1", True),
    ],
)
def test_a_long_key_compared_with_a_double_warns(
    shop: tuple[Any, OBQCValidator], key: str, value: str, repeats: bool
) -> None:
    """2^53 and 2^53 + 1 are one DOUBLE."""
    connection, validator = shop
    joined = (
        f"FROM accounts a JOIN (SELECT {key} AS k FROM entries GROUP BY "
        f"{'account_id' if 'MAX' in key else 1}) i ON i.k = {value}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(a.funds) {joined}", "duckdb")
    clean = result.is_valid and not result.fan_trap_findings
    assert (rows > 2) is repeats and clean is not repeats


@pytest.mark.parametrize("kind", ["JOIN", "LEFT JOIN"])
@pytest.mark.parametrize("output", ["", ", MAX(p.label)", ", MAX(j.line_id)"])
def test_what_a_left_join_compares_narrows_no_relation_before_it(
    shop: tuple[Any, OBQCValidator], kind: str, output: str
) -> None:
    """One line per order has its customer's number: the others stay as well."""
    connection, validator = shop
    relation = (
        "(SELECT l.order_id, l.line_id FROM main.lines l "
        "JOIN main.orders b ON b.order_id = l.order_id)"
    )
    second = f"{relation} j" if "j." in output else "products p"
    key = "j.line_id" if "j." in output else "p.product_id"
    for shown in {output, ""}:
        joined = (
            f"FROM orders o {kind} {relation} i ON {_ON} LEFT JOIN {second} "
            f"ON {key} = i.line_id AND {key} = o.customer_id"
        )
        rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
        assert rows == 4
        sql = f"SELECT SUM(o.total){shown} {joined}"
        assert not validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize("also", ["", " AND o.total > 0 AND o.customer_id > 0"])
@pytest.mark.parametrize("where", ["", " WHERE l.qty > 0"])
def test_a_scalar_subquery_that_picks_one_row_of_a_relation_passes(
    shop: tuple[Any, OBQCValidator], where: str, also: str
) -> None:
    """The last line of each order, read through a relation of joins."""
    relation = (
        "SELECT l.order_id, l.line_id FROM main.lines l "
        f"JOIN main.orders b ON b.order_id = l.order_id{where}"
    )
    last = f"SELECT MAX(z.line_id) {_OF_ORDER}{also}"
    join = f"JOIN ({relation}) i ON {_ON} AND i.line_id = ({last})"
    assert _judge(shop, join) == (False, "passes")


@pytest.mark.parametrize(
    ("key", "value", "repeats"),
    [
        ("CAST(i.price AS DECIMAL(12,1))", "CAST(p.price AS DECIMAL(12,1))", True),
        ("CAST(i.price AS DECIMAL(9))", "CAST(p.price AS DECIMAL(9))", True),
        ("CAST(i.price AS INT)", "CAST(p.price AS INT)", True),
        ("CAST(i.price AS VARCHAR)", "CAST(p.price AS DECIMAL(12,1))", True),
        ("CAST(i.price AS DECIMAL(12,2))", "p.price", False),
        ("CAST(i.price AS DECIMAL(12,3))", "p.price", False),
        ("CAST(i.price AS DECIMAL)", "p.price", False),
        ("CAST(i.price AS VARCHAR)", "p.price", False),
    ],
)
def test_a_decimal_cast_to_fewer_places_is_rounded(
    shop: tuple[Any, OBQCValidator], key: str, value: str, repeats: bool
) -> None:
    """1.01 and 1.02 are both 1.0."""
    connection, validator = shop
    joined = (
        "FROM prices p JOIN (SELECT price FROM sales GROUP BY price) i "
        f"ON {key} = {value}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(p.amount) {joined}", "duckdb")
    clean = result.is_valid and not result.fan_trap_findings
    assert (rows > 2) is repeats and clean is not repeats


@pytest.mark.parametrize(
    ("more", "said"), [("0.00000001", "warns"), ("1", "passes"), ("1.0", "passes")]
)
def test_only_a_whole_number_is_exact_as_a_double(
    shop: tuple[Any, OBQCValidator], more: str, said: str
) -> None:
    """1000000000 and 1000000000.00000001 are one DOUBLE."""
    value = f"CASE WHEN line_id = 1 THEN 1000000000 ELSE 1000000000 + {more} END"
    join = (
        f"JOIN (SELECT {value} AS k FROM main.lines GROUP BY 1) i "
        "ON i.k = CAST(o.order_id + 999999999 AS DOUBLE)"
    )
    assert _judge(shop, join) == (said == "warns", said)


@pytest.mark.parametrize(
    "tested",
    [
        "SEMI JOIN customers x ON x.customer_id = o.customer_id",
        "SEMI JOIN customers x USING (customer_id)",
        "SEMI JOIN customers X ON X.customer_id = o.customer_id AND EXISTS "
        "(SELECT 1 FROM products p WHERE p.product_id = x.customer_id)",
        "ANTI JOIN customers x ON x.customer_id = o.customer_id + 9",
    ],
)
@pytest.mark.parametrize("last", [False, True])
def test_a_name_a_semi_or_anti_join_used_may_be_used_again(
    shop: tuple[Any, OBQCValidator], tested: str, last: bool
) -> None:
    connection, validator = shop
    for relation, repeats in (
        ("SELECT order_id FROM main.lines", True),
        ("SELECT order_id FROM main.lines GROUP BY order_id", False),
    ):
        joins = [tested, "JOIN lines x ON x.order_id = o.order_id"]
        joined = " ".join(reversed(joins) if last else joins)
        with_ = f"WITH lines AS ({relation}) SELECT"
        rows = connection.execute(
            f"{with_} COUNT(*) FROM orders o {joined}"
        ).fetchone()[0]
        sql = f"{with_} SUM(o.total) FROM orders o {joined}"
        assert (rows > 2) is repeats, sql
        assert validator.validate(sql, "duckdb").is_valid is not repeats, sql


@pytest.mark.parametrize(
    ("rest", "said"),
    [
        ("WHERE p.product_id IS NOT NULL", "passes"),
        ("WHERE p.label = 'p' AND o.total > 0", "passes"),
        ("JOIN customers c ON c.customer_id = p.product_id", "passes"),
        (
            "LEFT JOIN customers c ON c.customer_id = p.product_id "
            "WHERE c.name IS NOT NULL",
            "passes",
        ),
        ("WHERE p.product_id > 0 OR o.total > 0", "blocks"),
        ("WHERE COALESCE(p.product_id, 1) = 1", "blocks"),
        ("WHERE p.label IS DISTINCT FROM 'p'", "blocks"),
    ],
)
def test_a_left_join_the_query_requires_is_an_inner_one(
    shop: tuple[Any, OBQCValidator], rest: str, said: str
) -> None:
    join = (
        "LEFT JOIN (SELECT l.order_id, l.line_id FROM main.lines l "
        f"JOIN main.orders b ON b.order_id = l.order_id) i ON {_ON} "
        "LEFT JOIN products p ON p.product_id = i.line_id "
        f"AND p.product_id = o.customer_id {rest}"
    )
    assert _judge(shop, join) == (said == "blocks", said)


@pytest.mark.parametrize(
    ("test", "said"),
    [
        ("i.n <> ALL ((SELECT 8))", "blocks"),
        ("i.n = ANY (SELECT product_id FROM products)", "blocks"),
        ("i.n = SOME ((SELECT product_id FROM products))", "blocks"),
        ("i.n = ALL (SELECT 1 WHERE FALSE)", "blocks"),
        ("i.n = ALL ((SELECT 1))", "passes"),
        ("i.n = ANY (SELECT MAX(product_id) FROM products)", "passes"),
        ("i.n <= ANY ((SELECT 1))", "passes"),
    ],
)
def test_any_and_all_compare_with_each_value_of_a_query(
    shop: tuple[Any, OBQCValidator], test: str, said: str
) -> None:
    join = f"JOIN {_NUMBERED} i ON {_ON} AND {test}"
    assert _judge(shop, join) == (said == "blocks", said)


def test_a_quantified_comparison_keeps_its_query(
    shop: tuple[Any, OBQCValidator],
) -> None:
    """One line per order, whatever it is compared with."""
    relation = "SELECT order_id, MAX(line_id) AS n FROM main.lines GROUP BY 1"
    for test in ("i.n <> ALL ((SELECT 8))", "i.n <> ALL (SELECT 8)"):
        join = f"JOIN ({relation}) i ON {_ON} AND {test}"
        assert _judge(shop, join) == (False, "passes")


@pytest.mark.parametrize(
    ("table", "facts", "key", "cast", "repeats"),
    [
        ("ticks", "reads", "tick", "CAST({} AS TIMESTAMP)", True),
        ("ticks", "reads", "tick", "CAST({} AS TIMESTAMP_NS)", False),
        ("ticks", "reads", "tick", "{}", False),
        # Two hours of the night the clock is set back are one without a zone.
        ("hours", "shifts", "hour", "CAST({} AS TIMESTAMP)", True),
        ("hours", "shifts", "hour", "CAST({} AS TIMESTAMPTZ)", False),
        # Each too large: NULL, as the other is.
        ("prices", "sales", "price", "TRY_CAST({} * 0 + 300 AS TINYINT)", None),
        ("prices", "sales", "price", "TRY_CAST({} AS DECIMAL(2,2))", True),
        ("prices", "sales", "price", "TRY_CAST({} AS DECIMAL(12,2))", False),
        # A sum may have a digit more than what it is of.
        (
            "prices",
            "sales",
            "price",
            "TRY_CAST({} + 9999999999 AS DECIMAL(12,2))",
            True,
        ),
        ("prices", "sales", "price", "TRY_CAST({} + 1 AS DECIMAL(20,4))", False),
        # The calendar of Samoa has no 30 December 2011.
        ("days", "visits", "day", "CAST({} AS TIMESTAMPTZ)", None),
    ],
)
def test_a_cast_that_keeps_no_two_keys_apart_warns(
    shop: tuple[Any, OBQCValidator],
    table: str,
    facts: str,
    key: str,
    cast: str,
    repeats: bool | None,
) -> None:
    connection, validator = shop
    zone = "Pacific/Apia" if key == "day" else "Europe/Berlin"
    connection.execute(f"SET TimeZone = '{zone}'")
    joined = (
        f"FROM {table} t JOIN (SELECT {key} FROM {facts} GROUP BY {key}) i "
        f"ON {cast.format('i.' + key)} IS NOT DISTINCT FROM {cast.format('t.' + key)}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(t.amount) {joined}", "duckdb")
    clean = result.is_valid and not result.fan_trap_findings
    assert (rows > 2) is (repeats is not False) and clean is (repeats is False)


@pytest.mark.parametrize(
    ("test", "said"),
    [
        ("i.n <= ANY ([1, 2]) AND i.n >= ANY ([1, 2])", "blocks"),
        ("i.n = ALL (((SELECT 1) LIMIT 0))", "blocks"),
        ("i.n = ALL ((SELECT 1) LIMIT 0)", "blocks"),
        ("i.n = ALL (SELECT UNNEST([]::INT[]) LIMIT 1)", "blocks"),
        ("i.n = ALL (((SELECT 1) LIMIT 1))", "passes"),
        ("i.n = ANY ((SELECT 1) ORDER BY 1)", "passes"),
        (
            "i.n = (SELECT product_id FROM products p ORDER BY product_id LIMIT 1)",
            "passes",
        ),
        ("i.n = (SELECT product_id AS z FROM products ORDER BY z LIMIT 1)", "passes"),
    ],
)
@pytest.mark.parametrize(
    "relation",
    [
        _NUMBERED,
        "(SELECT l.order_id, l.line_id AS n FROM main.lines l "
        "JOIN main.orders b ON b.order_id = l.order_id)",
    ],
)
def test_a_subquery_in_parentheses_keeps_its_clauses(
    shop: tuple[Any, OBQCValidator], relation: str, test: str, said: str
) -> None:
    join = f"JOIN {relation} i ON {_ON} AND {test}"
    assert _judge(shop, join) == (said == "blocks", said)


def test_an_ordered_list_of_values_keeps_its_query(
    shop: tuple[Any, OBQCValidator],
) -> None:
    relation = "SELECT order_id, MAX(line_id) AS n FROM main.lines GROUP BY 1"
    for listed in ("(SELECT 8) ORDER BY 1", "((SELECT 8) ORDER BY 1)"):
        join = f"JOIN ({relation}) i ON {_ON} AND i.n <> ALL ({listed})"
        assert _judge(shop, join) == (False, "passes")


@pytest.mark.parametrize(
    ("relation", "test", "said"),
    [
        (_NUMBERED, "x.customer_id = o.customer_id AND x.n = 1", "passes"),
        (_NUMBERED, "x.customer_id = o.customer_id", "blocks"),
        (_NUMBERED, "x.customer_id = o.customer_id AND x.n > 0", "blocks"),
        ("(SELECT *, line_id AS n FROM main.lines)", "x.line_id = 1", "passes"),
    ],
)
def test_what_a_semi_join_asks_of_the_rows_before_it_holds(
    shop: tuple[Any, OBQCValidator], relation: str, test: str, said: str
) -> None:
    """A name used twice reads the one relation that has the column."""
    join = (
        f"JOIN {relation} x ON x.order_id = o.order_id "
        f"SEMI JOIN main.customers x ON {test}"
    )
    assert _judge(shop, join) == (said == "blocks", said)


@pytest.mark.parametrize(
    ("where", "said"),
    [
        ("p.product_id IN (SELECT product_id FROM products)", "passes"),
        ("p.product_id = (SELECT 1)", "passes"),
        ("p.product_id >= (SELECT MIN(p.product_id) FROM products p)", "passes"),
        ("p.product_id NOT IN (SELECT line_id FROM lines WHERE FALSE)", "blocks"),
        ("EXISTS (SELECT 1 FROM products p WHERE p.product_id = 1)", "blocks"),
    ],
)
def test_a_left_join_may_be_required_by_a_subquery(
    shop: tuple[Any, OBQCValidator], where: str, said: str
) -> None:
    join = (
        "LEFT JOIN (SELECT l.order_id, l.line_id FROM main.lines l "
        f"JOIN main.orders b ON b.order_id = l.order_id) i ON {_ON} "
        "LEFT JOIN products p ON p.product_id = i.line_id "
        f"AND p.product_id = o.customer_id WHERE {where}"
    )
    assert _judge(shop, join) == (said == "blocks", said)


@pytest.mark.parametrize("projected", ["k", "k + INTERVAL 0 HOUR", "MAX(k)"])
@pytest.mark.parametrize(
    ("test", "said"),
    [
        ("i.k = CAST(o.k AS TIMESTAMPTZ)", "warns"),
        ("i.k = CAST(o.k AS TIMESTAMPTZ) + INTERVAL 0 HOUR", "warns"),
        ("i.k = o.k", "passes"),
        ("i.k = date_trunc('minute', o.k)", "passes"),
    ],
)
def test_a_time_worked_out_keeps_its_zone(
    shop: tuple[Any, OBQCValidator], projected: str, test: str, said: str
) -> None:
    """An hour the clock skips is read as the next, where only one has a zone."""
    connection, validator = shop
    connection.execute("SET TimeZone = 'Europe/Berlin'")
    key = "CAST('2024-03-31' AS TIMESTAMP) + INTERVAL 1 MINUTE * (90 + 60 * {})"
    orders = f"(SELECT *, {key.format('order_id')} AS k FROM main.orders) o"
    lines = f"(SELECT {key.format('order_id')} AS k FROM main.lines)"
    joined = (
        f"FROM {orders} JOIN (SELECT {projected} AS k FROM {lines} z "
        f"GROUP BY {'z.k' if 'MAX' in projected else 1}) i "
        f"ON {test}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(o.total) {joined}", "duckdb")
    assert (rows > 2) is (said == "warns"), rows
    assert result.is_valid and bool(result.fan_trap_findings) is (said == "warns")


@pytest.mark.parametrize(
    ("test", "repeats"),
    [
        ("i.k = {}", True),
        ("i.k <= {} AND i.k >= {}", True),
        ("{} >= i.k AND {} <= i.k", True),
        ("i.k BETWEEN {} AND {}", True),
    ],
)
def test_a_range_of_one_rounded_value_may_hold_two_keys(
    shop: tuple[Any, OBQCValidator], test: str, repeats: bool
) -> None:
    join = (
        "JOIN (SELECT order_id, line_id + 16777215 AS k FROM main.lines "
        f"GROUP BY 1, 2) i ON {_ON} AND "
        + test.replace("{}", "CAST(o.order_id + 16777215 AS FLOAT)")
    )
    repeated, said = _judge(shop, join)
    assert repeated is repeats and said != "passes"


@pytest.mark.parametrize(
    ("first", "other", "said"),
    [
        ("orders o LEFT JOIN customers c", "o.order_id", "passes"),
        ("orders o LEFT JOIN customers c", "1", "passes"),
        (
            "orders o LEFT JOIN customers c",
            "TRY_CAST(o.order_id + 299 AS TINYINT)",
            "warns",
        ),
        ("customers c LEFT JOIN orders o", "o.order_id", "warns"),
        ("orders o RIGHT JOIN customers c", "o.order_id", "warns"),
    ],
)
def test_a_failed_cast_equals_only_what_may_be_null(
    shop: tuple[Any, OBQCValidator], first: str, other: str, said: str
) -> None:
    _, validator = shop
    sql = (
        f"SELECT SUM(o.total) FROM {first} ON c.customer_id = o.customer_id "
        "JOIN (SELECT order_id FROM lines GROUP BY 1) i "
        f"ON TRY_CAST(i.order_id AS TINYINT) IS NOT DISTINCT FROM {other}"
    )
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and bool(result.fan_trap_findings) is (said == "warns")


@pytest.mark.parametrize(
    "tested",
    [
        "SEMI JOIN products q ON q.product_id = p.product_id",
        "SEMI JOIN products q USING (product_id)",
    ],
)
def test_a_left_join_may_be_required_by_a_semi_join(
    shop: tuple[Any, OBQCValidator], tested: str
) -> None:
    join = (
        "LEFT JOIN (SELECT l.order_id, l.line_id FROM main.lines l "
        f"JOIN main.orders b ON b.order_id = l.order_id) i ON {_ON} "
        "LEFT JOIN products p ON p.product_id = i.line_id "
        f"AND p.product_id = o.customer_id {tested}"
    )
    assert _judge(shop, join) == (False, "passes")


@pytest.mark.parametrize(
    ("value", "said"),
    [
        # Of the type of the first, whatever that of the second.
        ("CAST(NULLIF({}, now()) AS TIMESTAMPTZ)", "warns"),
        ("NULLIF(CAST({} AS TIMESTAMPTZ), TIMESTAMP '2020-01-01')", "warns"),
        ("NULLIF({}, TIMESTAMPTZ '2020-01-01')", "passes"),
    ],
)
def test_nullif_is_of_the_type_of_its_first(
    shop: tuple[Any, OBQCValidator], value: str, said: str
) -> None:
    connection, validator = shop
    connection.execute("SET TimeZone = 'Europe/Berlin'")
    key = "CAST('2024-03-31' AS TIMESTAMP) + INTERVAL 1 MINUTE * (90 + 60 * {})"
    joined = (
        f"FROM (SELECT *, {key.format('order_id')} AS k FROM main.orders) o "
        f"JOIN (SELECT {key.format('order_id')} AS k FROM main.lines GROUP BY 1) i "
        f"ON i.k = {value.format('o.k')}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(o.total) {joined}", "duckdb")
    assert (rows > 2) is (said == "warns"), rows
    assert result.is_valid and bool(result.fan_trap_findings) is (said == "warns")


@pytest.mark.parametrize("quantifier", ["ANY", "SOME"])
@pytest.mark.parametrize("kind", ["FLOAT", "BIGINT"])
def test_a_range_of_any_of_one_value_may_be_rounded(
    shop: tuple[Any, OBQCValidator], quantifier: str, kind: str
) -> None:
    one = f"{quantifier} (SELECT CAST(o.order_id + 16777215 AS {kind}))"
    join = (
        "JOIN (SELECT order_id, line_id + 16777215 AS k FROM main.lines "
        f"GROUP BY 1, 2) i ON {_ON} AND i.k <= {one} AND i.k >= {one}"
    )
    repeated, said = _judge(shop, join)
    assert repeated is (kind == "FLOAT")
    assert (said == "passes") is (kind != "FLOAT")


@pytest.mark.parametrize("added", ["{} + 1", "1 + {}", "{} - 1", "NULLIF({}, 5) + 1"])
@pytest.mark.parametrize("kind", ["FLOAT", "DOUBLE", "DECIMAL(38,20)"])
def test_a_number_added_to_a_float_may_make_one_of_two(
    shop: tuple[Any, OBQCValidator], added: str, kind: str
) -> None:
    connection, validator = shop
    key = f"CAST({{}} * 1e-18 AS {kind})"
    joined = (
        f"FROM (SELECT *, {key.format('order_id')} AS k FROM main.orders) o "
        f"JOIN (SELECT DISTINCT {key.format('order_id')} AS k FROM main.lines) i "
        f"ON {added.format('i.k')} = {added.format('o.k')}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(o.total) {joined}", "duckdb")
    assert (rows > 2) is (kind != "DECIMAL(38,20)"), rows
    if rows > 2:
        assert result.fan_trap_findings


@pytest.mark.parametrize(
    ("query", "said"),
    [
        ("SELECT UNNEST([1, 2]) LIMIT 1", "passes"),
        ("SELECT UNNEST([1, 2]::BIGINT[]) + 0 LIMIT 1", "passes"),
        ("SELECT UNNEST(range(1, 5, 2)) LIMIT 1", "passes"),
        ("SELECT (SELECT UNNEST([1, 2]) LIMIT 1)", "passes"),
        ("SELECT (SELECT UNNEST([]::INT[]))", "passes"),
        ("SELECT UNNEST(range(1, 1)) LIMIT 1", "blocks"),
        ("SELECT UNNEST(NULL::INT[]) LIMIT 1", "blocks"),
        ("SELECT UNNEST(ARRAY(SELECT 1 WHERE FALSE)) LIMIT 1", "blocks"),
        ("SELECT UNNEST([x FOR x IN [1] IF x > 9]) LIMIT 1", "blocks"),
        ("SELECT UNNEST([1]) LIMIT 1 OFFSET 1", "blocks"),
        # A list that is not of the size asked for is NULL.
        ("SELECT UNNEST(TRY_CAST([1] AS INT[2])) LIMIT 1", "blocks"),
        ("SELECT UNNEST(TRY_CAST([1, 2] AS INT[2])) LIMIT 1", "passes"),
        ("SELECT UNNEST(TRY_CAST([1] AS INT[])) LIMIT 1", "passes"),
        ("SELECT UNNEST(ARRAY((SELECT 1) LIMIT 0)) LIMIT 1", "blocks"),
        ("SELECT UNNEST(ARRAY(((SELECT 1) OFFSET 1))) LIMIT 1", "blocks"),
        ("SELECT UNNEST(ARRAY(VALUES (1), (2))) LIMIT 1", "passes"),
        ("SELECT UNNEST(ARRAY((SELECT 1) LIMIT 1)) LIMIT 1", "passes"),
        ("SELECT UNNEST(ARRAY(SELECT 1 UNION SELECT 2)) LIMIT 1", "passes"),
        ("SELECT UNNEST(ARRAY(SELECT 1 EXCEPT SELECT 1)) LIMIT 1", "blocks"),
        ("SELECT UNNEST(ARRAY(SELECT UNNEST([]::INT[]))) LIMIT 1", "blocks"),
        ("SELECT UNNEST(ARRAY(SELECT MAX(qty) FROM lines)) LIMIT 1", "passes"),
        ("SELECT UNNEST(TRY_CAST(range(1, 34) AS BIGINT[])) LIMIT 1", "passes"),
        ("SELECT UNNEST(TRY_CAST(range(1, 34) AS BIGINT[33])) LIMIT 1", "passes"),
        ("SELECT UNNEST(TRY_CAST(range(1, 34) AS BIGINT[34])) LIMIT 1", "blocks"),
        ("SELECT UNNEST(range(1, 0, -1)) LIMIT 1", "passes"),
        ("SELECT UNNEST(generate_series(1, 1, -1)) LIMIT 1", "passes"),
        ("SELECT UNNEST(range(1, 1, -1)) LIMIT 1", "blocks"),
        ("SELECT UNNEST(range(0, 1, -1)) LIMIT 1", "blocks"),
    ],
)
def test_a_list_written_to_hold_a_value_makes_a_row(
    shop: tuple[Any, OBQCValidator], query: str, said: str
) -> None:
    join = f"JOIN {_NUMBERED} i ON {_ON} AND i.n = ALL ({query})"
    repeated, found = _judge(shop, join)
    assert found == said and not (repeated and said == "passes")


def test_the_time_it_is_is_no_aggregate(shop: tuple[Any, OBQCValidator]) -> None:
    join = f"JOIN (SELECT order_id, now() AS read FROM main.lines) i ON {_ON}"
    assert _judge(shop, join) == (True, "blocks")


@pytest.mark.parametrize("other", ["0", "0.5", "0e0"])
def test_a_coalesce_with_a_double_is_one(
    shop: tuple[Any, OBQCValidator], other: str
) -> None:
    """Of the type of both: 2^53 and 2^53 + 1 are one DOUBLE."""
    join = (
        "JOIN (SELECT order_id, event_id FROM main.events GROUP BY 1, 2) i "
        f"ON {_ON} AND COALESCE(i.event_id, {other}) = 9007199254740992"
    )
    repeated, said = _judge(shop, join)
    assert repeated is (other == "0e0") and (said == "passes") is not repeated


@pytest.mark.parametrize("text", ["CAST({} AS VARCHAR)", "{} || ''"])
@pytest.mark.parametrize(
    ("other", "repeats"),
    [("CAST(o.k AS FLOAT)", True), ("CAST(o.k AS VARCHAR)", False)],
)
def test_a_double_written_as_a_text_is_rounded_beside_a_float(
    shop: tuple[Any, OBQCValidator], text: str, other: str, repeats: bool
) -> None:
    connection, validator = shop
    key = "CAST(1 AS DOUBLE) + {} * 1e-15"
    lines = f"(SELECT {key.format('order_id')} AS k FROM main.lines)"
    joined = (
        f"FROM (SELECT *, {key.format('order_id')} AS k FROM main.orders) o "
        f"JOIN (SELECT {text.format('z.k')} AS k FROM {lines} z GROUP BY 1) i "
        f"ON i.k = {other}"
    )
    rows = connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0]
    result = validator.validate(f"SELECT SUM(o.total) {joined}", "duckdb")
    assert (rows > 2) is repeats and bool(result.fan_trap_findings) is repeats


def test_the_text_of_a_double_read_as_a_float_is_rounded(
    shop: tuple[Any, OBQCValidator],
) -> None:
    connection, validator = shop
    key = "CAST(1 AS DOUBLE) + {} * 1e-15"
    joined = (
        f"FROM (SELECT *, {key.format('order_id')} AS k FROM main.orders) o "
        f"JOIN (SELECT {key.format('order_id')} AS k FROM main.lines GROUP BY 1) i "
        "ON CAST(i.k AS VARCHAR) = CAST(o.k AS FLOAT)"
    )
    assert connection.execute(f"SELECT COUNT(*) {joined}").fetchone()[0] > 2
    result = validator.validate(f"SELECT SUM(o.total) {joined}", "duckdb")
    assert result.fan_trap_findings


@pytest.mark.parametrize(
    ("tags", "test", "said"),
    [
        (("S", "s"), "i.tag = o.status COLLATE NOCASE", "warns"),
        (("S", "s"), "i.tag = LOWER(o.status COLLATE NOCASE)", "warns"),
        (("S", "s"), "i.tag = (SELECT o.status COLLATE NOCASE)", "warns"),
        (("S", "s"), 'i.tag = o.status COLLATE "C"', "passes"),
        (("S", "s"), "i.tag = LOWER(o.status)", "passes"),
        # Read as what it is compared with.
        (("true", "1"), "i.tag = TRUE", "warns"),
        (("1 month", "30 days"), "i.tag = INTERVAL 1 MONTH", "warns"),
        ((_UUID, _UUID.upper()), f"i.tag = CAST('{_UUID}' AS UUID)", "warns"),
        (("1", "01"), "i.tag = LENGTH(o.status)", "warns"),
        (("1", "01"), "i.tag = MONTH(DATE '2024-01-01')", "warns"),
        (("1", "01"), "i.tag = EXTRACT(month FROM DATE '2024-01-01')", "warns"),
        (("1", "01"), "i.tag = (SELECT COUNT(*) FROM products LIMIT 1) - 1", "warns"),
        (("1", "01"), "i.tag = CAST(LENGTH(o.status) AS VARCHAR)", "passes"),
    ],
)
def test_a_text_read_as_another_type_or_case_may_be_one_of_two(
    shop: tuple[Any, OBQCValidator], tags: tuple[str, str], test: str, said: str
) -> None:
    tag = f"CASE WHEN line_id = 1 THEN '{tags[0]}' ELSE '{tags[1]}' END"
    join = (
        f"JOIN (SELECT order_id, {tag} AS tag FROM main.lines GROUP BY 1, 2) i "
        f"ON {_ON} AND {test}"
    )
    assert _judge(shop, join) == (said == "warns", said)


_DISTINCT_LINES = "WITH i AS (SELECT DISTINCT order_id, product_id FROM main.lines) "
_DISTINCT_EVENTS = "WITH i AS (SELECT DISTINCT order_id, event_id FROM main.events) "
_TO_ORDERS = f"FROM main.orders o JOIN i ON {_ON}"


def _verdict(validator: OBQCValidator, sql: str, dialect: str = "duckdb") -> str:
    result = validator.validate(sql, dialect)
    if not result.is_valid:
        assert result.fan_trap_blocking, [issue.message for issue in result.issues]
        return "blocks"
    return "warns" if result.fan_trap_findings else "passes"


@pytest.mark.parametrize("name", ["orders", "o_"])
@pytest.mark.parametrize(
    "measure",
    [
        "SELECT * FROM main.orders ORDER BY order_id LIMIT 1",
        "SELECT DISTINCT order_id, total FROM main.orders",
        "SELECT order_id, SUM(total) AS total FROM main.orders GROUP BY order_id",
        "SELECT * FROM main.orders QUALIFY ROW_NUMBER() OVER "
        "(PARTITION BY customer_id ORDER BY order_id) = 1",
    ],
)
@pytest.mark.parametrize(
    ("join", "verdict"),
    [
        ("JOIN main.lines l ON l.order_id = o.order_id", "blocks"),
        ("JOIN main.lines l ON l.order_id = o.order_id AND l.line_id = 1", "passes"),
        (
            "JOIN (SELECT order_id, COUNT(*) AS n FROM main.lines GROUP BY 1) l "
            "ON l.order_id = o.order_id",
            "passes",
        ),
        (
            "JOIN (SELECT DISTINCT order_id, product_id FROM main.lines) l "
            "ON l.order_id = o.order_id",
            "blocks",
        ),
        ("SEMI JOIN main.lines l ON l.order_id = o.order_id", "passes"),
    ],
)
def test_a_relation_measured_is_repeated_by_what_is_joined_to_it(
    shop: tuple[Any, OBQCValidator], name: str, measure: str, join: str, verdict: str
) -> None:
    connection, validator = shop
    relation = f"WITH {name} AS ({measure}) SELECT"
    counts = "1, 1, COUNT(o.order_id), COUNT(DISTINCT o.order_id)"
    repeats = _repeats(connection, f"{relation} {counts} FROM {name} o {join}")
    assert repeats == (verdict == "blocks")
    sql = f"{relation} SUM(o.total) FROM {name} o {join}"
    assert _verdict(validator, sql) == verdict


def test_one_relation_measured_by_each_row_it_is_joined_to(
    shop: tuple[Any, OBQCValidator],
) -> None:
    """A rate read once per order repeats nothing; the sum of it does."""
    _, validator = shop
    rate = "WITH c AS (SELECT customer_id, region, MAX(name) AS n FROM main.customers "
    rate += "GROUP BY 1, 2) SELECT {} FROM main.orders o JOIN c "
    rate += "ON c.customer_id = o.customer_id"
    assert _verdict(validator, rate.format("SUM(o.total * c.customer_id)")) == "passes"
    assert _verdict(validator, rate.format("SUM(o.total)")) == "passes"
    assert _verdict(validator, rate.format("SUM(c.customer_id)")) == "blocks"


@pytest.mark.parametrize(
    ("output", "group", "verdict"),
    [
        ("SUM(o.total) OVER ()", "", "blocks"),
        ("SUM(o.total) OVER w", "WINDOW w AS (PARTITION BY o.order_id)", "blocks"),
        ("SUM(o.total) OVER (ORDER BY o.order_id)", "", "blocks"),
        ("COUNT(o.order_id) OVER (PARTITION BY o.order_id)", "", "blocks"),
        ("SUM(o.total) OVER (PARTITION BY i.product_id)", "", "passes"),
        ("SUM(o.total) OVER w", "WINDOW w AS (PARTITION BY i.product_id)", "passes"),
        ("MAX(o.total) OVER ()", "", "passes"),
        ("LAG(o.total) OVER (ORDER BY o.order_id)", "", "passes"),
        # A window runs over the groups.
        ("SUM(o.total) OVER ()", "GROUP BY o.order_id, o.total", "passes"),
        (
            "SUM(o.total) OVER ()",
            "GROUP BY 1.0, o.order_id, o.total, i.product_id",
            "blocks",
        ),
        ("SUM(MAX(o.total)) OVER ()", "GROUP BY o.order_id", "passes"),
        ("SUM(MAX(o.total)) OVER ()", "GROUP BY o.order_id, i.product_id", "blocks"),
        ("SUM(SUM(o.total)) OVER ()", "GROUP BY o.order_id", "blocks"),
        ("SUM(SUM(o.total)) OVER ()", "GROUP BY o.order_id, i.product_id", "blocks"),
        # The sum of the groups' sums is one of every row joined.
        ("SUM(SUM(o.total)) OVER ()", "GROUP BY i.product_id", "blocks"),
        (
            "SUM(SUM(o.total)) OVER (PARTITION BY i.product_id)",
            "GROUP BY i.product_id, o.status",
            "passes",
        ),
        ("RANK() OVER (ORDER BY SUM(o.total))", "GROUP BY o.status", "blocks"),
        ("RANK() OVER (ORDER BY MAX(o.total))", "GROUP BY o.status", "passes"),
    ],
)
def test_windows_count_repeated_rows(
    shop: tuple[Any, OBQCValidator], output: str, group: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_LINES}SELECT {output} {_TO_ORDERS} {group}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize("name", ["lines", "i"])
@pytest.mark.parametrize(
    ("limit", "verdict"),
    [
        ("LIMIT 1 BY order_id, product_id", "blocks"),
        ("LIMIT 1 BY 1, 2", "blocks"),
        ("LIMIT 1 BY product_id", "blocks"),
        ("LIMIT 1 BY line_id", "blocks"),
        ("LIMIT 2 BY order_id", "blocks"),
        ("LIMIT 1 OFFSET 1 BY product_id", "blocks"),
        ("LIMIT 0, 1 BY product_id", "blocks"),
        ("LIMIT 1 BY order_id", "passes"),
        ("LIMIT 1 BY 1", "passes"),
        ("LIMIT 1 OFFSET 1 BY order_id", "passes"),
        ("LIMIT 1", "passes"),
    ],
)
def test_limit_by_leaves_rows_of_each_key(
    shop: tuple[Any, OBQCValidator], name: str, limit: str, verdict: str
) -> None:
    """As ClickHouse returns them: of an order, one line per key left open."""
    _, validator = shop
    sql = (
        f"WITH {name} AS (SELECT order_id, product_id FROM main.lines {limit}) "
        f"SELECT SUM(o.total) FROM main.orders o JOIN {name} i "
        "ON o.order_id = i.order_id"
    )
    assert _verdict(validator, sql, "clickhouse") == verdict


@pytest.mark.parametrize(
    ("key", "verdict"),
    [
        ("i.event_id", "passes"),
        ("i.event_id + 1", "passes"),
        ("TRY_CAST(i.event_id AS INT)", "warns"),
        ("TRY_CAST(i.event_id AS DECIMAL(10, 0))", "warns"),
        ("TRY_CAST(TRY_CAST(i.event_id AS INT) AS BIGINT)", "warns"),
        ("TRY_CAST(i.event_id AS HUGEINT)", "passes"),
        ("TRY_CAST(i.event_id AS VARCHAR)", "passes"),
    ],
)
@pytest.mark.parametrize("form", ["GROUP BY 1", "GROUP BY ALL", "PARTITION BY"])
def test_a_key_whose_cast_may_fail_groups_the_failed(
    shop: tuple[Any, OBQCValidator], key: str, verdict: str, form: str
) -> None:
    connection, validator = shop
    counts = f"{_DISTINCT_EVENTS}SELECT 1, {key}, COUNT(o.order_id), "
    counts += f"COUNT(DISTINCT o.order_id) {_TO_ORDERS} GROUP BY 2"
    assert _repeats(connection, counts) == (verdict != "passes")
    if form == "PARTITION BY":
        sql = f"SELECT SUM(o.total) OVER (PARTITION BY {key}) {_TO_ORDERS}"
    else:
        sql = f"SELECT {key}, SUM(o.total) {_TO_ORDERS} {form}"
    assert _verdict(validator, _DISTINCT_EVENTS + sql) == verdict


@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        ("i.product_id, SUM(o.total)", "passes"),
        ("i.product_id AS p, SUM(o.total), 1 AS one", "passes"),
        ("i.product_id + 1 AS p, SUM(o.total)", "passes"),
        ("o.status, SUM(o.total)", "blocks"),
        ("SUM(o.total)", "blocks"),
        ("i.product_id % 1 AS p, SUM(o.total)", "blocks"),
    ],
)
def test_group_by_all_groups_by_the_other_outputs(
    shop: tuple[Any, OBQCValidator], outputs: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_LINES}SELECT {outputs} {_TO_ORDERS} GROUP BY ALL"
    counts = sql.replace(
        "SUM(o.total)", "COUNT(o.order_id) - COUNT(DISTINCT o.order_id) AS more"
    )
    more = connection.execute(f"SELECT MAX(more) FROM ({counts})").fetchone()[0]
    assert bool(more) == (verdict == "blocks")
    assert _verdict(validator, sql) == verdict


def _long_union(branches: int, output: str) -> str:
    each = (
        f"SELECT order_id, {output.format(n)} AS tag FROM main.lines "
        f"WHERE product_id = {n}"
        for n in range(branches)
    )
    return f"WITH i AS ({' UNION ALL '.join(each)}) "


def test_a_long_union_is_judged_by_what_each_query_is(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is asked of one query is asked once, not once per pair."""
    import src.relation_rows as rows

    asked = {"_origin": 0, "_known_of": 0}
    for name in asked:
        plain = getattr(rows, name)

        def counted(*args: Any, name: str = name, plain: Any = plain) -> Any:
            asked[name] += 1
            return plain(*args)

        monkeypatch.setattr(rows, name, counted)
    _, validator = shop
    seen = []
    for branches in (8, 32):
        for name in asked:
            asked[name] = 0
        sql = _long_union(branches, "'{}'") + f"SELECT SUM(o.total) {_TO_ORDERS}"
        assert _verdict(validator, sql) == "blocks"
        seen.append(dict(asked))
    for name in asked:
        assert 0 < seen[1][name] <= 5 * seen[0][name], name


def test_a_union_too_long_to_compare_warns(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.relation_rows as rows

    _, validator = shop
    each = " UNION ALL ".join(
        f"SELECT order_id, '{n}' AS tag FROM main.orders" for n in ("a", "b", "c", "d")
    )
    sql = f"WITH i AS ({each}) SELECT i.tag, SUM(o.total) {_TO_ORDERS} GROUP BY i.tag"
    assert _verdict(validator, sql) == "passes"
    monkeypatch.setattr(rows, "_MOST_LEGS", 3)
    assert _verdict(validator, sql) == "warns"


_DISTINCT_ORDERS = (
    "WITH orders AS (SELECT DISTINCT order_id, total FROM main.orders) SELECT "
)
_WITH_LINES = "FROM orders o JOIN main.lines l ON l.order_id = o.order_id"


@pytest.mark.parametrize(
    ("measure", "verdict", "total"),
    [
        ("SUM(CASE WHEN l.qty > 0 THEN o.total ELSE 0 END)", "blocks", 50),
        ("SUM(CASE l.qty WHEN 1 THEN o.total ELSE 0 END)", "blocks", 40),
        ("SUM(IF(l.qty > 0, o.total, 0))", "blocks", 50),
        ("SUM(o.total) FILTER (WHERE l.qty > 0)", "blocks", 50),
        ("SUM(o.total * (l.qty > 0)::INT)", "blocks", 50),
        ("SUM(NULLIF(o.total, l.qty))", "blocks", 50),
        ("COUNT(CASE WHEN l.qty > 0 THEN o.order_id END)", "blocks", 4),
        ("SUM(CASE WHEN o.total > 0 THEN 1 ELSE 0 END)", "warns", 4),
        # These count lines.
        ("SUM(CASE WHEN o.total > 5 THEN l.qty ELSE 0 END)", "passes", 5),
        ("SUM(CASE WHEN o.total > 0 AND l.qty > 0 THEN 1 ELSE 0 END)", "passes", 4),
    ],
)
def test_a_condition_is_no_measure(
    shop: tuple[Any, OBQCValidator], measure: str, verdict: str, total: int
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_ORDERS}{measure} {_WITH_LINES}"
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("outputs", "join", "verdict"),
    [
        ("SUM(o.total)", "lines l ASOF JOIN orders o", "blocks"),
        ("SUM(o.total)", "lines l ASOF LEFT JOIN orders o", "blocks"),
        ("SUM(l.qty)", "lines l ASOF JOIN orders o", "passes"),
        ("SUM(o.total)", "orders o ASOF JOIN lines l", "passes"),
    ],
)
def test_an_asof_join_pairs_several_rows_with_one(
    shop: tuple[Any, OBQCValidator], outputs: str, join: str, verdict: str
) -> None:
    connection, validator = shop
    nearest = "l.line_id >= o.order_id"
    if join.startswith("orders"):
        nearest = "o.order_id >= l.line_id"
    source = f"FROM {join} ON l.order_id = o.order_id AND {nearest}"
    key = "l.line_id" if "l.qty" in outputs else "o.order_id"
    counts = f"1, 1, COUNT({key}), COUNT(DISTINCT {key})"
    repeats = _repeats(connection, f"{_DISTINCT_ORDERS}{counts} {source}")
    assert repeats == (verdict == "blocks")
    assert _verdict(validator, f"{_DISTINCT_ORDERS}{outputs} {source}") == verdict


@pytest.mark.parametrize(
    ("key", "verdict"),
    [
        ("i.event_id", "passes"),
        ("TRY_CAST(i.event_id AS INT)", "warns"),
        ("i.event_id::FLOAT", "warns"),
        ("i.order_id", "blocks"),
    ],
)
def test_a_key_that_merges_rows_repeats_a_relation_measured(
    shop: tuple[Any, OBQCValidator], key: str, verdict: str
) -> None:
    connection, validator = shop
    source = "FROM orders o JOIN main.events i ON i.order_id = o.order_id GROUP BY 1"
    counts = f"{key}, 1, COUNT(o.order_id), COUNT(DISTINCT o.order_id)"
    repeats = _repeats(connection, f"{_DISTINCT_ORDERS}{counts} {source}")
    assert repeats == (verdict != "passes")
    sql = f"{_DISTINCT_ORDERS}{key}, SUM(o.total) {source}"
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("join", "verdict"),
    [
        ("(VALUES (1), (2)) t(x) ON q.order_id = t.x", "passes"),
        ("UNNEST([1, 2]) t(x) ON q.order_id = t.x", "passes"),
        ("range(5) t(x) ON q.order_id = t.x", "passes"),
        ("(SELECT x FROM (VALUES (1), (2)) v(x)) t ON q.order_id = t.x", "passes"),
        ("main.lines l ON l.order_id = q.order_id", "blocks"),
    ],
)
def test_what_is_not_known_to_repeat_blocks_no_aggregated_measure(
    shop: tuple[Any, OBQCValidator], join: str, verdict: str
) -> None:
    connection, validator = shop
    sql = (
        "WITH q AS (SELECT o.order_id, MAX(o.total) AS total FROM main.orders o "
        "JOIN main.lines l ON l.order_id = o.order_id GROUP BY o.order_id) "
        f"SELECT SUM(q.total) FROM q JOIN {join}"
    )
    right = connection.execute(sql).fetchone()[0] == 30
    assert right == (verdict == "passes")
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize("kind", ["ASOF JOIN", "ASOF LEFT JOIN"])
@pytest.mark.parametrize(
    "measure",
    [
        "SELECT o.order_id, MAX(o.total) AS total FROM main.orders o JOIN main.lines l "
        "ON l.order_id = o.order_id GROUP BY o.order_id",
        "SELECT o.order_id, o.total FROM main.orders o JOIN main.customers c "
        "ON c.customer_id = o.customer_id",
    ],
)
def test_a_relation_of_two_tables_repeated_by_an_asof_join(
    shop: tuple[Any, OBQCValidator], measure: str, kind: str
) -> None:
    connection, validator = shop
    sql = (
        f"WITH m AS ({measure}) SELECT SUM(m.total) FROM main.lines l {kind} m "
        "ON l.order_id = m.order_id AND l.line_id >= m.order_id"
    )
    assert connection.execute(sql).fetchone()[0] == 50
    assert _verdict(validator, sql) == "blocks"


@pytest.mark.parametrize(
    ("measure", "verdict", "total"),
    [
        # One value or the other, or the sum of both.
        ("SUM(COALESCE(o.total, l.qty))", "blocks", 50),
        ("SUM(CASE WHEN l.qty > 1 THEN l.qty ELSE o.total END)", "blocks", 42),
        ("SUM(GREATEST(o.total, l.qty))", "blocks", 50),
        ("SUM(o.total + l.qty)", "blocks", 55),
        ("SUM(COALESCE(o.total, l.qty) * 2)", "blocks", 100),
        ("SUM(o.total * CASE WHEN l.qty > 0 THEN 1 ELSE 0 END)", "blocks", 50),
        # A value of the line.
        ("SUM(o.total * l.qty)", "passes", 60),
        ("SUM(o.total * COALESCE(l.qty, 1))", "passes", 60),
        ("SUM(l.qty + 1)", "passes", 9),
        # What it sorts by is no part of it.
        ("SUM(o.total ORDER BY l.qty)", "blocks", 50),
        ("AVG(o.total ORDER BY l.line_id)", "blocks", 12.5),
        ("SUM(l.qty ORDER BY o.total)", "passes", 5),
        ("SUM(DISTINCT o.total)", "warns", 30),
        ("SUM(DISTINCT l.qty)", "passes", 3),
        ("COUNT(DISTINCT o.order_id)", "passes", 2),
        ("COUNT(DISTINCT o.order_id ORDER BY o.order_id)", "passes", 2),
        ("COUNT(o.order_id ORDER BY o.order_id)", "blocks", 4),
        ("SUM(DISTINCT o.total ORDER BY o.total)", "warns", 30),
        ("COUNT(*) FILTER (WHERE o.total > 0)", "warns", 4),
        ("COUNT(*) FILTER (WHERE l.qty > 0)", "passes", 4),
    ],
)
def test_what_an_aggregate_adds_up(
    shop: tuple[Any, OBQCValidator], measure: str, verdict: str, total: float
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_ORDERS}{measure} {_WITH_LINES}"
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("output", "verdict"),
    [
        ("SUM(CASE WHEN SUM(o.total) > 15 THEN 1 ELSE 0 END) OVER ()", "passes"),
        (
            "SUM(CASE WHEN SUM(o.total) > 15 THEN SUM(o.total) ELSE 0 END) OVER ()",
            "blocks",
        ),
        ("SUM(COALESCE(SUM(o.total), 0)) OVER ()", "blocks"),
        ("SUM(SUM(o.total) * 2) OVER ()", "blocks"),
        ("SUM(SUM(o.total) FILTER (WHERE o.total > 0)) OVER ()", "blocks"),
        ("SUM(COALESCE(SUM(o.total) FILTER (WHERE o.total > 0), 0)) OVER ()", "blocks"),
        ("SUM(MAX(o.total) FILTER (WHERE o.total > 0)) OVER ()", "passes"),
        (
            "SUM(SUM(o.total)) OVER (ORDER BY i.product_id "
            "ROWS BETWEEN 1 PRECEDING AND 1 PRECEDING)",
            "passes",
        ),
        ("SUM(SUM(o.total)) OVER (ORDER BY i.product_id ROWS CURRENT ROW)", "passes"),
        ("SUM(SUM(o.total)) OVER (ORDER BY i.product_id ROWS 1 PRECEDING)", "blocks"),
        ("SUM(SUM(o.total)) OVER (ORDER BY i.product_id)", "blocks"),
    ],
)
def test_what_a_window_adds_up_of_groups(
    shop: tuple[Any, OBQCValidator], output: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_LINES}SELECT i.product_id, {output} {_TO_ORDERS} "
    sql += "GROUP BY i.product_id"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    "measure",
    [
        "SELECT DISTINCT o.order_id, o.total FROM main.orders o "
        "JOIN main.customers c ON c.customer_id = o.customer_id",
        "SELECT DISTINCT order_id, total FROM main.orders",
    ],
)
@pytest.mark.parametrize(
    "key",
    ["n.order_id", "COALESCE(n.order_id, 0)", "ABS(n.order_id)", "n.order_id + 0"],
)
def test_a_table_without_a_key_repeats_by_its_foreign_key(
    shop: tuple[Any, OBQCValidator], measure: str, key: str
) -> None:
    connection, validator = shop
    sql = f"WITH orders AS ({measure}) SELECT SUM(o.total) FROM orders o "
    sql += f"JOIN main.notes n ON {key} = o.order_id"
    assert connection.execute(sql).fetchone()[0] == 50
    assert _verdict(validator, sql) == "blocks"


@pytest.mark.parametrize(
    ("aggregate", "verdict"),
    [
        ("COUNT(DISTINCT o.order_id ORDER BY o.order_id)", "passes"),
        ("SUM(DISTINCT o.total ORDER BY o.total)", "warns"),
        ("COUNT(o.order_id ORDER BY o.order_id)", "blocks"),
    ],
)
def test_distinct_values_that_are_sorted_are_distinct(
    shop: tuple[Any, OBQCValidator], aggregate: str, verdict: str
) -> None:
    _, validator = shop
    sql = f"SELECT {aggregate} FROM main.orders o JOIN main.lines l "
    sql += "ON l.order_id = o.order_id"
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize("measure", ["o.total", "o.total + l.qty * {}"])
def test_many_branches_of_one_measure_are_judged_once(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch, measure: str
) -> None:
    import src.relation_rows as rows

    calls = []
    plain = rows._repeating
    monkeypatch.setattr(
        rows, "_repeating", lambda *a, **k: calls.append(1) or plain(*a, **k)
    )
    _, validator = shop
    seen = []
    for branches in (2, 64):
        calls.clear()
        cases = " ".join(
            f"WHEN l.qty = {n} THEN {measure.format(n)}" for n in range(branches)
        )
        sql = f"{_DISTINCT_ORDERS}SUM(CASE {cases} END) {_WITH_LINES}"
        assert _verdict(validator, sql) == "blocks"
        seen.append(len(calls))
    assert 0 < seen[0] == seen[1]


@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        ("SUM(CEIL(COALESCE(o.total, l.qty)))", "blocks"),
        ("SUM(FLOOR(o.total + l.qty))", "blocks"),
        ("SUM(SQRT(COALESCE(o.total, l.qty)))", "blocks"),
        ("SUM(CEIL(o.total * l.qty))", "passes"),
        # Of one line of an order only.
        ("SUM(o.total) FILTER (WHERE l.line_id = 1), SUM(l.qty)", "passes"),
        ("SUM(CASE WHEN l.line_id = 1 THEN o.total ELSE 0 END)", "passes"),
        ("SUM(CASE WHEN l.line_id = 1 THEN o.total ELSE 1 END)", "blocks"),
        ("AVG(CASE WHEN l.line_id = 1 THEN o.total ELSE 0 END)", "blocks"),
        ("SUM(o.total) FILTER (WHERE l.line_id = 1), SUM(o.total)", "blocks"),
        ("SUM(l.qty), SUM(DISTINCT o.total)", "warns"),
        ("SUM(l.qty), COUNT(DISTINCT o.order_id), COUNT(*)", "passes"),
    ],
)
def test_each_aggregate_of_a_measured_relation_is_judged_by_itself(
    shop: tuple[Any, OBQCValidator], outputs: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_ORDERS}{outputs} {_WITH_LINES}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("outputs", "group", "verdict"),
    [
        # Each order has a product once.
        (
            "SUM(CASE WHEN i.product_id = 1 THEN o.total END), "
            "SUM(CASE WHEN i.product_id = 2 THEN o.total END)",
            "",
            "passes",
        ),
        ("COUNT(CASE WHEN i.product_id = 1 THEN o.order_id END)", "", "passes"),
        ("COUNT(CASE WHEN i.product_id = 1 THEN o.order_id ELSE 0 END)", "", "blocks"),
        ("SUM(CASE WHEN i.product_id IN (1, 2) THEN o.total END)", "", "blocks"),
        (
            "SUM(CASE WHEN i.product_id = 1 THEN o.total END), SUM(o.total)",
            "",
            "blocks",
        ),
        ("SUM(o.total) FILTER (WHERE i.product_id = 1) OVER ()", "", "passes"),
        # Two windows, each right alone.
        (
            "SUM(o.total) OVER (PARTITION BY i.product_id), "
            "AVG(DISTINCT o.total) OVER ()",
            "",
            "passes",
        ),
        (
            "SUM(o.total) OVER (PARTITION BY i.product_id), SUM(o.total) OVER ()",
            "",
            "blocks",
        ),
        (
            "SUM(SUM(o.total) FILTER (WHERE i.product_id = 1)) OVER ()",
            "GROUP BY 1",
            "passes",
        ),
        (
            "SUM(SUM(o.total) FILTER (WHERE i.product_id >= 1)) OVER ()",
            "GROUP BY 1",
            "blocks",
        ),
        (
            "SUM(SUM(o.total)) FILTER (WHERE i.product_id = 1) OVER ()",
            "GROUP BY 1",
            "passes",
        ),
        (
            "SUM(CASE WHEN i.product_id = 1 THEN SUM(o.total) ELSE 0 END) OVER ()",
            "GROUP BY 1",
            "passes",
        ),
        (
            "SUM(SUM(o.total) * CASE WHEN SUM(o.total) > 0 THEN 1 ELSE 0 END) OVER ()",
            "GROUP BY 1",
            "blocks",
        ),
        ("SUM(CEIL(SUM(o.total))) OVER ()", "GROUP BY 1", "blocks"),
        ("SUM(o.total), SUM(SUM(o.total)) OVER ()", "GROUP BY 1", "blocks"),
    ],
)
def test_each_aggregate_beside_a_relation_is_judged_by_itself(
    shop: tuple[Any, OBQCValidator], outputs: str, group: str, verdict: str
) -> None:
    connection, validator = shop
    first = "i.product_id, " if group else ""
    sql = f"{_DISTINCT_LINES}SELECT {first}{outputs} {_TO_ORDERS} {group}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


def test_a_wide_pivot_is_judged_once(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.relation_rows as rows

    calls = []
    plain = rows._open_to
    monkeypatch.setattr(rows, "_open_to", lambda *a: calls.append(1) or plain(*a))
    _, validator = shop
    seen = []
    for width in (2, 60):
        calls.clear()
        columns = ", ".join(
            f"SUM(CASE WHEN i.product_id = {n} THEN o.total END) AS p{n}"
            for n in range(width)
        )
        sql = f"{_DISTINCT_LINES}SELECT {columns} {_TO_ORDERS}"
        assert _verdict(validator, sql) == "passes"
        seen.append(len(calls))
    assert 0 < seen[0] == seen[1]


def test_many_filters_are_judged_in_bounds(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.relation_rows as rows

    calls = []
    plain = rows._open_to
    monkeypatch.setattr(rows, "_open_to", lambda *a: calls.append(1) or plain(*a))
    _, validator = shop
    seen = []
    for width in (50, 120):
        calls.clear()
        columns = ", ".join(
            f"SUM(CASE WHEN i.product_id < {n} THEN o.total END) AS p{n}"
            for n in range(width)
        )
        sql = f"{_DISTINCT_LINES}SELECT {columns} {_TO_ORDERS}"
        assert _verdict(validator, sql) == "blocks"
        seen.append(len(calls))
    assert 0 < seen[0] == seen[1]


_COUNTED_LINES = (
    "WITH lines AS (SELECT order_id, line_id, COUNT(*) OVER (PARTITION BY order_id) "
    "AS n FROM main.lines) SELECT {} FROM main.orders o JOIN lines i "
    "ON i.order_id = o.order_id"
)


@pytest.mark.parametrize(
    "form",
    [
        "SUM(o.total) FILTER (WHERE i.n = {})",
        "SUM(CASE WHEN i.n = {} THEN o.total END)",
        "SUM(CASE i.n WHEN {} THEN o.total ELSE 0 END)",
    ],
)
def test_the_order_of_the_outputs_changes_no_verdict(
    shop: tuple[Any, OBQCValidator], form: str
) -> None:
    connection, validator = shop
    for constants in ((1, 3), (3, 1)):
        outputs = ", ".join(form.format(n) for n in constants)
        sql = _COUNTED_LINES.format(outputs)
        connection.execute(sql)
        assert _verdict(validator, sql) == "blocks", constants


@pytest.mark.parametrize(
    ("rest", "verdict"),
    [
        ("QUALIFY i.product_id = 1", "blocks"),
        ("WHERE i.product_id = 1", "passes"),
        ("WHERE i.product_id = 1 QUALIFY SUM(o.total) OVER () > 0", "passes"),
    ],
)
def test_qualify_leaves_nothing_out_of_a_window(
    shop: tuple[Any, OBQCValidator], rest: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_LINES}SELECT i.product_id, SUM(o.total) OVER () {_TO_ORDERS} "
    sql += rest
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("aggregate", "verdict"),
    [
        ("SUM(CASE i.product_id WHEN 1 THEN o.total ELSE 0 END)", "passes"),
        ("SUM(CASE i.product_id WHEN 2 THEN 0 WHEN 1 THEN o.total END)", "passes"),
        ("SUM(CASE i.product_id WHEN 2 THEN 0 ELSE o.total END)", "blocks"),
        ("COUNT(CASE i.product_id WHEN 1 THEN o.order_id END)", "passes"),
        ("COUNT(CASE i.product_id WHEN 1 THEN o.order_id ELSE 0 END)", "blocks"),
        ("SUM(o.total * CASE WHEN i.product_id = 1 THEN 1 ELSE 0 END)", "passes"),
        ("SUM(o.total * CAST(i.product_id = 1 AS INT))", "passes"),
        ("AVG(o.total * CAST(i.product_id = 1 AS INT))", "blocks"),
        ("SUM(COALESCE(CASE WHEN i.product_id = 1 THEN o.total END, 0))", "passes"),
    ],
)
def test_a_condition_is_one_however_it_is_written(
    shop: tuple[Any, OBQCValidator], aggregate: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_LINES}SELECT {aggregate} {_TO_ORDERS}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


_BIG = "9007199254740992"


@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        # Two ids are one as a DOUBLE.
        (["SUM(CASE i.event_id WHEN {}e0 THEN o.total ELSE 0 END)"], "warns"),
        (["SUM(CASE WHEN i.event_id = {}e0 THEN o.total ELSE 0 END)"], "warns"),
        (["SUM(CASE i.event_id WHEN {} THEN o.total ELSE 0 END)"], "passes"),
        (
            [
                "SUM(o.total) FILTER (WHERE i.event_id = {})",
                "SUM(o.total) FILTER (WHERE i.event_id = {}e0)",
            ],
            "warns",
        ),
        # Beside one that surely reads each line, it still only may.
        (["COUNT(*)", "SUM(o.total) FILTER (WHERE i.event_id = {}e0)"], "warns"),
    ],
)
def test_a_condition_that_rounds_is_one_wherever_it_stands(
    shop: tuple[Any, OBQCValidator], outputs: list[str], verdict: str
) -> None:
    connection, validator = shop
    for ordered in (outputs, outputs[::-1]):
        columns = ", ".join(output.format(_BIG) for output in ordered)
        sql = f"{_DISTINCT_EVENTS}SELECT {columns} {_TO_ORDERS}"
        connection.execute(sql)
        assert _verdict(validator, sql) == verdict, ordered


@pytest.mark.parametrize(
    ("inner", "verdict"),
    [
        ("SELECT DISTINCT order_id, product_id AS pid FROM main.lines", "passes"),
        (
            "SELECT order_id, n AS pid FROM (SELECT order_id, "
            "COUNT(*) OVER (PARTITION BY order_id) AS n FROM main.lines)",
            "blocks",
        ),
    ],
)
def test_a_wide_pivot_on_a_renamed_column(
    shop: tuple[Any, OBQCValidator], inner: str, verdict: str
) -> None:
    connection, validator = shop
    columns = ", ".join(
        f"SUM(o.total) FILTER (WHERE i.pid = {n}) AS p{n}" for n in range(1, 41)
    )
    sql = f"WITH i AS ({inner}) SELECT {columns} {_TO_ORDERS}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("aggregate", "verdict"),
    [
        ("SUM(ROUND({}, 2))", "passes"),
        ("SUM(ABS({}))", "passes"),
        ("SUM({} ORDER BY o.total)", "passes"),
        ("SUM({} / 2)", "passes"),
        ("SUM({} + 1)", "blocks"),
        ("AVG(ROUND({}, 2))", "blocks"),
    ],
)
def test_a_conditional_measure_is_one_inside_a_function(
    shop: tuple[Any, OBQCValidator], aggregate: str, verdict: str
) -> None:
    connection, validator = shop
    value = "CASE WHEN i.product_id = 1 THEN o.total ELSE 0 END"
    sql = f"{_DISTINCT_LINES}SELECT {aggregate.format(value)} {_TO_ORDERS}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


def test_the_statement_is_read_once_for_all_its_queries(
    shop: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.derived_inlining as inlining

    calls = []
    plain = inlining.telling_names
    monkeypatch.setattr(
        inlining, "telling_names", lambda tree: calls.append(1) or plain(tree)
    )
    _, validator = shop
    seen = []
    for width in (2, 40):
        calls.clear()
        counts = ", ".join(
            f"(SELECT COUNT(*) FROM main.lines l WHERE l.order_id = o.order_id) AS c{n}"
            for n in range(width)
        )
        sql = f"SELECT {counts} FROM main.orders o JOIN (SELECT DISTINCT order_id "
        sql += "FROM main.lines) i ON i.order_id = o.order_id"
        assert _verdict(validator, sql) == "passes"
        seen.append(len(calls))
    assert 0 < seen[0] == seen[1]


@pytest.mark.parametrize(
    ("beside", "verdict"),
    [
        ([], "passes"),
        (["COUNT(*)"], "passes"),
        (["COUNT(*)", "SUM(DISTINCT i.product_id)", "MAX(o.total)"], "passes"),
        # It counts each line once with its filter or without.
        (["SUM(i.product_id) FILTER (WHERE o.total > 5)"], "passes"),
        (["SUM(o.total)"], "blocks"),
    ],
)
@pytest.mark.parametrize("constant", ["{}", "{}.0", "{} + 0"])
def test_only_a_filter_that_is_needed_counts_against_their_limit(
    shop: tuple[Any, OBQCValidator], constant: str, beside: list[str], verdict: str
) -> None:
    connection, validator = shop
    sums = [
        f"SUM(o.total) FILTER (WHERE i.product_id = {constant.format(n)})"
        for n in range(1, 31)
    ]
    for outputs in (sums + beside, beside + sums):
        sql = f"{_DISTINCT_LINES}SELECT {', '.join(outputs)} {_TO_ORDERS}"
        connection.execute(sql)
        assert _verdict(validator, sql) == verdict, outputs[0]


@pytest.mark.parametrize(
    ("constant", "total", "verdict"),
    [
        (f"{_BIG}.{'0' * 22}", 10, "passes"),
        # Of 39 digits, DuckDB reads it as a DOUBLE, which two ids are.
        (f"{_BIG}.{'0' * 23}", 20, "warns"),
        (f"{'0' * 30}{_BIG}.0", 20, "warns"),
        (f"-(-{_BIG}.{'0' * 24})", 20, "warns"),
        (f"{_BIG}::DOUBLE", 20, "warns"),
        # One id at most is a DOUBLE as small as this.
        (f"5.{'0' * 45}", None, "passes"),
        ("5e0", None, "passes"),
        ("1" + "0" * 38, None, "passes"),
    ],
)
def test_a_number_too_long_for_a_decimal_is_a_double(
    shop: tuple[Any, OBQCValidator], constant: str, total: int | None, verdict: str
) -> None:
    connection, validator = shop
    exact = f"SUM(o.total) FILTER (WHERE i.event_id = {_BIG})"
    rounded = f"SUM(o.total) FILTER (WHERE i.event_id = {constant})"
    for outputs in ([rounded], [rounded, exact], [exact, rounded]):
        sql = f"{_DISTINCT_EVENTS}SELECT {', '.join(outputs)} {_TO_ORDERS}"
        row = connection.execute(sql).fetchone()
        assert row[outputs.index(rounded)] == total
        assert _verdict(validator, sql) == verdict, outputs
    sql = f"{_DISTINCT_EVENTS}SELECT SUM(o.total) {_TO_ORDERS} "
    sql += f"WHERE i.event_id = {constant}"
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("dialect", "constant", "verdict"),
    [
        ("bigquery", f"{_BIG}.0", "warns"),
        ("bigquery", "5.0", "passes"),
        ("clickhouse", f"{_BIG}.0", "warns"),
        ("snowflake", f"{_BIG}.0", "passes"),
        ("snowflake", f"{_BIG}.{'0' * 24}", "warns"),
        ("postgresql", f"{_BIG}.{'0' * 24}", "passes"),
    ],
)
def test_a_number_with_a_point_is_what_the_dialect_reads(
    shop: tuple[Any, OBQCValidator], dialect: str, constant: str, verdict: str
) -> None:
    _, validator = shop
    sql = f"{_DISTINCT_EVENTS}SELECT SUM(CASE WHEN i.event_id = {constant} "
    sql += f"THEN o.total END) {_TO_ORDERS}"
    assert _verdict(validator, sql, dialect) == verdict


def test_a_double_among_defaults_blocks_nothing(
    shop: tuple[Any, OBQCValidator],
) -> None:
    connection, validator = shop
    sql = "WITH i AS (SELECT DISTINCT order_id AS k FROM main.lines) "
    sql += "SELECT SUM(o.total) FROM main.orders o "
    sql += "JOIN i ON COALESCE(i.k, 0, 0e0) = o.order_id"
    assert connection.execute(sql).fetchone()[0] == 30
    assert _verdict(validator, sql) == "warns"


@pytest.mark.parametrize(
    ("value", "total", "verdict"),
    [
        *(
            (f"COALESCE(i.event_id, {default})", 10, "passes")
            for default in (
                "0",
                "(0)",
                "-1",
                "0::BIGINT",
                "1 + 1",
                "NULL, -1",
                "0::DECIMAL(10, 2)",
            )
        ),
        ("COALESCE(COALESCE(i.event_id, -1), 0)", 10, "passes"),
        ("COALESCE(i.event_id::BIGINT, -1)", 10, "passes"),
        # Beside a DOUBLE or a FLOAT it is read as one, as two ids are.
        *(
            (f"COALESCE(i.event_id, {default})", 20, "warns")
            for default in ("0e0", "-0e0", "0::DOUBLE", "0::FLOAT", f"-0.{'0' * 40}")
        ),
        ("COALESCE(COALESCE(i.event_id, 0e0), 0)", 20, "warns"),
        ("COALESCE(i.event_id::DOUBLE, -1)", 20, "warns"),
    ],
)
def test_a_default_is_a_constant_however_it_is_written(
    shop: tuple[Any, OBQCValidator], value: str, total: int, verdict: str
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_EVENTS}SELECT SUM(o.total) {_TO_ORDERS} "
    sql += f"WHERE {value} = {_BIG}"
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


def test_a_cast_that_fails_is_as_good_as_its_default(
    shop: tuple[Any, OBQCValidator],
) -> None:
    connection, validator = shop
    sql = f"{_DISTINCT_EVENTS}SELECT SUM(o.total) {_TO_ORDERS} "
    sql += "WHERE COALESCE(TRY_CAST(i.event_id AS INT), -1) = -1"
    assert connection.execute(sql).fetchone()[0] == 20
    assert _verdict(validator, sql) != "passes"


_TOTAL = f"SELECT SUM(o.total) {_TO_ORDERS} "


@pytest.mark.parametrize(
    "products",
    [
        "main.lines l LEFT JOIN main.products p ON {on}",
        "main.products p RIGHT JOIN main.lines l ON {on}",
        "main.lines l FULL JOIN main.products p ON {on}",
        "main.lines l LEFT JOIN (SELECT * FROM main.products) p ON {on}",
    ],
)
@pytest.mark.parametrize("default", ["1", "(1)", "1::INT"])
def test_a_key_an_outer_join_leaves_out_is_null(
    shop: tuple[Any, OBQCValidator], products: str, default: str
) -> None:
    connection, validator = shop
    read = products.format(on="p.product_id = l.product_id AND p.label = 'p'")
    inner = f"SELECT DISTINCT l.order_id, p.product_id AS pid FROM {read}"
    for ctes in (f"i AS ({inner})", f"j AS ({inner}), i AS (SELECT * FROM j)"):
        sql = f"WITH {ctes} {_TOTAL} WHERE COALESCE(i.pid, {default}) = 1"
        # Order 1 is there with product 1, and with a product not found.
        assert connection.execute(sql).fetchone()[0] == 40
        assert _verdict(validator, sql) == "warns", ctes


@pytest.mark.parametrize(
    ("inner", "where", "verdict"),
    [
        # Another relation left out leaves the key as it is.
        (
            "SELECT DISTINCT l.order_id, p.product_id AS pid FROM main.lines l "
            "JOIN main.products p ON p.product_id = l.product_id "
            "LEFT JOIN main.customers c ON c.customer_id = l.qty",
            "WHERE COALESCE(i.pid, -1) = 1",
            "passes",
        ),
        (
            "SELECT l.order_id, p.product_id AS pid FROM main.lines l "
            "JOIN main.products p ON p.product_id = l.product_id "
            "GROUP BY ROLLUP (l.order_id, p.product_id)",
            "WHERE COALESCE(i.pid, 1) = 1",
            "warns",
        ),
    ],
)
def test_a_key_is_null_only_where_a_query_makes_it(
    shop: tuple[Any, OBQCValidator], inner: str, where: str, verdict: str
) -> None:
    connection, validator = shop
    sql = f"WITH i AS ({inner}) {_TOTAL} {where}"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("default", "verdict"),
    [
        ("0::BIGINT", "passes"),
        ("0::DOUBLE", "passes"),
        ("0::DECIMAL(38, 0)", "passes"),
        # 2^24 and 2^24 + 1 are one FLOAT.
        ("0::FLOAT", "warns"),
        ("-(0::REAL)", "warns"),
        ("0, 0::FLOAT", "warns"),
    ],
)
def test_an_integer_beside_a_float_is_rounded(
    shop: tuple[Any, OBQCValidator], default: str, verdict: str
) -> None:
    connection, validator = shop
    sql = "WITH i AS (SELECT DISTINCT order_id, line_id FROM main.lines) "
    sql += f"{_TOTAL} WHERE COALESCE(i.line_id, {default}) = 1"
    connection.execute(sql)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("default", "equal", "total", "verdict"),
    [
        ("0", "1.01", 30, "passes"),
        ("0.00", "1.01", 30, "passes"),
        ("0::BIGINT", "1.01", 30, "passes"),
        ("0::DECIMAL", "1.01", 30, "passes"),
        ("0::DECIMAL(36, 0)", "1.01", 30, "passes"),
        # 38 digits leave no room for two places behind 37 or 38.
        ("0::DECIMAL(37, 0)", "1", 60, "warns"),
        ("0::DECIMAL(38, 0)", "1", 60, "warns"),
        ("-(0::DECIMAL(38, 0))", "1", 60, "warns"),
    ],
)
def test_a_decimal_beside_a_wide_one_loses_its_places(
    shop: tuple[Any, OBQCValidator],
    default: str,
    equal: str,
    total: int,
    verdict: str,
) -> None:
    connection, validator = shop
    sql = "WITH i AS (SELECT DISTINCT l.order_id, p.price FROM main.lines l "
    sql += f"JOIN main.prices p ON p.amount > l.qty) {_TOTAL} "
    sql += f"WHERE COALESCE(i.price, {default}) = {equal}"
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("key", "total", "verdict"),
    [
        # Both ids are too large for an INT: NULL, as the other side's are.
        ("TRY_CAST(account_id AS INT)", 120, "warns"),
        ("TRY_CAST(account_id AS INT)::BIGINT", 120, "warns"),
        ("account_id", None, "passes"),
        ("TRY_CAST(account_id AS HUGEINT)", None, "passes"),
    ],
)
def test_a_cast_that_fails_in_a_relation_is_null(
    shop: tuple[Any, OBQCValidator], key: str, total: int | None, verdict: str
) -> None:
    connection, validator = shop
    sql = f"WITH a AS (SELECT DISTINCT account_id, funds, {key} AS k "
    sql += "FROM main.accounts), i AS (SELECT DISTINCT account_id FROM main.entries) "
    sql += "SELECT SUM(a.funds) FROM a JOIN i ON a.k IS NOT DISTINCT FROM "
    sql += "TRY_CAST(i.account_id AS INT)" if total else "i.account_id"
    assert connection.execute(sql).fetchone()[0] == (total or 60)
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("joined", "verdict"),
    [
        ("main.products p LEFT JOIN main.lines l ON {on}", "passes"),
        ("main.lines l RIGHT JOIN main.products p ON {on}", "passes"),
        # A table joined after the outer join is not left out by it.
        (
            "main.customers c RIGHT JOIN main.lines l ON c.customer_id = l.qty "
            "JOIN main.products p ON {on}",
            "passes",
        ),
        (
            "main.customers c FULL JOIN main.lines l ON c.customer_id = l.qty "
            "JOIN main.products p ON {on}",
            "passes",
        ),
        ("main.products p RIGHT JOIN main.lines l ON {on}", "warns"),
        ("main.lines l FULL JOIN main.products p ON {on}", "warns"),
        (
            "main.customers c JOIN main.products p ON c.customer_id = p.product_id "
            "RIGHT JOIN main.lines l ON {on}",
            "warns",
        ),
    ],
)
def test_an_outer_join_leaves_out_one_side(
    shop: tuple[Any, OBQCValidator], joined: str, verdict: str
) -> None:
    connection, validator = shop
    on = "p.product_id = l.product_id"
    if verdict == "warns":
        on += " AND p.label = 'p'"
    sql = "WITH i AS (SELECT DISTINCT l.order_id, p.product_id AS pid "
    sql += f"FROM {joined.format(on=on)}) {_TOTAL} WHERE COALESCE(i.pid, 1::INT) = 1"
    total = 40 if verdict == "warns" else 30
    assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict


@pytest.mark.parametrize(
    ("sql_type", "ids", "cast", "total", "verdict"),
    [
        # A cast to the type the key has cannot fail.
        ("INTEGER", (1, 2), "INTEGER", 60, "passes"),
        ("BIGINT", (2**53, 2**53 + 1), "BIGINT", 60, "passes"),
        ("BIGINT", (2**53, 2**53 + 1), "INTEGER", 120, "warns"),
        # DuckDB's reflection calls these INTEGER, too.
        ("UINTEGER", (2**32 - 2, 2**32 - 1), "INTEGER", 120, "warns"),
        ("UINTEGER", (2**32 - 2, 2**32 - 1), "BIGINT", 60, "passes"),
        ("UBIGINT", (2**63, 2**63 + 1), "INTEGER", 120, "warns"),
        ("UBIGINT", (2**63, 2**63 + 1), "BIGINT", 120, "warns"),
        ("UBIGINT", (2**63, 2**63 + 1), "DOUBLE", 120, "warns"),
    ],
)
@pytest.mark.parametrize("projected", [False, True])
def test_a_cast_to_the_type_a_key_has_cannot_fail(
    tmp_path: Path,
    sql_type: str,
    ids: tuple[int, int],
    cast: str,
    total: int,
    verdict: str,
    projected: bool,
) -> None:
    path = str(tmp_path / "shop.duckdb")
    with duckdb.connect(path) as connection:
        connection.execute(f"""
            CREATE TABLE accounts (id {sql_type} PRIMARY KEY, funds INT);
            CREATE TABLE entries (entry INT PRIMARY KEY,
                                  id {sql_type} REFERENCES accounts (id));
            INSERT INTO accounts VALUES ({ids[0]}, 30), ({ids[1]}, 30);
            INSERT INTO entries VALUES (1, {ids[0]}), (2, {ids[1]});
            """)
    manager = DatabaseManager()
    assert manager.connect_duckdb(path)
    try:
        names = ("accounts", "entries")
        tables = [manager.analyze_table(name, "main") for name in names]
        wide = manager.wide_integer_columns()
    finally:
        manager.disconnect()
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema([table for table in tables if table])
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    validator.note_wide_integers(wide)

    key = f"TRY_CAST(id AS {cast})"
    sql = f"WITH a AS (SELECT DISTINCT id, funds, {key} AS k FROM main.accounts), "
    sql += "i AS (SELECT DISTINCT id FROM main.entries) SELECT SUM(a.funds) FROM a "
    sql += f"JOIN i ON {'a.k' if projected else key.replace('id', 'a.id')} "
    sql += f"IS NOT DISTINCT FROM {key.replace('id', 'i.id')}"
    with duckdb.connect(path) as connection:
        assert connection.execute(sql).fetchone()[0] == total
    assert _verdict(validator, sql) == verdict
