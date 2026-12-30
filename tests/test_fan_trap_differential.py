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
from src.derived_inlining import _at_step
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


#: What a CTE or derived table makes of the lines. Whatever it is called -- a
#: CTE named after the table included -- its rows decide.
_RELATIONS = {
    "filter": "SELECT * FROM main.order_items WHERE qty > 0",
    "one line": "SELECT * FROM main.order_items WHERE item_id = 3",
    # One line a branch, both of one order.
    "union": (
        "SELECT order_id, item_id FROM main.order_items WHERE item_id = 16777216 "
        "UNION ALL "
        "SELECT order_id, item_id FROM main.order_items WHERE item_id = 16777217"
    ),
    "union in parentheses": (
        "SELECT order_id, item_id FROM main.order_items WHERE item_id = 16777216 "
        "UNION ALL (SELECT order_id, item_id FROM main.order_items WHERE item_id = 3 "
        "UNION ALL "
        "SELECT order_id, item_id FROM main.order_items WHERE item_id = 16777217)"
    ),
    # The second branch has a column more, and another order of them.
    "union by name": (
        "SELECT order_id, item_id FROM main.order_items WHERE item_id = 16777216 "
        "UNION ALL BY NAME "
        "SELECT item_id, qty, order_id FROM main.order_items WHERE item_id = 16777217"
    ),
    "union by name, a star": (
        "SELECT order_id FROM main.order_items WHERE item_id = 16777216 "
        "UNION ALL BY NAME SELECT * FROM main.order_items WHERE item_id = 16777217"
    ),
    "asof joined": (
        "SELECT i.order_id, i.item_id FROM main.order_items i ASOF LEFT JOIN "
        "main.orders m ON m.order_id = i.order_id AND m.order_id <= i.item_id"
    ),
    "joined, then tested": (
        "SELECT i.order_id, i.item_id FROM main.order_items i "
        "JOIN main.orders m ON m.order_id = i.order_id "
        "SEMI JOIN main.orders t ON t.order_id = m.order_id"
    ),
    "joined": (
        "SELECT i.order_id, i.item_id FROM main.order_items i "
        "JOIN main.orders m ON m.order_id = i.order_id"
    ),
    "left joined": (
        "SELECT i.order_id, i.item_id FROM main.order_items i "
        "LEFT JOIN main.orders m ON m.order_id = i.order_id"
    ),
    "generated": (
        "SELECT order_id, item_id, UNNEST([1, 2]) AS n FROM main.order_items "
        "WHERE item_id = 3"
    ),
    "joined, generated": (
        "SELECT i.order_id, i.item_id, UNNEST([1, 2]) AS n FROM main.order_items i "
        "JOIN main.orders m ON m.order_id = i.order_id WHERE i.item_id = 3"
    ),
    "joined, generated unnamed": (
        "SELECT i.order_id, i.item_id, UNNEST([i.qty, 2]) FROM main.order_items i "
        "JOIN main.orders m ON m.order_id = i.order_id WHERE i.item_id = 3"
    ),
    "left joined, generated": (
        "SELECT i.order_id, i.item_id, UNNEST([1, 2]) AS n FROM main.order_items i "
        "LEFT JOIN main.orders m ON m.order_id = i.order_id WHERE i.item_id = 3"
    ),
    "columns": "SELECT COLUMNS(*) FROM main.order_items",
    "columns, key replaced": (
        "SELECT COLUMNS(* REPLACE (3 AS item_id)) FROM main.order_items"
    ),
}
_READERS = {
    "comma": "orders o, {} i WHERE i.order_id = o.order_id",
    "comma, first": "{} i, orders o WHERE i.order_id = o.order_id",
    "cross": "orders o CROSS JOIN {} i WHERE i.order_id = o.order_id",
    "on": "orders o JOIN {} i ON i.order_id = o.order_id WHERE TRUE",
    "on a filter": "orders o JOIN {} i ON i.item_id > 0 WHERE i.order_id = o.order_id",
    "left": "orders o LEFT JOIN {} i ON i.order_id = o.order_id WHERE TRUE",
    "right": "{} i RIGHT JOIN orders o ON i.order_id = o.order_id WHERE TRUE",
    "using": "orders o JOIN {} i USING (order_id) WHERE TRUE",
    "before an asof": (
        "orders o JOIN {} i ON i.order_id = o.order_id "
        "ASOF LEFT JOIN orders p ON p.order_id <= o.order_id WHERE TRUE"
    ),
    "after a left": (
        "orders o LEFT JOIN orders p ON p.order_id = o.order_id "
        "JOIN {} i ON i.order_id = o.order_id WHERE TRUE"
    ),
    "unmatched, using": (
        "orders o LEFT JOIN {} i USING (order_id) WHERE i.order_id IS NULL"
    ),
    "unmatched": (
        "orders o LEFT JOIN {} i ON i.order_id = o.order_id WHERE i.order_id IS NULL"
    ),
}


@pytest.mark.parametrize("called", ["order_items", "x", ""])
@pytest.mark.parametrize("relation", list(_RELATIONS))
def test_no_relation_hides_a_total_counted_twice(
    shop: tuple[Any, OBQCValidator], relation: str, called: str
) -> None:
    connection, validator = shop
    body = _RELATIONS[relation]
    with_ = f"WITH {called} AS ({body}) " if called else ""
    passed = []
    ran = 0
    for reader, (more, group) in itertools.product(
        _READERS.values(),
        [("", ""), (" AND i.item_id = 3", ""), ("", " GROUP BY i.item_id")],
    ):
        sql = (
            f"{with_}SELECT 1, SUM(o.total) FROM "
            f"{reader.format(called or f'({body})')}{more}{group}"
        )
        doubled = _doubled(connection, sql)
        ran += doubled is not None
        if doubled:
            result = validator.validate(sql, "duckdb")
            if result.is_valid and not result.fan_trap_findings:
                passed.append(sql)
    assert passed == []
    assert ran == 3 * len(_READERS)


@pytest.mark.parametrize(
    "lines",
    [
        "order_items",
        "(SELECT order_id FROM order_items WHERE qty > 1)",
        "(SELECT * FROM order_items)",
    ],
)
@pytest.mark.parametrize("measure", ["SUM(o.total)", "COUNT(*)"])
@pytest.mark.parametrize(
    "reader",
    [
        "orders o LEFT JOIN {} i ON i.order_id = o.order_id",
        "{} i RIGHT JOIN orders o ON i.order_id = o.order_id",
        "orders o LEFT JOIN {} i USING (order_id)",
        "{} i RIGHT JOIN orders o USING (order_id)",
    ],
)
def test_a_total_of_the_unmatched_orders_passes(
    shop: tuple[Any, OBQCValidator], lines: str, measure: str, reader: str
) -> None:
    """Each order without a line, once: no fan-trap, not even a warning."""
    _, validator = shop
    sql = f"SELECT {measure} FROM {reader.format(lines)} WHERE i.order_id IS NULL"
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and not result.fan_trap_findings, sql
    # Of a column a matched line may leave empty, it says nothing.
    kept = sql.replace("i.order_id IS NULL", "i.qty IS NULL")
    if measure != "COUNT(*)" and "SELECT order_id" not in lines:
        assert validator.validate(kept, "duckdb").fan_trap_findings, kept


def test_a_branch_keeps_its_own_rows_once(shop: tuple[Any, OBQCValidator]) -> None:
    """The line's own quantity, each branch's rows summed once: no other
    branch repeats them."""
    _, validator = shop
    sql = (
        "SELECT o.order_id, SUM(i.qty) FROM (SELECT * FROM order_items WHERE qty = 1 "
        "UNION ALL SELECT * FROM order_items WHERE qty = 2) i "
        "JOIN orders o ON o.order_id = i.order_id GROUP BY o.order_id"
    )
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and not result.fan_trap_findings


_TWO_LINES = (
    "SELECT {} AS source, order_id FROM order_items WHERE item_id = 16777216 "
    "UNION ALL SELECT {}, order_id FROM order_items WHERE item_id = 16777217"
)


@pytest.mark.parametrize(
    ("labels", "outputs", "tail", "passes"),
    [
        (("'web'", "'store'"), "i.source, ", "GROUP BY i.source", True),
        (("'web'", "'store'"), "i.source, ", "GROUP BY 1", True),
        (("'web'", "'store'"), "i.source, ", "GROUP BY ALL", True),
        (("'web'", "'store'"), "", "WHERE i.source = 'web'", True),
        (("1", "2"), "i.source, ", "GROUP BY i.source", True),
        # One label, one a collation may take for the other, or none read.
        (("'web'", "'web'"), "i.source, ", "GROUP BY i.source", False),
        (("'web'", "'WEB '"), "i.source, ", "GROUP BY i.source", False),
        (("'web'", "'store'"), "", "", False),
        (("'web'", "'store'"), "", "WHERE i.source <> 'x'", False),
    ],
)
def test_a_label_tells_the_branches_of_a_union_apart(
    shop: tuple[Any, OBQCValidator],
    labels: tuple[str, str],
    outputs: str,
    tail: str,
    passes: bool,
) -> None:
    """Two lines of one order, each in a branch: once per label."""
    _, validator = shop
    sql = (
        f"SELECT {outputs}SUM(o.total) FROM orders o "
        f"JOIN ({_TWO_LINES.format(*labels)}) i ON i.order_id = o.order_id {tail}"
    )
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


def test_where_is_read_as_the_join_it_completes(
    shop: tuple[Any, OBQCValidator],
) -> None:
    """The sketch correlates its EXISTS, and COUNT(*) is warned of."""
    _, validator = shop
    joined = "orders o JOIN order_items i ON i.qty > 1 WHERE i.order_id = o.order_id"
    (finding,) = validator.validate(
        f"SELECT SUM(o.total) FROM {joined}", "duckdb"
    ).fan_trap_findings
    sketch = finding["example"]["sql"]
    assert "order_items.qty > 1 AND order_items.order_id = orders.order_id" in sketch
    counted = validator.validate(f"SELECT COUNT(*) FROM {joined}", "duckdb")
    assert [f["kind"] for f in counted.fan_trap_findings] == [
        "row_count_across_fan_out"
    ]


def test_where_ties_the_later_of_two_joins(shop: tuple[Any, OBQCValidator]) -> None:
    """Each order meets one line, by the ASOF join: the join before it, one to
    one, is not tied to the lines."""
    connection, validator = shop
    sql = (
        "SELECT SUM(o.total) FROM orders p JOIN orders o ON o.order_id = p.order_id "
        "ASOF JOIN order_items i ON i.qty <= p.total WHERE i.order_id = o.order_id"
    )
    assert _doubled(connection, sql.replace("SELECT SUM", "SELECT 1, SUM")) is False
    result = validator.validate(sql, "duckdb")
    assert result.is_valid and not result.fan_trap_findings


def test_an_anti_join_reads_the_column_it_compares(
    shop: tuple[Any, OBQCValidator],
) -> None:
    """The RIGHT join compares z's order_id, not i's: NULL in matched rows too."""
    connection, validator = shop
    sql = (
        "SELECT 1, SUM(o.total) FROM order_items z "
        "LEFT JOIN (SELECT order_id FROM order_items WHERE qty > 99) i "
        "USING (order_id) RIGHT JOIN orders o USING (order_id) "
        "WHERE i.order_id IS NULL"
    )
    assert _doubled(connection, sql)
    assert not validator.validate(sql, "duckdb").is_valid


