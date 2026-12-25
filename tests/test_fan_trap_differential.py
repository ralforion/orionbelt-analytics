# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""OBQC against DuckDB: no total it lets through counts an order twice.

Each query sums ``orders.total`` per ``GROUP BY ALL`` group across the order's
lines, through stars and CTEs of every kind the rules read -- modified stars
(``EXCLUDE``, ``REPLACE``, ``RENAME``), ``COLUMNS(...)``, a name repeated and
read under the name DuckDB gives it, CTEs reading CTEs -- joined by ``USING``, ``ON`` and ``NATURAL``, inner and
outer. DuckDB runs it on data where any fan-out shows: an order with two
lines of one ``qty``, and, with ``orders.item_id`` a ``FLOAT``, two line keys
(16777216 and 16777217) that compare equal to it. Where a group holds more
rows than orders, an order is summed twice there, and OBQC must have flagged
the query. A flag where nothing is doubled may be caution; it is not tested.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from typing import Any

import pytest

from src.database_manager import ColumnInfo, TableInfo
from src.obqc_validator import OBQCValidator
from src.ontology_generator import OntologyGenerator

duckdb = pytest.importorskip("duckdb")

#: The type orders.item_id has, in the database and the ontology.
_KINDS = ["INTEGER", "FLOAT"]

#: How the lines are read: a CTE before the reader, by its name.
_ITEMS = {
    "table": ("", "order_items"),
    "cte": ("x AS (SELECT * FROM order_items)", "x"),
    "exclude-qty": ("x AS (SELECT * EXCLUDE (qty) FROM order_items)", "x"),
    "exclude-key": ("x AS (SELECT * EXCLUDE (item_id) FROM order_items)", "x"),
    "key-beside": ("x AS (SELECT item_id, * EXCLUDE (item_id) FROM order_items)", "x"),
    "replace": ("x AS (SELECT * REPLACE (qty + 1 AS qty) FROM order_items)", "x"),
    "rename-key": ("x AS (SELECT * RENAME (item_id AS k) FROM order_items)", "x"),
    "no-key": ("x AS (SELECT order_id, qty FROM order_items)", "x"),
    "columns": ("x AS (SELECT COLUMNS('order_id|qty') FROM order_items)", "x"),
    "columns-key": ("x AS (SELECT COLUMNS('id') FROM order_items)", "x"),
    "wrapped": (
        "x0 AS (SELECT item_id, * EXCLUDE (item_id) FROM order_items), "
        "x AS (SELECT * FROM x0)",
        "x",
    ),
    "repeated": ("x AS (SELECT order_id, * EXCLUDE (item_id) FROM order_items)", "x"),
    # DuckDB names the second item_id_1: qty.
    "aliased-twice": (
        "x AS (SELECT item_id, qty AS item_id, order_id FROM order_items)",
        "x",
    ),
    "repeated-read-by-star": (
        "x0 AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
        "x AS (SELECT * EXCLUDE (item_id) FROM x0)",
        "x",
    ),
    "repeated-twice-over": (
        "x0 AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
        "x AS (SELECT *, order_id FROM x0)",
        "x",
    ),
    # Each line beside its order, joined to the orders again: also outer.
    "lines-with-order": (
        "x AS (SELECT * FROM order_items "
        "JOIN (SELECT order_id, total AS t2 FROM orders) m USING (order_id))",
        "x",
    ),
    "columns-chained": (
        "x0 AS (SELECT COLUMNS('.*') FROM order_items), "
        "x AS (SELECT COLUMNS('order_id|qty') FROM x0)",
        "x",
    ),
}
_ORDERS = {
    "table": ("", "orders"),
    "exclude": ("r AS (SELECT * EXCLUDE (customer_id) FROM orders)", "r"),
}
_JOINS = ["USING (order_id)", "ON", "NATURAL", "LEFT USING (order_id)", "NATURAL LEFT"]
_OUTPUTS = ["*", "i.*", "o.*", "i.* EXCLUDE (qty)", "i.item_id_1"]


def _table(
    name: str,
    columns: list[str],
    key: str,
    types: dict[str, str],
    foreign: list[dict[str, Any]],
) -> TableInfo:
    return TableInfo(
        name,
        "main",
        [
            ColumnInfo(c, types.get(c, "INTEGER"), True, c == key, c.endswith("_id"))
            for c in columns
        ],
        [key],
        foreign,
    )


def _queries(items: str) -> Iterator[str]:
    item_cte, item_name = _ITEMS[items]
    for (order_cte, order_name), join, outputs, lines_first in itertools.product(
        _ORDERS.values(), _JOINS, _OUTPUTS, (False, True)
    ):
        ctes = [cte for cte in (order_cte, item_cte) if cte]
        with_ = f"WITH {', '.join(ctes)} " if ctes else ""
        side = "LEFT " if "LEFT" in join else ""
        if join.startswith("NATURAL"):
            keyword, condition = f"NATURAL {side}JOIN", ""
        else:
            keyword = f"{side}JOIN"
            condition = (
                "ON i.order_id = o.order_id"
                if join == "ON"
                else join.replace("LEFT ", "")
            )
        first, second = f"{order_name} o", f"{item_name} i"
        if lines_first:
            first, second = second, first
        yield (
            f"{with_}SELECT {outputs}, SUM(o.total) "
            f"FROM {first} {keyword} {second} {condition} GROUP BY ALL"
        )


def _doubled(connection: Any, sql: str) -> bool | None:
    """Whether a group of *sql* sums an order twice; None if DuckDB refuses it."""
    counted = sql.replace(
        ", SUM(o.total) FROM",
        ", SUM(o.total), count(o.order_id) AS _rows, "
        "count(DISTINCT o.order_id) AS _orders "
        "FROM",
        1,
    )
    try:
        result = connection.execute(counted)
    except duckdb.Error:
        return None
    names = [column[0] for column in result.description]
    rows, orders = names.index("_rows"), names.index("_orders")
    return any(row[rows] > row[orders] for row in result.fetchall())


@pytest.fixture(scope="module", params=_KINDS)
def shop(request: pytest.FixtureRequest) -> tuple[Any, OBQCValidator]:
    item_type = request.param
    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE orders (order_id INTEGER, customer_id INTEGER, "
        f"total INTEGER, item_id {item_type})"
    )
    connection.execute(
        "CREATE TABLE order_items (item_id INTEGER, order_id INTEGER, qty INTEGER)"
    )
    connection.execute(
        "INSERT INTO orders VALUES (1, 10, 100, 16777216), (2, 10, 50, 3)"
    )
    connection.execute(
        "INSERT INTO order_items VALUES (16777216, 1, 1), (16777217, 1, 1), "
        "(3, 2, 2)"
    )
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(
        [
            _table(
                "orders",
                ["order_id", "customer_id", "total", "item_id"],
                "order_id",
                {"item_id": item_type},
                [],
            ),
            _table(
                "order_items",
                ["item_id", "order_id", "qty"],
                "item_id",
                {},
                [
                    {
                        "column": "order_id",
                        "referenced_table": "orders",
                        "referenced_column": "order_id",
                    }
                ],
            ),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return connection, validator


@pytest.mark.parametrize("items", list(_ITEMS))
def test_no_total_counted_twice_passes(
    shop: tuple[Any, OBQCValidator], items: str
) -> None:
    connection, validator = shop
    passed = []
    for sql in _queries(items):
        if not _doubled(connection, sql):
            continue
        result = validator.validate(sql, "duckdb")
        if result.is_valid and not result.fan_trap_findings:
            passed.append(sql)
    assert passed == []
