# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Joins that compare keys rounded, judged against what DuckDB returns."""

import time
from typing import Any

import pytest
import sqlglot

from src.constant_values import Held
from src.database_manager import ColumnInfo, TableInfo
from src.obqc_validator import OBQCIssueType, OBQCSeverity, OBQCValidator
from src.ontology_generator import OntologyGenerator
from src.rounded_joins import rounded_joins

duckdb = pytest.importorskip("duckdb")

_ORDERS = {
    "order_id": "INTEGER",
    "big": "BIGINT",
    "single": "FLOAT",
    "double_": "DOUBLE",
    "total": "INTEGER",
}
_LINES = {
    "item_id": "INTEGER",
    "order_id": "INTEGER",
    "big": "BIGINT",
    "amount": "DECIMAL(9,2)",
    "small": "SMALLINT",
    "code": "VARCHAR",
}
#: What each order is worth: the total no join should exceed.
_TOTAL = 190


def _table(name: str, columns: dict[str, str], key: str, foreign: list[Any]) -> Any:
    return TableInfo(
        name,
        "main",
        [
            ColumnInfo(c, kind, True, c == key, c == "order_id" and name == "lines")
            for c, kind in columns.items()
        ],
        [key],
        foreign,
    )


@pytest.fixture(scope="module")
def large() -> tuple[Any, OBQCValidator]:
    """Two orders whose keys are one FLOAT, and whose big keys are one DOUBLE."""
    connection = duckdb.connect()
    for name, columns in (("orders", _ORDERS), ("lines", _LINES)):
        written = ", ".join(f"{c} {kind}" for c, kind in columns.items())
        connection.execute(f"CREATE TABLE {name} ({written})")
    connection.execute("""
        INSERT INTO orders VALUES
            (16777216, 9007199254740992, 16777216, 9007199254740992, 40),
            (16777217, 9007199254740993, 16777217, 9007199254740993, 150);
        INSERT INTO lines VALUES
            (1, 16777216, 9007199254740992, 1, 1, 'a'),
            (2, 16777217, 9007199254740993, 2, 2, 'b')
        """)
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    foreign = {
        "column": "order_id",
        "referenced_table": "orders",
        "referenced_column": "order_id",
    }
    generator.generate_from_schema(
        [
            _table("orders", _ORDERS, "order_id", []),
            _table("lines", _LINES, "item_id", [foreign]),
        ]
    )
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    return connection, validator


def _warned(validator: OBQCValidator, sql: str, dialect: str = "duckdb") -> list[str]:
    found = [
        issue
        for issue in validator.validate(sql, dialect).issues
        if issue.issue_type is OBQCIssueType.ROUNDED_JOIN_KEY
    ]
    assert all(issue.severity is OBQCSeverity.WARNING for issue in found)
    return [entity for issue in found for entity in issue.related_entities]


_EACH = "(SELECT DISTINCT order_id, big FROM main.lines)"


@pytest.mark.parametrize(
    ("relation", "joined"),
    [
        (_EACH, "i.order_id = o.order_id::FLOAT"),
        (_EACH, "i.order_id::FLOAT = o.order_id"),
        (_EACH, "i.order_id::FLOAT = o.order_id::FLOAT"),
        (_EACH, "o.order_id::REAL = i.order_id"),
        (_EACH, "i.order_id = o.single"),
        (_EACH, "i.big = o.big::DOUBLE"),
        (_EACH, "i.big = o.big / 1"),
        (_EACH, "i.big = o.big * 1e0"),
        ("(SELECT order_id FROM main.lines GROUP BY 1)", "i.order_id = o.single"),
        (
            "(SELECT order_id::FLOAT AS k FROM main.lines GROUP BY order_id)",
            "i.k = o.order_id",
        ),
        (
            "(SELECT * FROM (SELECT DISTINCT order_id FROM main.lines) z)",
            "i.order_id = o.order_id::FLOAT",
        ),
        (
            "(SELECT order_id AS k FROM main.lines UNION SELECT 1)",
            "i.k = o.order_id::FLOAT",
        ),
    ],
)
def test_two_keys_that_are_one_rounded_are_warned_of(
    large: tuple[Any, OBQCValidator], relation: str, joined: str
) -> None:
    connection, validator = large
    for sql in (
        f"SELECT SUM(o.total) FROM main.orders o JOIN {relation} i ON {joined}",
        f"SELECT SUM(o.total) FROM main.orders o, {relation} i WHERE {joined}",
        f"WITH i AS {relation} SELECT SUM(o.total) FROM main.orders o "
        f"JOIN i ON {joined}",
        f"WITH i AS {relation}, j AS (SELECT o.total FROM main.orders o "
        f"JOIN i ON {joined}) SELECT SUM(total) FROM j",
    ):
        assert connection.execute(sql).fetchone()[0] > _TOTAL, sql
        assert _warned(validator, sql), sql