@pytest.mark.parametrize(
    ("outputs", "tail"),
    [
        ("CAST(i.source AS INTEGER) AS s, ", "GROUP BY CAST(i.source AS INTEGER)"),
        ("CAST(i.source AS INTEGER) AS s, ", "GROUP BY ALL"),
        ("CAST(CAST(i.source AS INTEGER) AS TEXT) AS s, ", "GROUP BY 1"),
        ("1, ", "WHERE i.source = 1"),
        ("1, ", "WHERE i.source = i.source"),
        # Another union's branch: its next one returns the other label.
        (
            "1, ",
            "CROSS JOIN (SELECT '01' AS t UNION ALL SELECT '1') u "
            "WHERE i.source = u.t",
        ),
    ],
)
def test_labels_a_query_makes_one_value_tell_nothing_apart(
    shop: tuple[Any, OBQCValidator], outputs: str, tail: str
) -> None:
    """'01' and '1' are one integer: both branches are in one group."""
    connection, validator = shop
    lines = _TWO_LINES.format("'01'", "'1'")
    sql = (
        f"SELECT {outputs}SUM(o.total) FROM orders o "
        f"JOIN ({lines}) i ON i.order_id = o.order_id {tail}"
    )
    assert _doubled(connection, sql), sql
    assert not validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize("tail", ["GROUP BY CAST(i.source AS TEXT)", "GROUP BY ALL"])
def test_a_label_as_text_still_tells_them_apart(
    shop: tuple[Any, OBQCValidator], tail: str
) -> None:
    _, validator = shop
    lines = _TWO_LINES.format("'01'", "'1'")
    sql = (
        "SELECT CAST(i.source AS TEXT), SUM(o.total) FROM orders o "
        f"JOIN ({lines}) i ON i.order_id = o.order_id {tail}"
    )
    assert validator.validate(sql, "duckdb").is_valid


_NO_KEY = (
    "(SELECT order_id FROM order_items WHERE item_id = 16777216 "
    "UNION ALL BY NAME SELECT item_id FROM order_items WHERE item_id = 16777217)"
)


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        (f"orders o LEFT JOIN {_NO_KEY} i ON i.order_id = o.order_id", True),
        (f"orders o LEFT JOIN {_NO_KEY} i USING (order_id)", True),
        (f"orders o, {_NO_KEY} i WHERE i.order_id = o.order_id", True),
        (f"{_NO_KEY} i RIGHT JOIN orders o ON i.order_id = o.order_id", True),
        (
            f"orders o JOIN (SELECT * FROM {_NO_KEY} n) i ON i.order_id = o.order_id",
            True,
        ),
        # A row without an order is matched here.
        (
            f"orders o JOIN {_NO_KEY} i "
            "ON i.order_id = o.order_id OR i.order_id IS NULL",
            False,
        ),
    ],
)
def test_a_branch_no_join_can_match_repeats_nothing(
    shop: tuple[Any, OBQCValidator], source: str, passes: bool
) -> None:
    """Its order_id, filled in by name, is NULL, which equals none."""
    connection, validator = shop
    sql = f"SELECT 1, SUM(o.total) FROM {source}"
    assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


@pytest.mark.parametrize(
    ("source", "passes"),
    [
        ("orders o LEFT JOIN order_items i USING (order_id) WHERE I.order_id", True),
        ("orders o LEFT JOIN order_items i USING (order_id) WHERE i.item_id", True),
        (
            "order_items i RIGHT JOIN orders o ON i.order_id = o.order_id "
            "WHERE i.item_id",
            True,
        ),
        (
            "orders o LEFT JOIN (SELECT * FROM order_items WHERE qty = 1) i "
            "USING (order_id) WHERE i.item_id",
            True,
        ),
        # No key, a CTE of the table's name, a key an earlier join left NULL.
        (
            "orders o LEFT JOIN (SELECT order_id, NULLIF(qty, 1) AS qty "
            "FROM order_items) i USING (order_id) WHERE i.qty",
            False,
        ),
        (
            "orders o LEFT JOIN (SELECT order_id, NULL AS item_id "
            "FROM order_items) i USING (order_id) WHERE i.item_id",
            False,
        ),
        (
            "order_items z LEFT JOIN order_items i ON i.item_id = z.item_id + 99 "
            "RIGHT JOIN orders o ON o.order_id = z.order_id WHERE i.item_id",
            False,
        ),
    ],
)
def test_a_key_that_is_null_was_not_matched(
    shop: tuple[Any, OBQCValidator], source: str, passes: bool
) -> None:
    connection, validator = shop
    sql = f"SELECT 1, SUM(o.total) FROM {source} IS NULL"
    assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


def test_a_key_that_may_be_null_says_nothing(shop: tuple[Any, OBQCValidator]) -> None:
    """BigQuery enforces no primary key, and compares an alias as written."""
    _, validator = shop
    sql = (
        "SELECT SUM(o.total) FROM orders o LEFT JOIN order_items i "
        "ON i.order_id = o.order_id WHERE i.item_id IS NULL"
    )
    assert validator.validate(sql, "postgres").is_valid
    assert not validator.validate(sql, "bigquery").is_valid


@pytest.mark.parametrize(
    "test",
    [
        "CAST(i.order_id AS BIGINT) = o.order_id",
        "i.order_id IS NOT DISTINCT FROM o.order_id",
        "i.order_id + 0 = o.order_id",
        "i.order_id - o.order_id = 0",
        "i.order_id BETWEEN o.order_id AND o.order_id",
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        "orders o JOIN order_items i ON i.qty > 0 WHERE {}",
        "orders o LEFT JOIN order_items i ON i.qty > 0 WHERE {}",
        "orders o, order_items i WHERE {}",
        "orders o JOIN (SELECT * FROM order_items WHERE qty > 0) i ON TRUE WHERE {}",
    ],
)
def test_any_test_in_where_ties_a_join_as_in_on(
    shop: tuple[Any, OBQCValidator], source: str, test: str
) -> None:
    connection, validator = shop
    sql = f"SELECT 1, SUM(o.total) FROM {source.format(test)}"
    assert _doubled(connection, sql), sql
    assert not validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    ("beside", "passes"),
    [
        ("0::FLOAT AS item_id", False),
        ("NULL::FLOAT AS item_id", False),
        ("sin(0) AS item_id", False),
        ("0 AS item_id", True),
        ("NULL AS item_id", True),
        ("0::BIGINT AS item_id", True),
    ],
)
@pytest.mark.parametrize(
    ("outputs", "tail"),
    [("i.item_id, ", "GROUP BY i.item_id"), ("1, ", "WHERE i.item_id = 16777217")],
)
def test_a_union_casts_a_column_to_the_type_of_all_its_branches(
    shop: tuple[Any, OBQCValidator], beside: str, passes: bool, outputs: str, tail: str
) -> None:
    """A branch no join matches still makes two integer keys one FLOAT."""
    connection, validator = shop
    sql = (
        f"SELECT {outputs}SUM(o.total) FROM orders o JOIN (SELECT order_id, item_id "
        f"FROM order_items UNION ALL BY NAME SELECT {beside}) i "
        f"ON i.order_id = o.order_id {tail}"
    )
    if "sin" not in beside:  # a DOUBLE keeps these two keys apart
        assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


def test_a_branch_s_own_rows_are_cast_too(shop: tuple[Any, OBQCValidator]) -> None:
    connection, validator = shop
    sql = (
        "SELECT item_id, SUM(o.total) FROM (SELECT o.order_id, o.total, i.item_id "
        "FROM orders o JOIN order_items i ON i.order_id = o.order_id "
        "UNION ALL SELECT 9, 0, 0::FLOAT) o GROUP BY item_id"
    )
    assert _doubled(connection, sql)
    assert not validator.validate(sql, "duckdb").is_valid


@pytest.mark.parametrize(("unread", "passes"), [("NULL", True), ("5", False)])
def test_labels_beside_another_type_are_not_trusted(
    shop: tuple[Any, OBQCValidator], unread: str, passes: bool
) -> None:
    """Beside a number, a database may read '01' and '1' as one."""
    _, validator = shop
    lines = _TWO_LINES.format("'01'", "'1'")
    sql = (
        "SELECT i.source, SUM(o.total) FROM orders o "
        f"JOIN ({lines} UNION ALL SELECT {unread}, NULL) i "
        "ON i.order_id = o.order_id GROUP BY i.source"
    )
    assert validator.validate(sql, "duckdb").is_valid is passes


@pytest.mark.parametrize(
    ("table", "passes"),
    [
        ("order_items", True),
        ("main.order_items", True),
        ("memory.main.order_items", True),
        ("legacy.order_items", False),
        ("(SELECT * FROM legacy.order_items)", False),
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN {} i "
        "ON i.order_id = o.order_id WHERE i.item_id IS NULL",
        "SELECT i.item_id, SUM(o.total) FROM orders o LEFT JOIN {} i "
        "ON i.order_id = o.order_id GROUP BY i.item_id",
    ],
)
def test_a_key_is_its_own_schema_s_alone(
    shop: tuple[Any, OBQCValidator], query: str, table: str, passes: bool
) -> None:
    """The ontology describes main.order_items, not legacy's."""
    connection, validator = shop
    cursor = connection.cursor()
    cursor.execute("CREATE SCHEMA IF NOT EXISTS legacy")
    cursor.execute(
        "CREATE OR REPLACE TABLE legacy.order_items AS SELECT * FROM "
        "(VALUES (NULL::INTEGER, 1, 1), (NULL, 1, 1)) t(item_id, order_id, qty)"
    )
    validator.note_catalog("memory")
    sql = query.format(table)
    assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


@pytest.mark.parametrize(
    ("source", "column", "passes"),
    [
        ("orders o LEFT JOIN order_items i USING (order_id)", "qty", False),
        ("orders o LEFT JOIN customers_lines i USING (order_id)", "line_id", True),
    ],
)
def test_a_bare_key_is_read_from_the_table_that_has_it(
    source: str, column: str, passes: bool
) -> None:
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    key = [
        {
            "column": "order_id",
            "referenced_table": "orders",
            "referenced_column": "order_id",
        }
    ]
    generator.generate_from_schema(
        [
            _table("orders", ["order_id", "total"], "order_id", {}, []),
            _table("order_items", ["item_id", "order_id", "qty"], "item_id", {}, key),
            _table("customers_lines", ["line_id", "order_id"], "line_id", {}, key),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    sql = f"SELECT SUM(o.total) FROM {source} WHERE {column} IS NULL"
    assert validator.validate(sql, "duckdb").is_valid is passes


@pytest.mark.parametrize(
    "source",
    [
        "orders p ON p.order_id = o.order_id JOIN order_items i "
        "ON i.qty > 0 WHERE i.qty - i.qty + 1 = p.order_id AND {}",
        "orders p ON p.order_id = o.order_id JOIN order_items i "
        "ON i.qty <= p.order_id WHERE {}",
    ],
)
def test_a_third_table_hides_no_range(
    shop: tuple[Any, OBQCValidator], source: str
) -> None:
    """An equality with another table says nothing of the orders' range."""
    connection, validator = shop
    test = "i.order_id BETWEEN o.order_id AND o.order_id"
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN {source.format(test)}"
    assert _doubled(connection, sql)
    assert not validator.validate(sql, "duckdb").is_valid


def test_a_range_beside_a_join_by_key_repeats_nothing(
    shop: tuple[Any, OBQCValidator],
) -> None:
    _, validator = shop
    sql = (
        "SELECT 1, SUM(i.qty) FROM orders o JOIN order_items i "
        "ON i.order_id = o.order_id JOIN order_items z ON z.item_id = i.item_id "
        "WHERE z.qty < o.total"
    )
    assert validator.validate(sql, "duckdb").is_valid


def test_a_key_is_its_own_database_s_alone(shop: tuple[Any, OBQCValidator]) -> None:
    """An attached database has a schema called main too."""
    connection, validator = shop
    cursor = connection.cursor()
    cursor.execute("ATTACH IF NOT EXISTS ':memory:' AS archive")
    cursor.execute(
        "CREATE OR REPLACE TABLE archive.main.order_items AS SELECT * FROM "
        "(VALUES (NULL::INTEGER, 1, 1), (NULL, 1, 1)) t(item_id, order_id, qty)"
    )
    sql = (
        "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN {}.main.order_items i "
        "ON i.order_id = o.order_id WHERE i.item_id IS NULL"
    )
    assert _doubled(connection, sql.format("archive"))
    validator.note_catalog("memory")
    assert not validator.validate(sql.format("archive"), "duckdb").is_valid
    assert validator.validate(sql.format("Memory"), "duckdb").is_valid
    # DuckDB reads one part as a database too: its main schema's table.
    short = sql.replace(".main.", ".")
    assert validator.validate(short.format("memory"), "duckdb").is_valid
    assert not validator.validate(short.format("archive"), "duckdb").is_valid
    # Not known: a name that states any is vouched for by nothing.
    validator.note_catalog(None)
    assert not validator.validate(sql.format("memory"), "duckdb").is_valid


@pytest.fixture(scope="module")
def typed() -> tuple[Any, OBQCValidator]:
    """Orders with a nullable unique key, decimal line keys, and text keys."""
    connection = duckdb.connect()
    connection.execute("""
        CREATE TABLE codes (id INTEGER PRIMARY KEY, code VARCHAR UNIQUE, credit INT);
        INSERT INTO codes VALUES (1, 'a', 5), (2, NULL, 6), (3, NULL, 7);
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, code VARCHAR, total INT);
        INSERT INTO orders VALUES (1, 'a', 30), (2, NULL, 30);
        CREATE TABLE lines (item_id DECIMAL(38,2) PRIMARY KEY, order_id INT, qty INT);
        INSERT INTO lines VALUES (1.01, 1, 1), (1.02, 1, 1), (5, 2, 2);
        CREATE TABLE wide (item_id DECIMAL(38,0) PRIMARY KEY, n INT);
        INSERT INTO wide VALUES (1, 1), (5, 2);
        CREATE TABLE marks (mark_id INTEGER PRIMARY KEY, code VARCHAR);
        INSERT INTO marks VALUES (1, 'a'), (2, NULL);
        CREATE TABLE labels (k VARCHAR COLLATE NOCASE PRIMARY KEY, order_id INT);
        INSERT INTO labels VALUES ('a', 1), ('A', 1), ('b', 2);
        CREATE TABLE notes (note_id INTEGER PRIMARY KEY, k VARCHAR, order_id INT);
        INSERT INTO notes VALUES (1, 'a', 1), (2, 'b', 2)
        """)

    def key(column: str, table: str) -> list[dict[str, str]]:
        return [
            {
                "column": column,
                "referenced_table": table,
                "referenced_column": column,
            }
        ]

    text = {"code": "VARCHAR"}
    of_order = key("order_id", "orders")
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(
        [
            _table("codes", ["id", "code", "credit"], "id", text, []),
            _table(
                "orders",
                ["order_id", "code", "total"],
                "order_id",
                text,
                key("code", "codes"),
            ),
            _table(
                "lines",
                ["item_id", "order_id", "qty"],
                "item_id",
                {"item_id": "DECIMAL(38, 2)"},
                of_order,
            ),
            _table(
                "wide", ["item_id", "n"], "item_id", {"item_id": "DECIMAL(38,0)"}, []
            ),
            _table("marks", ["mark_id", "code"], "mark_id", text, []),
            _table("labels", ["k", "order_id"], "k", {"k": "VARCHAR"}, of_order),
            _table(
                "notes",
                ["note_id", "k", "order_id"],
                "note_id",
                {"k": "VARCHAR"},
                of_order,
            ),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return connection, validator


@pytest.mark.parametrize(
    "source",
    [
        "orders o JOIN codes c ON {}",
        "orders o, codes c WHERE {}",
        "orders o JOIN codes c ON c.credit > 0 WHERE {}",
        "orders o JOIN (SELECT * FROM codes WHERE credit > 0) c ON {}",
    ],
)
def test_two_nulls_match_in_a_null_safe_join(
    typed: tuple[Any, OBQCValidator], source: str
) -> None:
    """A UNIQUE column holds several NULLs: an order without a code meets each."""
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM {source}"
    plain = sql.format("c.code = o.code")
    assert not _doubled(connection, plain)
    assert validator.validate(plain, "duckdb").is_valid
    safe = sql.format("c.code IS NOT DISTINCT FROM o.code")
    assert _doubled(connection, safe)
    assert not validator.validate(safe, "duckdb").is_valid


@pytest.fixture(scope="module")
def keyed(typed: tuple[Any, OBQCValidator]) -> tuple[Any, OBQCValidator]:
    """The same database, its orders referencing codes by primary key."""
    text = {"code": "VARCHAR"}
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(
        [
            _table("codes", ["id", "code", "credit"], "id", text, []),
            _table("marks", ["mark_id", "code"], "mark_id", text, []),
            _table(
                "orders",
                ["order_id", "code", "total"],
                "order_id",
                text,
                [
                    {
                        "column": "order_id",
                        "referenced_table": "codes",
                        "referenced_column": "id",
                    }
                ],
            ),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return typed[0], validator


NULL_SAFE = "c.code IS NOT DISTINCT FROM o.code"


@pytest.mark.parametrize(
    "condition",
    [
        "CAST(c.code AS VARCHAR) IS NOT DISTINCT FROM o.code",
        "TRY_CAST(c.code AS VARCHAR) IS NOT DISTINCT FROM CAST(o.code AS VARCHAR)",
        f"({NULL_SAFE}) IS TRUE",
        f"({NULL_SAFE}) = TRUE",
        f"({NULL_SAFE}) IS NOT FALSE",
        f"COALESCE({NULL_SAFE}, FALSE)",
        f"CASE WHEN {NULL_SAFE} THEN TRUE ELSE FALSE END",
        "NOT (c.code IS DISTINCT FROM o.code)",
        "COALESCE(c.code, '~') = COALESCE(o.code, '~')",
        "c.code = o.code OR (c.code IS NULL AND o.code IS NULL)",
        "(c.code = o.code) IS NOT FALSE",
    ],
)
@pytest.mark.parametrize(
    "source", ["orders o JOIN codes c ON", "orders o, codes c WHERE"]
)
def test_two_nulls_match_however_it_is_written(
    typed: tuple[Any, OBQCValidator], source: str, condition: str
) -> None:
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM {source} {condition}"
    assert _doubled(connection, sql), sql
    assert not validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    ("beside", "passes"),
    [
        ("c.code IS NOT NULL", True),
        ("NOT o.code IS NULL", True),
        ("o.code = 'a'", True),
        ("c.code IN ('a', 'b')", True),
        ("c.credit > 0", False),
        ("(c.code IS NOT NULL OR c.credit > 0)", False),
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "orders o JOIN codes c ON {0} WHERE {1}",
        "orders o JOIN codes c ON {0} AND {1}",
        "orders o LEFT JOIN codes c ON {0} AND {1}",
        "orders o, codes c WHERE {0} AND {1}",
    ],
)
def test_what_no_null_passes_leaves_a_null_safe_join_one_match(
    typed: tuple[Any, OBQCValidator], query: str, beside: str, passes: bool
) -> None:
    connection, validator = typed
    sql = "SELECT 1, SUM(o.total) FROM " + query.format(NULL_SAFE, beside)
    assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


@pytest.mark.parametrize(
    "rest",
    [
        # An outer join keeps the rows its condition refuses.
        "LEFT JOIN codes d ON d.id = o.order_id AND c.code IS NOT NULL",
        # Another reference to the table is not the one joined.
        "JOIN codes d ON d.id = 1 AND d.code IS NOT NULL",
    ],
)
def test_a_filter_elsewhere_does_not_keep_nulls_apart(
    typed: tuple[Any, OBQCValidator], rest: str
) -> None:
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN codes c ON {NULL_SAFE} {rest}"
    assert _doubled(connection, sql), sql
    assert not validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    "source",
    [
        "orders o, codes c, lines i WHERE c.id = o.order_id AND i.item_id = c.id AND",
        "orders o JOIN codes c ON c.id = o.order_id "
        "JOIN lines i ON i.item_id = c.id WHERE",
        "orders o JOIN codes c ON c.id = o.order_id "
        "JOIN lines i ON i.qty > 0 WHERE i.item_id = c.id AND",
    ],
)
def test_a_range_beside_a_primary_key_join_repeats_nothing(
    typed: tuple[Any, OBQCValidator], source: str
) -> None:
    """Read alike in a comma join and in one with an ON."""
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM {source} i.qty <= o.total"
    assert not _doubled(connection, sql)
    assert validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    ("condition", "doubled"),
    [
        ("COALESCE(c.code, o.code) = o.code", True),
        ("c.code = o.code OR c.code IS NULL", True),
        ("COALESCE(c.code, 'a') = o.code", True),
        ("COALESCE(c.code, o.code) = o.code AND c.code IS NOT NULL", False),
        # No NULL stands for 'a' here.
        ("COALESCE(c.code, '~') = COALESCE(o.code, '~') AND o.code = 'a'", False),
        ("COALESCE(c.code, '~') = COALESCE(o.code, '~') AND o.code IN ('a')", False),
    ],
)
def test_a_code_may_match_every_missing_one(
    typed: tuple[Any, OBQCValidator], condition: str, doubled: bool
) -> None:
    """An order that has a code is paired with each customer without one."""
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN codes c ON {condition}"
    assert bool(_doubled(connection, sql)) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


def test_a_code_may_match_every_missing_one_in_a_comma_join(
    typed: tuple[Any, OBQCValidator],
) -> None:
    connection, validator = typed
    sql = (
        "SELECT 1, SUM(o.total) FROM orders o, codes c "
        "WHERE (c.code = o.code OR c.code IS NULL)"
    )
    assert _doubled(connection, sql)
    result = validator.validate(sql, "duckdb")
    assert not result.is_valid and result.fan_trap_findings
    assert validator.validate(sql + " AND c.code IS NOT NULL", "duckdb").is_valid


@pytest.mark.parametrize(
    ("query", "doubled"),
    [
        ("orders o JOIN marks m USING (code) JOIN codes c ON {}", False),
        ("orders o NATURAL JOIN marks m JOIN codes c ON {}", False),
        ("orders o SEMI JOIN marks m USING (code) JOIN codes c ON {}", False),
        ("orders o SEMI JOIN marks m ON m.code = o.code JOIN codes c ON {}", False),
        ("orders o JOIN codes c ON {} SEMI JOIN marks m ON m.code = c.code", False),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT 1 FROM marks m WHERE m.code = o.code)",
            False,
        ),
        # The name of a SEMI join's relation is free again after it.
        (
            "marks m SEMI JOIN codes o ON o.id > 0 JOIN orders o "
            "ON o.order_id = m.mark_id AND o.code IS NOT NULL JOIN codes c ON {}",
            False,
        ),
        (
            "marks m SEMI JOIN labels o ON o.k = m.code OR m.mark_id = 2 JOIN orders o "
            "ON o.order_id = m.mark_id JOIN codes c ON {}",
            True,
        ),
        (
            "marks m SEMI JOIN codes o ON o.code = 'a' JOIN orders o "
            "ON o.order_id = m.mark_id JOIN codes c ON {}",
            True,
        ),
        # These return a row though nothing matches.
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT HISTOGRAM(m.code) FROM marks m WHERE m.code = o.code)",
            True,
        ),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT 1 FROM marks m WHERE m.code = o.code ORDER BY COUNT(*))",
            True,
        ),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT * EXCLUDE (mark_id) REPLACE (COUNT(*) AS code) FROM marks m WHERE m.code = o.code)",
            True,
        ),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT 1 FROM marks m WHERE m.code = o.code LIMIT 1)",
            False,
        ),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT DISTINCT m.code FROM marks m WHERE m.code = o.code)",
            False,
        ),
        # These keep an order without a code.
        ("orders o LEFT JOIN marks m USING (code) JOIN codes c ON {}", True),
        ("orders o ANTI JOIN marks m USING (code) JOIN codes c ON {}", True),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT COUNT(*) FROM marks m WHERE m.code = o.code)",
            True,
        ),
        (
            "orders o JOIN codes c ON {} WHERE EXISTS "
            "(SELECT 1 FROM marks o WHERE o.code = 'a')",
            True,
        ),
    ],
)
def test_a_join_by_code_keeps_no_row_without_one(
    typed: tuple[Any, OBQCValidator], query: str, doubled: bool
) -> None:
    connection, validator = typed
    sql = "SELECT 1, SUM(o.total) FROM " + query.format(NULL_SAFE)
    assert bool(_doubled(connection, sql)) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