@pytest.mark.parametrize(
    "joined",
    [
        "i.order_id = o.order_id",
        "i.order_id = o.order_id::BIGINT",
        # A DOUBLE holds every INTEGER.
        "i.order_id = o.order_id::DOUBLE",
        "i.order_id = o.order_id / 1",
        "i.big = o.big",
        # A filter, not a join.
        "i.order_id = o.order_id AND o.order_id = 16777216::FLOAT",
    ],
)
def test_keys_compared_exactly_are_not(
    large: tuple[Any, OBQCValidator], joined: str
) -> None:
    connection, validator = large
    sql = f"SELECT SUM(o.total) FROM main.orders o JOIN {_EACH} i ON {joined}"
    assert (connection.execute(sql).fetchone()[0] or 0) <= _TOTAL
    assert _warned(validator, sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        # Repeated rows change none of these.
        "SELECT MAX(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.order_id = o.order_id::FLOAT",
        "SELECT COUNT(DISTINCT o.order_id) FROM main.orders o JOIN main.lines i "
        "ON i.order_id = o.order_id::FLOAT",
        "SELECT o.total FROM main.orders o JOIN main.lines i "
        "ON i.order_id = o.order_id::FLOAT",
        "SELECT SUM(o.total) FROM main.orders o SEMI JOIN main.lines i "
        "ON i.order_id = o.order_id::FLOAT",
        "SELECT SUM(o.total) FROM main.orders o WHERE EXISTS (SELECT 1 "
        "FROM main.lines i JOIN main.orders p ON i.order_id = p.order_id::FLOAT)",
        # A FLOAT holds each SMALLINT, a DOUBLE each DECIMAL(9,2).
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.small = o.total::DOUBLE",
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.amount = o.total::DOUBLE",
        # How the tables store the key: no news to each query over them.
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i ON i.big = o.double_",
        # Not known: another schema's table, a call, text.
        "SELECT SUM(o.total) FROM main.orders o JOIN other.lines i "
        "ON i.order_id = o.total",
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.order_id = f(o.order_id)",
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.code = o.order_id",
    ],
)
def test_what_rounding_does_not_repeat_or_is_not_known_is_left(
    large: tuple[Any, OBQCValidator], sql: str
) -> None:
    assert _warned(large[1], sql) == []


def test_the_key_is_named_where_it_is_stored(large: tuple[Any, OBQCValidator]) -> None:
    sql = (
        "WITH a(k) AS (SELECT order_id FROM main.lines), "
        "b AS (SELECT DISTINCT k AS n FROM a) "
        "SELECT SUM(o.total) FROM main.orders o JOIN b ON b.n = o.single"
    )
    assert large[0].execute(sql).fetchone()[0] > _TOTAL
    assert _warned(large[1], sql) == ["lines.order_id"]


def test_a_table_joined_to_its_one_side_is_judged_too(
    large: tuple[Any, OBQCValidator],
) -> None:
    sql = (
        "SELECT SUM(i.amount) FROM main.lines i "
        "JOIN main.orders o ON o.order_id = i.order_id::FLOAT"
    )
    assert large[0].execute(sql).fetchone()[0] > 3
    assert set(_warned(large[1], sql)) == {"orders.order_id", "lines.order_id"}


def test_a_dialect_whose_float_is_a_double_is_read_as_such(
    large: tuple[Any, OBQCValidator],
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM main.orders o JOIN main.lines i "
        "ON i.order_id = CAST(o.order_id AS FLOAT)"
    )
    assert _warned(large[1], sql, "duckdb")
    assert _warned(large[1], sql, "postgresql") == []


def test_a_cte_reads_the_table_of_its_own_name(
    large: tuple[Any, OBQCValidator],
) -> None:
    sql = (
        "WITH lines AS (SELECT DISTINCT order_id FROM lines) SELECT SUM(o.total) "
        "FROM main.orders o JOIN lines ON lines.order_id = o.order_id::FLOAT"
    )
    assert large[0].execute(sql).fetchone()[0] > _TOTAL
    assert _warned(large[1], sql)


def test_a_long_chain_of_ctes_is_followed_once(
    large: tuple[Any, OBQCValidator],
) -> None:
    links = ["c0 AS (SELECT order_id AS a, order_id AS b FROM main.lines)"]
    links += [
        f"c{n} AS (SELECT a + b AS a, b + a AS b FROM c{n - 1})" for n in range(1, 19)
    ]
    sql = (
        f"WITH {', '.join(links)} SELECT SUM(o.total) FROM main.orders o "
        "JOIN c18 ON c18.a = o.order_id::FLOAT"
    )
    parsed = sqlglot.parse_one(sql, read="duckdb")
    started = time.perf_counter()
    rounded_joins(parsed, lambda table, column: frozenset({Held.SMALL}))
    assert time.perf_counter() - started < 2