@pytest.mark.parametrize(
    ("beside", "passes"),
    [
        # Under transform_null_in, NULL is in a list that has it and not in
        # one that has none.
        ("c.code IN ('a', NULL)", False),
        ("c.code NOT IN ('x', 'y')", False),
        ("c.code IN ('a', 'b')", True),
        ("c.code IS NOT NULL", True),
    ],
)
def test_clickhouse_may_take_null_for_a_value(
    typed: tuple[Any, OBQCValidator], beside: str, passes: bool
) -> None:
    _, validator = typed
    sql = (
        f"SELECT SUM(o.total) FROM orders o JOIN codes c ON {NULL_SAFE} WHERE {beside}"
    )
    assert validator.validate(sql, "clickhouse").is_valid is passes
    assert validator.validate(sql, "duckdb").is_valid


def test_a_sketch_keeps_a_null_safe_equality(typed: tuple[Any, OBQCValidator]) -> None:
    _, validator = typed
    (finding,) = validator.validate(
        "SELECT SUM(c.credit) FROM codes c "
        "JOIN orders o ON c.code IS NOT DISTINCT FROM o.code",
        "duckdb",
    ).fan_trap_findings
    assert "codes.code IS NOT DISTINCT FROM orders.code" in finding["example"]["sql"]


@pytest.mark.parametrize(
    ("beside", "passes"),
    [
        ("SELECT 0::DECIMAL(38,0) AS item_id", False),
        ("SELECT item_id FROM wide", False),
        ("SELECT 0::DECIMAL(38,2) AS item_id", True),
        ("SELECT 0::DECIMAL(10,1) AS item_id", True),
        ("SELECT 0 AS item_id", True),
    ],
)
def test_a_decimal_too_wide_for_another_is_rounded(
    typed: tuple[Any, OBQCValidator], beside: str, passes: bool
) -> None:
    """DECIMAL(38,2) beside DECIMAL(38,0) is DECIMAL(38,0): 1.01 and 1.02 are 1."""
    connection, validator = typed
    sql = (
        "SELECT i.item_id, SUM(o.total) FROM orders o JOIN (SELECT order_id, item_id "
        f"FROM lines UNION ALL BY NAME {beside}) i ON i.order_id = o.order_id "
        "GROUP BY i.item_id"
    )
    assert bool(_doubled(connection, sql)) is not passes, sql
    assert validator.validate(sql, "duckdb").is_valid is passes, sql


@pytest.mark.parametrize(
    "sql",
    [
        # Two keys, 'a' and 'A', equal one text.
        "SELECT 1, SUM(o.total) FROM orders o JOIN notes n ON n.order_id = o.order_id "
        "JOIN labels l ON l.k = n.k "
        "WHERE l.order_id BETWEEN o.order_id AND o.order_id",
        # l.item_id is the quantity.
        "SELECT 1, SUM(o.total) FROM orders o JOIN notes n ON n.order_id = o.order_id "
        "JOIN lines l(line, order_id, item_id) ON l.item_id = n.note_id "
        "WHERE l.order_id BETWEEN o.order_id AND o.order_id",
    ],
)
def test_a_range_beside_what_is_no_key_ties(
    typed: tuple[Any, OBQCValidator], sql: str
) -> None:
    connection, validator = typed
    assert _doubled(connection, sql), sql
    assert not validator.validate(sql, "duckdb").is_valid, sql


def test_a_range_ties_a_table_that_is_itself_added_up(
    typed: tuple[Any, OBQCValidator],
) -> None:
    """Joined by its key, an order is met by each of its lines' rows."""
    connection, validator = typed
    sql = (
        "SELECT SUM(o.total) FROM lines i JOIN notes n ON n.order_id = i.order_id "
        "JOIN orders o ON o.order_id = n.note_id WHERE i.order_id <= o.order_id"
    )
    assert connection.execute(sql).fetchone()[0] > 60
    assert not validator.validate(sql, "duckdb").is_valid


@pytest.mark.parametrize(
    "name", [None, "shop.duckdb", "My-Shop.v2.db", "temp.duckdb", "main.db"]
)
async def test_obqc_is_told_the_database_connected_to(
    tmp_path: Any, name: str | None
) -> None:
    """As DuckDB calls it, through the lookup each query's validator comes from."""
    from types import SimpleNamespace

    from sqlalchemy import text

    from src.database_manager import DatabaseManager
    from src.handlers import query

    path = str(tmp_path / name) if name else ":memory:"
    manager = DatabaseManager()
    assert manager.connect_duckdb(path, read_only=False)
    try:
        with manager.engine.connect() as connection:
            (current,) = connection.execute(text("SELECT current_database()")).one()
        assert manager.current_catalog() == current
        assert current != "temp"  # the catalog of temporary tables
        validator = OBQCValidator()
        services = SimpleNamespace(
            provides=lambda _name: False,
            get_session_obqc_validator=lambda _ctx: validator,
        )
        assert await query._obqc_validator(None, services, manager, None) is validator
        assert validator._catalog == current.lower()
    finally:
        manager.disconnect()


@pytest.mark.parametrize(
    ("info", "catalog"),
    [
        ({"type": "postgresql", "database": "shop"}, "shop"),
        (
            {"type": "bigquery", "project_id": "my-project", "dataset": "d"},
            "my-project",
        ),
        ({"type": "databricks", "catalog": "main", "schema": "s"}, "main"),
        ({"type": "mysql", "database": "shop"}, None),
        # DuckDB is asked, on connecting.
        ({"type": "duckdb", "database_path": "/data/temp.duckdb"}, None),
        ({}, None),
    ],
)
def test_the_catalog_a_connection_names(
    info: dict[str, Any], catalog: str | None
) -> None:
    from src.database_manager import DatabaseManager

    manager = DatabaseManager()
    manager.connection_info = info
    assert manager.current_catalog() == catalog


NUM = "c.num IS NOT DISTINCT FROM o.num"


@pytest.fixture(scope="module")
def numbered() -> tuple[Any, OBQCValidator]:
    """Orders referencing a nullable unique number: a REAL, and an INTEGER."""
    connection = duckdb.connect()
    connection.execute("""
        CREATE TABLE refs (id INTEGER PRIMARY KEY, near REAL UNIQUE, num INT UNIQUE,
                           day DATE UNIQUE);
        INSERT INTO refs VALUES (1, 5, 1, '2026-01-01'), (2, NULL, NULL, NULL),
                                (3, NULL, NULL, NULL);
        CREATE TABLE orders (order_id INTEGER PRIMARY KEY, near REAL, num INT,
                             total INT, day DATE);
        INSERT INTO orders VALUES (1, 16777216, 1, 30, '2026-01-01'),
                                  (2, NULL, NULL, 30, NULL)
        """)

    def of(column: str) -> dict[str, str]:
        return {
            "column": column,
            "referenced_table": "refs",
            "referenced_column": column,
        }

    types = {"near": "REAL", "day": "DATE"}
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(
        [
            _table("refs", ["id", "near", "num", "day"], "id", types, []),
            _table(
                "orders",
                ["order_id", "near", "num", "total", "day"],
                "order_id",
                types,
                [of("near"), of("num"), of("day")],
            ),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return connection, validator


@pytest.mark.parametrize(
    ("condition", "doubled"),
    [
        ("COALESCE(c.near, 16777217) = o.near AND o.near = 16777216", True),
        ("CAST(o.num AS BIGINT) IS NOT DISTINCT FROM c.num", True),
        (
            "CAST(o.num AS BIGINT) IS NOT DISTINCT FROM c.num AND o.num IS NOT NULL",
            False,
        ),
        (
            "CAST(o.num AS BIGINT) IS NOT DISTINCT FROM c.num AND c.num IS NOT NULL",
            False,
        ),
        (f"{NUM} AND COALESCE(o.num, '2') = '2.0'", True),
        (
            "c.day IS NOT DISTINCT FROM COALESCE(o.day, TRY_CAST('20260131' AS DATE))",
            True,
        ),
        (
            "c.day IS NOT DISTINCT FROM COALESCE(o.day, TRY_CAST('2026-W05-6' AS DATE))",
            True,
        ),
        (
            "c.day IS NOT DISTINCT FROM COALESCE(o.day, TRY_CAST('1900-01-01' AS DATE))",
            False,
        ),
        (
            "c.day IS NOT DISTINCT FROM COALESCE(o.day, TRY_CAST('9999-12-31' AS DATE))",
            False,
        ),
        (f"{NUM} AND o.num <> ALL ([]::INTEGER[])", True),
        (f"{NUM} AND o.num <> ALL ([8, 9])", False),
        (f"{NUM} AND o.num <> ALL (SELECT 8)", False),
        (f"{NUM} AND o.num >= ALL (SELECT MAX(r.num) FROM refs r)", False),
        (f"{NUM} AND NOT (o.num = ANY ([8, 9]))", False),
        (f"{NUM} AND o.num NOT IN (SELECT 8)", False),
        (f"{NUM} AND o.num NOT IN ((SELECT 8) LIMIT 1)", False),
        (f"{NUM} AND o.num NOT IN (SELECT 8 ORDER BY UNNEST([]::INT[]))", True),
        (f"{NUM} AND o.num <> ALL ((SELECT 8) ORDER BY UNNEST([]::INT[]))", True),
        (
            f"{NUM} AND o.num NOT IN (SELECT DISTINCT ON (UNNEST([]::INT[])) 8)",
            True,
        ),
        (f"{NUM} AND o.num NOT IN ((SELECT 8) LIMIT 0)", True),
        (f"{NUM} AND o.num NOT IN ((SELECT 8) OFFSET 1)", True),
        (f"{NUM} AND o.num <> ALL (((SELECT 8) LIMIT 0))", True),
        (f"{NUM} AND o.num <> ALL ([x for x in [8] if x > 9])", True),
        (f"{NUM} AND o.num <> ALL ((SELECT 2 WHERE FALSE))", True),
        (f"{NUM} AND o.num = ANY (SELECT 1)", False),
        (f"{NUM} AND o.num = SOME ([1, 2])", False),
        (
            "c.day IS NOT DISTINCT FROM COALESCE(o.day, TRY_CAST('2026-01-31' AS DATE))",
            False,
        ),
        (
            "COALESCE(c.day, '2026-01-01') = '2026-1-1' AND c.day IS NOT DISTINCT FROM "
            "o.day",
            True,
        ),
        (f"{NUM} AND o.num IS NOT DISTINCT FROM 1", False),
        ("COALESCE(o.num, 0) IS NOT DISTINCT FROM c.num", False),
        ("o.num + 0 IS NOT DISTINCT FROM c.num AND o.num IS NOT NULL", False),
    ],
)
def test_a_number_is_compared_as_the_type_it_has(
    numbered: tuple[Any, OBQCValidator], condition: str, doubled: bool
) -> None:
    connection, validator = numbered
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN refs c ON {condition}"
    assert bool(_doubled(connection, sql)) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


OWN_KEY = "c.id = o.order_id"


@pytest.mark.parametrize(
    "condition",
    [
        f"{OWN_KEY} OR c.credit > 0",
        f"({OWN_KEY} AND c.credit > 0) OR c.credit > 5",
        f"{OWN_KEY} OR c.id = o.total - 28",
        "c.id >= o.order_id",
        "c.id <> o.order_id",
        "c.id BETWEEN o.order_id AND o.order_id + 1",
        "c.id IN (o.order_id, 3)",
        f"NOT ({OWN_KEY})",
        f"CASE WHEN {OWN_KEY} THEN 1 WHEN c.credit > 5 THEN 1 ELSE 0 END = 1",
        f"({OWN_KEY} OR c.credit > 0) IS TRUE",
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        "orders o JOIN codes c ON {}",
        "orders o, codes c WHERE ({})",
        "orders o LEFT JOIN codes c ON {}",
        "codes c JOIN orders o ON {}",
        "orders o JOIN (SELECT * FROM codes WHERE credit > 0) c ON {}",
    ],
)
def test_a_condition_wider_than_the_key_repeats_rows(
    keyed: tuple[Any, OBQCValidator], source: str, condition: str
) -> None:
    """A primary key pairs a row with one other, unless something beside it holds."""
    connection, validator = keyed
    sql = "SELECT 1, SUM(o.total) FROM " + source.format(condition)
    assert _doubled(connection, sql), sql
    result = validator.validate(sql, "duckdb")
    assert not result.is_valid and result.fan_trap_findings, sql


@pytest.mark.parametrize(
    "condition",
    [
        f"{OWN_KEY} AND (c.credit > 0 OR o.total > 0)",
        f"({OWN_KEY} AND c.credit > 5) OR ({OWN_KEY} AND o.total > 0)",
        f"({OWN_KEY} OR c.credit > 0) AND c.id = 2",
        f"({OWN_KEY} OR c.credit > 0) AND c.id = o.order_id + 1",
        f"{OWN_KEY} OR FALSE",
        "NOT (c.id <> o.order_id)",
        "c.id >= o.order_id AND c.id <= o.order_id",
        "c.id BETWEEN o.order_id AND o.order_id",
        "c.id IN (o.order_id)",
        "(c.id, 1) = (o.order_id, 1)",
        "CAST(c.id AS VARCHAR) = CAST(o.order_id AS VARCHAR)",
        "COALESCE(c.id, 0) = COALESCE(o.order_id, 0)",
        f"CASE WHEN {OWN_KEY} THEN 1 ELSE 0 END = 1",
        f"({OWN_KEY}) IS TRUE",
    ],
)
def test_a_condition_no_wider_than_the_key_passes(
    keyed: tuple[Any, OBQCValidator], condition: str
) -> None:
    connection, validator = keyed
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN codes c ON {condition}"
    assert not _doubled(connection, sql), sql
    assert validator.validate(sql, "duckdb").is_valid, sql


@pytest.mark.parametrize(
    "sql",
    [
        # WHERE narrows it to the key again.
        "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN codes c "
        f"ON {OWN_KEY} OR c.credit > 0 WHERE {OWN_KEY}",
        # A SEMI join repeats nothing.
        "SELECT 1, SUM(o.total) FROM orders o SEMI JOIN codes c "
        f"ON {OWN_KEY} OR c.credit > 0",
        # Joined by another key; the test only filters.
        "SELECT 1, SUM(o.total) FROM orders o JOIN marks m ON m.mark_id = o.order_id "
        f"JOIN codes c ON c.id = m.mark_id WHERE {OWN_KEY} OR c.credit > 0",
    ],
)
def test_a_wide_condition_that_repeats_nothing_passes(
    keyed: tuple[Any, OBQCValidator], sql: str
) -> None:
    connection, validator = keyed
    assert not _doubled(connection, sql), sql
    assert validator.validate(sql, "duckdb").is_valid, sql


def test_a_wide_condition_is_named_as_the_cause(
    keyed: tuple[Any, OBQCValidator],
) -> None:
    """The ontology has codes on the "one" side: the condition is to blame."""
    _, validator = keyed
    query = f"FROM orders o JOIN codes c ON {OWN_KEY} OR c.credit > 0"
    result = validator.validate(f"SELECT SUM(o.total) {query}", "duckdb")
    (issue,) = [i for i in result.issues if "Fan-trap" in i.message]
    assert "orders.order_id -> codes.id" in issue.message
    assert "many side" not in issue.message
    assert "in every branch of the condition" in (issue.suggestion or "")
    assert not any(key.startswith("_") for key in result.fan_trap_findings[0])
    counted = validator.validate(f"SELECT COUNT(*) {query}", "duckdb")
    assert counted.is_valid
    assert any("whose condition may match" in i.message for i in counted.issues)


@pytest.mark.parametrize(
    ("condition", "doubled"),
    [
        (
            "c.code IS NOT DISTINCT FROM TRIM(o.code, NULLIF(o.code, 'a')) AND o.code IS NOT NULL",
            True,
        ),
        (
            "c.code IS NOT DISTINCT FROM RTRIM(o.code, NULLIF(o.code, 'a')) AND o.code IS NOT NULL",
            True,
        ),
        ("c.code IS NOT DISTINCT FROM TRIM(o.code, ' ') AND o.code <> ''", False),
        (
            f"{NULL_SAFE} AND o.code > ALL (SELECT m.code FROM marks m WHERE FALSE)",
            True,
        ),
    ],
)
def test_a_value_made_null_meets_every_missing_code(
    typed: tuple[Any, OBQCValidator], condition: str, doubled: bool
) -> None:
    connection, validator = typed
    sql = f"SELECT 1, SUM(o.total) FROM orders o JOIN codes c ON {condition}"
    assert bool(_doubled(connection, sql)) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


ONE_LINE = "SELECT order_id FROM main.lines WHERE item_id = 5"
LINES = "SELECT order_id FROM main.lines"
FIRST = "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY order_id) = 1"


@pytest.mark.parametrize(
    ("relation", "doubled"),
    [
        (f"{ONE_LINE} ORDER BY UNNEST(range(qty))", True),
        (f"{ONE_LINE} ORDER BY 1, abs(UNNEST([1, 2])) DESC", True),
        (f"{ONE_LINE} ORDER BY generate_subscripts([1, 2], 1)", True),
        (f"({ONE_LINE}) ORDER BY UNNEST([1, 2])", True),
        (f"(({ONE_LINE} ORDER BY UNNEST([1, 2])))", True),
        (f"SELECT * FROM ({ONE_LINE} ORDER BY UNNEST([1, 2])) z", True),
        (f"SELECT * FROM ({ONE_LINE}) z ORDER BY UNNEST([1, 2])", True),
        (f"SELECT DISTINCT ON (UNNEST([1, 2])) {ONE_LINE[7:]}", True),
        (
            "SELECT l.order_id FROM main.lines l JOIN orders m "
            "ON m.order_id = l.order_id WHERE l.item_id = 5 ORDER BY UNNEST([1, 2])",
            True,
        ),
        (f"({ONE_LINE} ORDER BY UNNEST([1, 2])) UNION ALL {ONE_LINE} AND FALSE", True),
        # What merges rows before they repeat, or beside the generator.
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2])", True),
        (f"SELECT DISTINCT ON (order_id, UNNEST([1, 2])) {LINES[7:]}", True),
        (f"{LINES} GROUP BY order_id ORDER BY UNNEST([7, 7])", True),
        (f"({LINES} GROUP BY order_id) ORDER BY UNNEST([1, 2])", True),
        (f"{LINES} UNION {LINES} ORDER BY UNNEST([1, 2])", True),
        (
            "SELECT MAX(order_id) AS order_id, SUM(qty) AS q FROM main.lines "
            "GROUP BY order_id, UNNEST([1, 2])",
            True,
        ),
        (
            f"SELECT * FROM ({LINES} GROUP BY order_id) z ORDER BY UNNEST([1, 2])",
            True,
        ),
        # In step with a longer list, a shorter one is NULL.
        (f"{LINES} GROUP BY order_id, UNNEST([7, 7]), UNNEST([1])", True),
        (
            f"SELECT DISTINCT ON (order_id, UNNEST([1])) {LINES[7:]} "
            "ORDER BY UNNEST([1, 2])",
            True,
        ),
        (f"{ONE_LINE} ORDER BY UNNEST([]), UNNEST([1, 2])", True),
        # A generator of one value is that value, and still tells rows apart.
        (f"SELECT DISTINCT ON (UNNEST([order_id])) {LINES[7:]}", False),
        (f"SELECT DISTINCT ON (UNNEST([order_id]::INT[])) {LINES[7:]}", False),
        (f"SELECT DISTINCT ON (UNNEST([1])) {LINES[7:]}", False),
        (f"SELECT DISTINCT ON (order_id, UNNEST([7, 7])) {LINES[7:]}", False),
        (f"{LINES} GROUP BY order_id, UNNEST([1])", False),
        (f"{LINES} GROUP BY order_id, UNNEST([order_id, order_id])", False),
        # DISTINCT merges what a sort key or the grouping repeats.
        (f"SELECT DISTINCT {LINES[7:]} ORDER BY UNNEST([1, 2])", False),
        (f"(SELECT DISTINCT {LINES[7:]}) ORDER BY UNNEST([1, 2])", False),
        (f"SELECT DISTINCT {LINES[7:]} GROUP BY order_id, UNNEST([1, 2])", False),
        (f"{LINES} ORDER BY UNNEST([1, 2]) LIMIT 1", False),
        # No value, no row; one value, one row, however it is written.
        (f"{LINES} ORDER BY UNNEST([])", False),
        (f"{LINES} ORDER BY UNNEST(NULL::INT[])", False),
        (f"{LINES} GROUP BY order_id, UNNEST([]::INT[])", False),
        (f"{ONE_LINE} ORDER BY UNNEST([1]::INT[])", False),
        (f"{ONE_LINE} ORDER BY UNNEST(TRY_CAST(([1]) AS INT[]))", False),
        (f"{ONE_LINE} ORDER BY UNNEST(range(1))", False),
        ("SELECT order_id, UNNEST([1]::INT[]) AS n " + ONE_LINE[16:], False),
        ("SELECT order_id, UNNEST([]) AS n " + ONE_LINE[16:], False),
        (f"{ONE_LINE} ORDER BY UNNEST([1])", False),
        (f"{ONE_LINE} ORDER BY abs(qty)", False),
        (f"{ONE_LINE} ORDER BY (SELECT UNNEST([1, 2]) LIMIT 1)", False),
        (f"(({ONE_LINE}))", False),
    ],
)
@pytest.mark.parametrize("name", ["i", "lines"])
def test_a_generator_in_a_sort_key_repeats_rows(
    typed: tuple[Any, OBQCValidator], relation: str, doubled: bool, name: str
) -> None:
    """DuckDB returns a row for each value, as for an UNNEST in an output."""
    connection, validator = typed
    total = "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN"
    queries = [
        f"WITH {name} AS ({relation}) {total} {name} x ON x.order_id = o.order_id",
        f"{total} ({relation}) {name} ON {name}.order_id = o.order_id",
    ]
    for sql in queries:
        assert bool(_doubled(connection, sql)) is doubled, sql
        assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


@pytest.mark.parametrize(
    ("relation", "doubled"),
    [
        # An output nothing reads tells no two rows apart.
        (f"SELECT DISTINCT order_id, UNNEST(range(qty)) AS n {LINES[16:]}", True),
        (f"SELECT order_id, UNNEST([1, 2]) AS n {LINES[16:]} GROUP BY order_id", True),
        (f"SELECT order_id, UNNEST([1, 2]) AS n {LINES[16:]} GROUP BY 1, 2", True),
        (f"SELECT order_id, UNNEST([1, 2]) AS n {LINES[16:]} LIMIT 6", True),
        (
            f"SELECT MAX(order_id) AS order_id, UNNEST([1, 2]) AS n {LINES[16:]}",
            True,
        ),
        (f"SELECT order_id, UNNEST([7, 7]) AS n {LINES[16:]} GROUP BY 1, 2", False),
        (
            "SELECT DISTINCT ON (order_id) order_id, UNNEST([1, 2]) AS n "
            f"{LINES[16:]}",
            False,
        ),
        # A comprehension is written as one element.
        (f"{ONE_LINE} ORDER BY UNNEST([x FOR x IN range(qty)]::INT[])", True),
        # Rows are merged by their values, however those are written.
        (f"SELECT DISTINCT ON (UNNEST([uuid(), uuid()])) {ONE_LINE[7:]}", True),
        (f"{LINES} GROUP BY order_id, UNNEST([uuid()])", True),
        (f"{LINES} GROUP BY order_id, ABS(UNNEST([-1, 2]))", True),
        (f"{LINES} GROUP BY order_id, ABS(UNNEST([-1, 1]))", False),
        (f"{LINES} GROUP BY order_id, UNNEST(['1', '01']::INT[])", False),
        (f"SELECT DISTINCT ON (order_id, ABS(UNNEST([-1, 1]))) {LINES[7:]}", False),
        # A LIMIT leaves one row only where it says so.
        (f"{ONE_LINE} ORDER BY UNNEST(range(250)) LIMIT 1%", True),
        (f"{ONE_LINE} ORDER BY UNNEST([1, 2]) LIMIT 2", True),
        (f"{ONE_LINE} ORDER BY UNNEST([1, 2]) LIMIT 1 + 1", True),
        (f"{ONE_LINE} ORDER BY UNNEST([1, 2]) LIMIT (1)", False),
        (f"{ONE_LINE} ORDER BY UNNEST([1, 2]) FETCH FIRST ROW ONLY", False),
        # QUALIFY and HAVING come after the grouping, before the sort keys.
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) {FIRST}", False),
        (f"{LINES} {FIRST} ORDER BY UNNEST([1, 2])", True),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) {FIRST[:-1]} 0", False),
        (
            f"{LINES} GROUP BY order_id, UNNEST([1, 2]) "
            f"{FIRST.replace('ROW_NUMBER', 'RANK')}",
            True,
        ),
        (
            f"{LINES} GROUP BY order_id, UNNEST([1, 2]) "
            f"{FIRST.replace('order_id', 'order_id, UNNEST([1, 2])', 1)}",
            True,
        ),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) HAVING COUNT(*) > 0", True),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) HAVING UNNEST([1, 2]) = 1", False),
        (
            f"{LINES} GROUP BY order_id, UNNEST(range(qty)) "
            "HAVING UNNEST(range(qty)) = 0",
            False,
        ),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) HAVING FALSE", False),
    ],
)
def test_what_is_left_of_generated_rows(
    typed: tuple[Any, OBQCValidator], relation: str, doubled: bool
) -> None:
    connection, validator = typed
    total = "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN"
    for sql in (
        f"WITH i AS ({relation}) {total} i ON i.order_id = o.order_id",
        f"WITH lines AS ({relation}) {total} lines i ON i.order_id = o.order_id",
        f"{total} (SELECT * FROM ({relation}) z) i ON i.order_id = o.order_id",
    ):
        assert bool(_doubled(connection, sql)) is doubled, sql
        assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


@pytest.mark.parametrize(
    ("relation", "condition"),
    [
        (f"SELECT order_id, UNNEST([1, 2]) AS n {LINES[16:]} GROUP BY 1", "i.n = 1"),
        (f"SELECT DISTINCT order_id, UNNEST([1, 2]) AS n {LINES[16:]}", "1 = i.n"),
        (
            "SELECT order_id, ROW_NUMBER() OVER (PARTITION BY order_id) AS n "
            f"{LINES[16:]} GROUP BY order_id, UNNEST([1, 2])",
            "i.n = 1",
        ),
    ],
)
def test_an_output_that_is_read_tells_generated_rows_apart(
    typed: tuple[Any, OBQCValidator], relation: str, condition: str
) -> None:
    connection, validator = typed
    for sql in (
        f"SELECT 1, SUM(o.total) FROM orders o LEFT JOIN ({relation}) i "
        f"ON i.order_id = o.order_id AND {condition}",
        f"SELECT i.n, SUM(o.total) FROM orders o JOIN ({relation}) i "
        "ON i.order_id = o.order_id GROUP BY i.n",
        f"WITH i(order_id, n) AS ({relation.replace(' AS n', ' AS m')}) "
        "SELECT i.n, SUM(o.total) FROM orders o JOIN i "
        "ON i.order_id = o.order_id GROUP BY i.n",
    ):
        assert not _doubled(connection, sql), sql
        assert validator.validate(sql, "duckdb").is_valid, sql


UNITS = "SELECT order_id, UNNEST([1, 2]) AS n FROM main.lines GROUP BY order_id"


@pytest.mark.parametrize(
    ("condition", "doubled"),
    [
        # Reading an output leaves the rows it does not fix.
        ("i.n <= 2", True),
        ("i.n > 0", True),
        ("i.n IN (1, 2)", True),
        ("i.n IS NOT NULL", True),
        ("i.n = i.n", True),
        ("o.total > 0", True),
        ("i.n = 1", False),
        ("1 = i.n", False),
        ("i.n <= 1", False),
        ("i.n <> 2", False),
        ("i.n IN (1)", False),
        ("i.n BETWEEN 1 AND 1", False),
        ("i.n + 0 = 1", False),
        ("i.n = o.order_id", False),
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1, SUM(o.total) FROM orders o LEFT JOIN ({r}) i "
        "ON i.order_id = o.order_id AND {c}",
        "WITH i AS ({r}) SELECT 1, SUM(o.total) FROM orders o JOIN i "
        "ON i.order_id = o.order_id WHERE {c}",
        "WITH i AS (SELECT * FROM ({r}) z) SELECT 1, SUM(o.total) FROM orders o "
        "JOIN i ON i.order_id = o.order_id AND {c}",
        # Named as the table it reads.
        "WITH lines AS ({r}) SELECT 1, SUM(o.total) FROM orders o "
        "LEFT JOIN lines i ON i.order_id = o.order_id AND {c}",
    ],
)
def test_only_a_condition_that_fixes_a_generated_output_leaves_one_row(
    typed: tuple[Any, OBQCValidator], query: str, condition: str, doubled: bool
) -> None:
    connection, validator = typed
    sql = query.format(r=UNITS, c=condition)
    assert _doubled(connection, sql) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


@pytest.mark.parametrize(
    ("sql", "right"),
    [
        # An output of the name of another relation's column.
        (
            f"SELECT SUM(o.total) FROM orders o JOIN ({UNITS.replace(' n ', ' total ')})"
            " i ON i.order_id = o.order_id AND o.total > 0",
            False,
        ),
        # One joined through the relation fixes nothing.
        (
            f"SELECT SUM(o.total) FROM orders o JOIN ({UNITS}) i "
            "ON i.order_id = o.order_id "
            "JOIN (SELECT 1 AS v UNION ALL SELECT 2) z ON z.v = i.n",
            False,
        ),
        # Each measure has its own condition.
        (
            "SELECT SUM(o.total) FILTER (WHERE i.n = 1) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id",
            True,
        ),
        (
            "SELECT SUM(CASE WHEN i.n = 1 THEN o.total END) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id",
            True,
        ),
        (
            "SELECT SUM(CASE WHEN i.n <= 2 THEN o.total END) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id",
            False,
        ),
        (
            "SELECT SUM(CASE WHEN i.n = 1 THEN o.total ELSE 1 END) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id",
            False,
        ),
        # And so has each reading.
        (
            f"WITH i AS ({UNITS}) SELECT (SELECT SUM(o.total) FROM orders o "
            "JOIN i ON i.order_id = o.order_id AND i.n = 1), "
            "(SELECT SUM(o.total) FROM orders o JOIN i ON i.order_id = o.order_id)",
            False,
        ),
        # The name of a CTE is the table's in itself and in those before it.
        (
            "WITH lines AS (SELECT order_id, UNNEST([1, 2]) AS n FROM lines "
            "GROUP BY order_id) SELECT SUM(o.total) FROM orders o "
            "JOIN lines i ON i.order_id = o.order_id AND i.n = 1",
            True,
        ),
        (
            "WITH y AS (SELECT order_id, UNNEST([1, 2]) AS n FROM lines "
            "GROUP BY order_id), lines AS (SELECT * FROM y) "
            "SELECT SUM(o.total) FROM orders o "
            "JOIN lines i ON i.order_id = o.order_id AND i.n <= 2",
            False,
        ),
        (
            "SELECT i.n + 0, SUM(o.total) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id GROUP BY 1",
            True,
        ),
        (
            "SELECT i.n * 0, SUM(o.total) FROM orders o "
            f"JOIN ({UNITS}) i ON i.order_id = o.order_id GROUP BY 1",
            False,
        ),
    ],
)
def test_each_reading_of_generated_rows_is_judged(
    typed: tuple[Any, OBQCValidator], sql: str, right: bool
) -> None:
    connection, validator = typed
    totals = connection.execute(sql).fetchall()
    assert all(row[-1] == 60 for row in totals) is right, totals
    assert validator.validate(sql, "duckdb").is_valid is right, sql


ITEMS = "SELECT order_id FROM main.lines GROUP BY order_id, item_id, UNNEST([1, 2])"


@pytest.mark.parametrize(
    ("relation", "doubled"),
    [
        # One row of each item is several of an order.
        (f"{ITEMS} {FIRST.replace('BY order_id ORDER', 'BY item_id ORDER')}", True),
        (f"{ITEMS} HAVING UNNEST([1, 2]) = 1", True),
        (f"{ITEMS} {FIRST}", False),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) HAVING UNNEST([1, 2]) = 1", False),
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]) HAVING 1 OR FALSE", True),
        # Values that differ only as written, or are the same only so.
        (f"{LINES} GROUP BY order_id, UNNEST([1, 2]::BOOLEAN[])", False),
        (f"{LINES} GROUP BY order_id, UNNEST([0, 2]::BOOLEAN[])", True),
        (
            f"{LINES} GROUP BY order_id, UNNEST([16777216::FLOAT, 16777217::FLOAT])",
            False,
        ),
        (
            f"{LINES} GROUP BY order_id, UNNEST([TRY_CAST(128 AS TINYINT), 128])",
            True,
        ),
        (
            f"{LINES} GROUP BY order_id, UNNEST(["
            "99999999999999999999999999999.0 + 1, "
            "99999999999999999999999999999.0 + 2])",
            True,
        ),
    ],
)
@pytest.mark.parametrize("wrapped", [False, True])
def test_one_row_is_left_per_joined_row_and_not_per_key(
    typed: tuple[Any, OBQCValidator], relation: str, doubled: bool, wrapped: bool
) -> None:
    connection, validator = typed
    if wrapped:
        relation = f"SELECT * FROM ({relation}) z"
    sql = (
        f"SELECT 1, SUM(o.total) FROM orders o LEFT JOIN ({relation}) i "
        "ON i.order_id = o.order_id"
    )
    assert _doubled(connection, sql) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


PADDED = "UNNEST(range(1)) AS n, UNNEST(range({m})) AS extra"
UNITS_OF = f"({UNITS}) z"
FLOATS = "UNNEST([16777216::FLOAT, 16777217])"
RANKED = "RANK() OVER (PARTITION BY order_id"
MISSING = "(SELECT order_id, NULLIF(qty, qty) AS q FROM main.lines)"


@pytest.mark.parametrize(
    ("relation", "condition", "doubled"),
    [
        # Past its end a list is NULL, in as many rows as a longer one has more.
        *(
            (
                f"SELECT order_id, {PADDED.format(m=m)} FROM main.lines "
                "GROUP BY order_id",
                condition,
                doubled,
            )
            for m in (3, 33)
            for condition, doubled in (
                ("i.n IS NOT DISTINCT FROM NULL", True),
                ("i.n IS NOT DISTINCT FROM 0", False),
                ("i.n = 0", False),
            )
        ),
        (f"SELECT * FROM ({UNITS} LIMIT 1) z", "TRUE", False),
        # What a wrapper computes is that, or not known; it is not NULL.
        (f"SELECT z.order_id, z.n, 2 AS cap FROM {UNITS_OF}", "i.n <= i.cap", True),
        (f"SELECT z.order_id, z.n, 1 AS cap FROM {UNITS_OF}", "i.n <= i.cap", False),
        (f"SELECT z.order_id, z.n + 1 AS n FROM {UNITS_OF}", "i.n = 2", False),
        (f"SELECT z.order_id, z.n * 0 AS n FROM {UNITS_OF}", "i.n = 0", True),
        (
            f"SELECT z.order_id, z.n, c.id AS cap FROM {UNITS_OF} "
            "JOIN codes c ON c.id = 2",
            "i.n <= i.cap",
            True,
        ),
        (
            f"SELECT z.order_id, z.n, random() + 5 AS cap FROM {UNITS_OF}",
            "i.n <= i.cap",
            True,
        ),
        (
            f"SELECT z.order_id, z.n, MAX(z.n) OVER () AS cap FROM {UNITS_OF}",
            "i.n <= i.cap",
            True,
        ),
        # One that merges them leaves one; one that keeps them apart does not.
        (f"SELECT z.order_id, MAX(z.n) AS n FROM {UNITS_OF} GROUP BY 1", "TRUE", False),
        (f"SELECT DISTINCT z.order_id FROM {UNITS_OF}", "TRUE", False),
        (f"SELECT DISTINCT z.order_id, z.n FROM {UNITS_OF}", "TRUE", True),
        (f"SELECT z.order_id, z.n FROM {UNITS_OF} GROUP BY 1, 2", "TRUE", True),
        (
            f"SELECT z.order_id, z.n FROM {UNITS_OF} WHERE z.n = 1 GROUP BY 1, 2",
            "TRUE",
            False,
        ),
        *(
            (
                "SELECT z.order_id, ROW_NUMBER() OVER "
                f"(PARTITION BY {keys} ORDER BY z.n) AS rn FROM {UNITS_OF}",
                "i.rn = 1",
                doubled,
            )
            for keys, doubled in (("z.order_id", False), ("z.order_id, z.n", True))
        ),
        # Numbered apart below, each generated row is the first of its number.
        (
            "SELECT z.order_id, ROW_NUMBER() OVER (PARTITION BY z.t ORDER BY 1) AS n "
            "FROM (SELECT order_id, ROW_NUMBER() OVER (PARTITION BY item_id "
            "ORDER BY order_id) AS t FROM main.lines WHERE item_id = 5 "
            "GROUP BY order_id, item_id, UNNEST([1, 2])) z",
            "i.n = 1",
            True,
        ),
        # A window by its name is the one that is stated.
        *(
            (
                "SELECT order_id FROM main.lines "
                "GROUP BY order_id, item_id, UNNEST([1, 2]) "
                f"WINDOW w AS (PARTITION BY {key} ORDER BY order_id) "
                f"QUALIFY ROW_NUMBER() OVER {name} = 1",
                "TRUE",
                key == "item_id",
            )
            for key in ("item_id", "order_id")
            for name in ("w", "W", "(w)")
        ),
        # One FLOAT makes the others beside it one.
        (
            f"SELECT order_id, {FLOATS} AS n FROM main.lines GROUP BY order_id",
            "i.n = 16777217",
            True,
        ),
        (f"SELECT order_id FROM main.lines GROUP BY order_id, {FLOATS}", "TRUE", False),
        # But not one that is cast on.
        (
            "SELECT order_id FROM main.lines "
            "GROUP BY order_id, UNNEST([16777216::FLOAT::INT, 16777217])",
            "TRUE",
            True,
        ),
        (
            "SELECT order_id FROM main.lines "
            "GROUP BY order_id, UNNEST([0, item_id::INT])",
            "TRUE",
            True,
        ),
        # Several numbers of a range, however long it is, are equal to one.
        *(
            (
                f"SELECT order_id, UNNEST(range(16777216, {end})) AS n "
                "FROM main.lines GROUP BY order_id",
                condition,
                doubled,
            )
            for end in (16777248, 16777249)
            for condition, doubled in (
                ("i.n = 16777216::FLOAT", True),
                ("i.n = (o.order_id * 0 + 16777216)::FLOAT", True),
                ("i.n IN (16777216, 1::FLOAT)", True),
                ("i.n BETWEEN 16777216::FLOAT AND 16777216", True),
                ("i.n = 16777216", False),
                ("i.n = 16777216::FLOAT::INT", False),
                ("i.n = o.order_id * 0 + 16777216", False),
            )
        ),
        (
            "SELECT order_id FROM main.lines "
            "GROUP BY order_id, UNNEST(range(16777216, 16777249)) "
            "HAVING UNNEST(range(16777216, 16777249)) = 16777216::FLOAT",
            "TRUE",
            True,
        ),
        *(
            (
                "SELECT order_id, UNNEST(range(1, 41)) AS n "
                "FROM main.lines GROUP BY order_id",
                condition,
                doubled,
            )
            for condition, doubled in (
                ("i.n < 2", False),
                ("i.n < 3", True),
                ("40 <= i.n", False),
                ("i.n >= 39", True),
                ("i.n - 1 < 1", False),
                ("i.n BETWEEN 3 AND 3.5", False),
                ("i.n IN (3, 4)", True),
                ("i.n > 3 AND i.n < 5", False),
                ("i.n <> 1", True),
                ("i.n = o.order_id::FLOAT", False),
            )
        ),
        # A row number keeps apart what a DISTINCT would merge; a label does not.
        *(
            (f"SELECT DISTINCT z.order_id, {value} AS n FROM {UNITS_OF}", test, doubled)
            for value, test, doubled in (
                ("ROW_NUMBER() OVER ()", "TRUE", True),
                ("ROW_NUMBER() OVER () + 1", "TRUE", True),
                ("ROW_NUMBER() OVER (PARTITION BY z.order_id)", "i.n = 1", False),
                ("ROW_NUMBER() OVER (PARTITION BY z.order_id)", "i.n <= 1", False),
                ("NTILE(2) OVER (PARTITION BY z.order_id)", "TRUE", True),
                ("random()", "TRUE", True),
                ("COUNT(*) OVER ()", "TRUE", False),
                ("RANK() OVER (ORDER BY z.order_id)", "TRUE", False),
                ("RANK() OVER (ORDER BY z.n)", "TRUE", True),
                *(
                    (f"{rank}(ORDER BY z.n) OVER (PARTITION BY z.order_id)", test, both)
                    for rank, first in (
                        ("RANK", 1),
                        ("PERCENT_RANK", 0),
                        ("CUME_DIST", 0.5),
                    )
                    for test, both in (("TRUE", True), (f"i.n = {first}", False))
                ),
                ("RANK(ORDER BY z.order_id) OVER ()", "TRUE", False),
                ("SUM(z.n ORDER BY z.n) OVER (PARTITION BY z.order_id)", "TRUE", False),
                (
                    "RANK() OVER (PARTITION BY z.order_id ORDER BY z.n)",
                    "i.n < 2",
                    False,
                ),
                ("RANK() OVER (PARTITION BY z.order_id ORDER BY z.n)", "i.n < 3", True),
                ("z.order_id % 2", "TRUE", False),
                ("'o' || z.order_id", "TRUE", False),
                ("z.order_id + z.n", "TRUE", True),
                ("'web'", "TRUE", False),
                ("1", "TRUE", False),
                ("'a' || 'b'", "TRUE", False),
                ("CASE WHEN z.n > 0 THEN 'x' END", "TRUE", False),
                ("CASE WHEN z.n > 1 THEN 'x' END", "TRUE", True),
            )
        ),
        *(
            (
                f"SELECT DISTINCT{on} order_id, ROW_NUMBER() OVER ({keys}) AS rn "
                "FROM main.lines GROUP BY order_id, item_id, UNNEST([1, 2])",
                test,
                doubled,
            )
            for on, keys, test, doubled in (
                ("", "", "TRUE", True),
                ("", "PARTITION BY order_id", "i.rn <= 1", False),
                ("", "PARTITION BY item_id", "i.rn = 1", False),
                (" ON (1, 2)", "", "TRUE", True),
                (" ON (1)", "", "TRUE", False),
            )
        ),
        (f"SELECT z.order_id, 'web' AS n FROM {UNITS_OF} GROUP BY 1, 2", "TRUE", False),
        # So too without a generator, whatever is grouped or numbered before.
        *(
            (
                f"SELECT DISTINCT{on} order_id, {value} AS n FROM main.lines{group}",
                test,
                doubled,
            )
            for group in ("", " GROUP BY order_id, item_id")
            for on, value, test, doubled in (
                ("", "ROW_NUMBER() OVER ()", "TRUE", True),
                ("", "ROW_NUMBER() OVER ()", "i.n = 1", False),
                ("", "ROW_NUMBER() OVER (PARTITION BY order_id)", "i.n <= 1", False),
                ("", "ROW_NUMBER() OVER (PARTITION BY order_id)", "i.n <= 2", True),
                ("", "COUNT(*) OVER ()", "TRUE", False),
                ("", "RANK() OVER (ORDER BY item_id)", "TRUE", True),
                ("", "RANK(ORDER BY item_id) OVER ()", "TRUE", True),
                ("", f"{RANKED} ORDER BY item_id)", "i.n = 1", False),
                ("", "'o' || order_id", "TRUE", False),
                (" ON (1)", "item_id", "TRUE", False),
                (" ON (1, 2)", "item_id", "TRUE", True),
            )
        ),
        *(
            (
                f"SELECT DISTINCT order_id, {value} AS n FROM main.lines "
                "GROUP BY order_id, item_id, UNNEST([1, 2])",
                test,
                doubled,
            )
            for value, test, doubled in (
                ("order_id % 2", "TRUE", False),
                ("'o' || order_id", "TRUE", False),
                ("item_id * 2", "TRUE", True),
                (f"{RANKED} ORDER BY item_id)", "i.n = 1", False),
                (f"{RANKED} ORDER BY item_id)", "TRUE", True),
            )
        ),
        # A list in an output is run for each group a list in a key makes.
        *(
            (
                f"SELECT {distinct} order_id, UNNEST({ns}) AS n, UNNEST({es}) AS e "
                f"FROM main.lines GROUP BY order_id, UNNEST({ns})",
                test,
                doubled,
            )
            for distinct in ("", "DISTINCT")
            for ns, es in (
                ("[1, 2]", "[10, 20]"),
                ("range(1, 41)", "range(10, 60, 10)"),
                ("range(1, 41)", "range(10, 60)"),
            )
            for test, doubled in (
                ("i.n = 1", True),
                ("i.e = 10", True),
                ("i.e = i.n * 10", True),
                ("i.n = 1 AND i.e = 10", False),
            )
        ),
        *(
            (
                f"SELECT DISTINCT ON (order_id, UNNEST([10, 20])) order_id, "
                f"UNNEST([10, 20]) AS n, {other} AS e "
                "FROM main.lines GROUP BY order_id, UNNEST([1, 2])",
                test,
                doubled,
            )
            for other, test, doubled in (
                ("1", "i.n = 10", False),
                ("1", "TRUE", True),
            )
        ),
        # What tests say of both leaves some of their pairs.
        *(
            (
                f"SELECT {distinct} order_id, UNNEST([1, 2]) AS g, "
                f"UNNEST([0 + 1, {two}]) AS n "
                "FROM main.lines GROUP BY order_id, UNNEST([1, 2])",
                test,
                doubled,
            )
            for distinct in ("", "DISTINCT")
            for two, test, doubled in (
                ("2", "i.g < i.n", False),
                ("2", "i.g + i.n = 2", False),
                ("2", "i.g = i.n", True),
                ("2", "i.g + i.n = 3", True),
                ("2, 3", "i.g < i.n", True),
                ("2, 3", "i.g > i.n", False),
            )
        ),
        # A list beside a window, or a column that is not joined, tells apart.
        *(
            (
                f"SELECT DISTINCT order_id, COUNT(*) OVER () * UNNEST({values}) AS n "
                "FROM main.lines GROUP BY order_id",
                test,
                doubled,
            )
            for values, test, doubled in (
                ("[1, 2]", "TRUE", True),
                ("range(33)", "TRUE", True),
                ("[1]", "TRUE", False),
                ("[1, 2]", "i.n = 1", False),
            )
        ),
        *(
            (
                f"SELECT DISTINCT order_id, {column} + UNNEST([1, 2]) AS n, "
                "UNNEST([1, 2]) AS g FROM main.lines "
                "GROUP BY order_id, item_id, UNNEST([1, 2])",
                "i.g = 1",
                column == "item_id",
            )
            for column in ("item_id", "order_id")
        ),
        # Also one that is written the same, but is not the key.
        (
            "SELECT order_id, UNNEST([1, 2]) AS n FROM main.lines "
            "GROUP BY order_id, UNNEST([1, 2]) + 0",
            "i.n = 1",
            True,
        ),
        (
            "SELECT DISTINCT order_id, ABS(UNNEST([-1, 1])) AS a, "
            "UNNEST([-1, 1]) + UNNEST([5]) AS n FROM main.lines "
            "GROUP BY order_id, UNNEST([-1, 1])",
            "TRUE",
            True,
        ),
    ],
)
def test_what_a_reader_leaves_of_generated_rows(
    typed: tuple[Any, OBQCValidator], relation: str, condition: str, doubled: bool
) -> None:
    connection, validator = typed
    sql = (
        f"SELECT 1, SUM(o.total) FROM orders o LEFT JOIN ({relation}) i "
        f"ON i.order_id = o.order_id AND {condition}"
    )
    assert _doubled(connection, sql) is doubled, sql
    assert validator.validate(sql, "duckdb").is_valid is not doubled, sql


@pytest.mark.parametrize(
    ("values", "source", "right"),
    [
        ("[order_id, order_id + 1]", "main.lines", True),
        # Both are NULL, and one group.
        ("[MAX(q), MAX(q) + 1]", MISSING, False),
        ("[MAX(qty), MAX(qty) + 1]", "main.lines", None),
        ("[16777216, 16777217, 1::FLOAT]", "main.lines", False),
        ("[20261228, 20261229]", "main.lines", True),
    ],
)
def test_a_group_of_a_generated_value_holds_one_row(
    typed: tuple[Any, OBQCValidator], values: str, source: str, right: bool | None
) -> None:
    connection, validator = typed
    relation = f"SELECT order_id, UNNEST({values}) AS n FROM {source} GROUP BY order_id"
    joined = (
        f"FROM orders o JOIN ({relation}) i ON i.order_id = o.order_id GROUP BY i.n"
    )
    counts = connection.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT o.order_id) {joined}"
    ).fetchall()
    # None: right here, but not where the quantity is NULL.
    assert all(rows == orders for rows, orders in counts) is (right is not False)
    sql = f"SELECT i.n, SUM(o.total) {joined}"
    assert validator.validate(sql, "duckdb").is_valid is (right is True), sql


@pytest.mark.parametrize("value", ["CAST(random() * 9 AS INT)", "nextval('n')"])
def test_a_key_equal_to_another_value_for_each_row_is_not_fixed(
    typed: tuple[Any, OBQCValidator], value: str
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN (SELECT order_id, item_id "
        "FROM main.lines GROUP BY order_id, item_id) i "
        "ON i.order_id = o.order_id AND i.item_id = "
    )
    assert typed[1].validate(sql + "5", "duckdb").is_valid
    assert not typed[1].validate(sql + value, "duckdb").is_valid


@pytest.mark.parametrize("values", ["[1, 2]", "range(40)"])
@pytest.mark.parametrize(
    ("condition", "fixes"),
    [
        ("i.n = 1 + CAST(random() AS INT)", False),
        ("i.n IN (1 + CAST(random() AS INT))", False),
        ("i.n = CAST(uuid() IS NOT NULL AS INT)", False),
        ("i.n = nextval('numbers')", False),
        ("i.n = 1 + ABS(0)", True),
        ("i.n = o.order_id", True),
    ],
)
def test_another_value_for_each_row_fixes_none(
    typed: tuple[Any, OBQCValidator], values: str, condition: str, fixes: bool
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN (SELECT order_id, "
        f"UNNEST({values}) AS n FROM main.lines GROUP BY order_id) i "
        f"ON i.order_id = o.order_id AND {condition}"
    )
    assert typed[1].validate(sql, "duckdb").is_valid is fixes


@pytest.mark.parametrize(
    ("joined", "fixed"),
    [
        ("i.order_id = o.order_id", True),
        # Both 16777216 and 16777217 are one FLOAT, and two labels.
        ("i.order_id = o.order_id::FLOAT", False),
        ("i.order_id = o.order_id::FLOAT::INT", True),
        ("i.order_id = o.order_id::FLOAT AND i.order_id = o.order_id", True),
        ("i.order_id = o.other", True),
        ("i.order_id = o.rounded", False),
    ],
)
def test_a_label_of_a_key_is_fixed_only_by_one_value_of_it(
    typed: tuple[Any, OBQCValidator], joined: str, fixed: bool
) -> None:
    sql = (
        "WITH o AS (SELECT order_id, order_id AS other, order_id::FLOAT AS rounded, "
        "total FROM main.orders) SELECT SUM(o.total) FROM o JOIN ("
        "SELECT DISTINCT order_id, order_id::VARCHAR AS label FROM main.lines "
        f"GROUP BY order_id, UNNEST([1, 2])) i ON {joined}"
    )
    assert typed[1].validate(sql, "duckdb").is_valid is fixed


@pytest.mark.parametrize(
    ("output", "joined", "found"),
    [
        ("c", "o.order_id", 90),
        ("c::VARCHAR", "o.order_id", 90),
        ("c || ''", "o.order_id", 90),
        ("COALESCE(c, 'x')", "o.order_id", 90),
        ("c", "o.order_id::VARCHAR", 60),
        ("order_id::VARCHAR", "o.order_id", 60),
    ],
)
def test_two_texts_may_be_one_number(
    typed: tuple[Any, OBQCValidator], output: str, joined: str, found: int
) -> None:
    connection, validator = typed
    sql = (
        "WITH s AS (SELECT order_id, CASE WHEN item_id = 1.01 THEN '0' ELSE '' END "
        "|| order_id AS c FROM main.lines) SELECT SUM(o.total) FROM main.orders o "
        f"JOIN (SELECT DISTINCT {output} AS label, UNNEST([1, 1]) AS n FROM s) i "
        f"ON i.label = {joined}"
    )
    assert connection.execute(sql).fetchone()[0] == found
    assert validator.validate(sql, "duckdb").is_valid is (found == 60)


@pytest.mark.parametrize(
    ("number", "expected"),
    [
        ("POWER(2, 53)", 120),
        ("9007199254740992 / 1", 120),
        ("9007199254740992 // 1", 60),
        ("9007199254740992", 60),
    ],
)
def test_two_integers_may_be_one_double(
    typed: tuple[Any, OBQCValidator], number: str, expected: int
) -> None:
    connection, validator = typed
    # In a DOUBLE, 9007199254740993 is 9007199254740992.
    sql = (
        "WITH a AS (SELECT 9007199254740991 + order_id AS b FROM main.lines), "
        f"o AS (SELECT {number} + order_id * 0 AS p, total FROM main.orders) "
        "SELECT SUM(o.total) FROM o JOIN "
        "(SELECT DISTINCT b, UNNEST([1, 1]) AS n FROM a) i ON i.b = o.p"
    )
    total = connection.execute(sql).fetchone()[0]
    assert total == expected
    assert validator.validate(sql, "duckdb").is_valid is (expected == 60)


@pytest.mark.parametrize(
    ("relation", "joined", "valid"),
    [
        ("order_id, COUNT(*) OVER () * UNNEST([1, 1]) AS n", "o.order_id", True),
        ("order_id, COUNT(*) OVER () * UNNEST([1, 2]) AS n", "o.order_id", False),
        ("order_id, random() * UNNEST([1, 1]) AS n", "o.order_id", False),
        ("order_id, UNNEST([1, 1]) AS n", "o.order_id::DOUBLE", True),
        ("order_id, UNNEST([1, 1]) AS n", "o.order_id / 1", True),
        ("order_id, UNNEST([1, 1]) AS n", "o.order_id::FLOAT", False),
    ],
)
def test_equal_generated_rows_are_one_beside_a_window_or_a_double(
    typed: tuple[Any, OBQCValidator], relation: str, joined: str, valid: bool
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM main.orders o JOIN (SELECT DISTINCT "
        f"{relation} FROM main.lines GROUP BY order_id) i ON i.order_id = {joined}"
    )
    assert typed[1].validate(sql, "duckdb").is_valid is valid


@pytest.mark.parametrize("name", ["lines", "x"])
@pytest.mark.parametrize("derived", [False, True])
@pytest.mark.parametrize(
    ("body", "valid"),
    [
        ("SELECT *, ROW_NUMBER() OVER () AS rn FROM main.lines", False),
        (
            "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY order_id) AS rn "
            "FROM main.lines) z WHERE z.rn <= 2",
            False,
        ),
        ("SELECT DISTINCT order_id, item_id FROM main.lines", False),
        ("SELECT order_id, item_id FROM main.lines GROUP BY 1, 2", False),
        ("SELECT order_id, item_id FROM main.lines LIMIT 100", False),
        ("SELECT order_id, SUM(qty) AS q FROM main.lines GROUP BY order_id", True),
        ("SELECT DISTINCT order_id FROM main.lines", True),
        (
            "SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY order_id) AS rn "
            "FROM main.lines) z WHERE z.rn = 1",
            True,
        ),
    ],
)
def test_an_ordinary_relation_repeats_rows_whatever_its_name(
    typed: tuple[Any, OBQCValidator], body: str, valid: bool, derived: bool, name: str
) -> None:
    connection, validator = typed
    read = f"({body}) {name}" if derived else name
    sql = (
        f"SELECT SUM(o.total) FROM main.orders o JOIN {read} "
        f"ON {name}.order_id = o.order_id"
    )
    if not derived:
        sql = f"WITH {name} AS ({body}) {sql}"
    assert (connection.execute(sql).fetchone()[0] <= 60) is valid
    assert validator.validate(sql, "duckdb").is_valid is valid


def test_two_order_numbers_are_one_float() -> None:
    connection = duckdb.connect()
    connection.execute(
        "CREATE TABLE o AS SELECT * FROM (VALUES (16777216, 40), (16777217, 150)) "
        "t(order_id, total); CREATE TABLE lines AS SELECT order_id FROM o"
    )
    sql = "SELECT SUM(o.total) FROM o JOIN lines i ON i.order_id = o.order_id"
    assert connection.execute(sql).fetchone() == (190,)
    assert connection.execute(sql + "::FLOAT").fetchone() != (190,)


def test_what_cannot_be_followed_counts_as_repeated(
    typed: tuple[Any, OBQCValidator], monkeypatch: pytest.MonkeyPatch
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN (SELECT order_id FROM main.lines "
        "GROUP BY order_id, UNNEST([1])) i ON i.order_id = o.order_id"
    )
    assert typed[1].validate(sql, "duckdb").is_valid

    def fails(*_: Any) -> Any:
        raise TypeError("a value that was not reckoned with")

    monkeypatch.setattr("src.derived_inlining._steps_left", fails)
    assert not typed[1].validate(sql, "duckdb").is_valid


@pytest.mark.parametrize("rows", [30, 365, 1000])
def test_a_long_range_is_not_followed_row_by_row(
    typed: tuple[Any, OBQCValidator], rows: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = 0

    def counted(*args: Any) -> Any:
        nonlocal steps
        steps += 1
        return _at_step(*args)

    monkeypatch.setattr("src.derived_inlining._at_step", counted)
    sql = (
        f"SELECT SUM(o.total) FROM orders o JOIN ({LINES} "
        f"GROUP BY order_id, UNNEST(range({rows}))) i ON i.order_id = o.order_id"
    )
    assert not typed[1].validate(sql, "duckdb").is_valid
    assert steps <= 500
