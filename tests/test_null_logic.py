# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a condition can hold for NULLs, judged against DuckDB."""

import duckdb
import pytest
import sqlglot

from src.null_logic import may_hold, stated


@pytest.mark.parametrize(
    ("condition", "holds"),
    [
        ("c = o", False),
        ("c <> o", False),
        ("c IS NOT DISTINCT FROM o", True),
        ("c IS DISTINCT FROM o", False),
        ("NOT (c IS DISTINCT FROM o)", True),
        ("(c = o) IS NULL", True),
        ("(c = o) IS NOT TRUE", True),
        ("NOT (c = o)", False),
        ("c = o OR x = 'a'", True),
        ("c IS NULL AND o = 'a'", False),
        ("c IS NULL OR o = 'a'", True),
        ("c LIKE 'a%'", False),
        ("c NOT LIKE 'a%'", False),
        ("c BETWEEN 'a' AND 'b'", False),
        ("c NOT IN ('a', 'b')", False),
        ("c NOT IN (SELECT 'a' WHERE FALSE)", True),
        ("c IN (SELECT 'a' WHERE FALSE)", False),
        ("LENGTH(CAST(c AS VARCHAR)) + 1 > 0", False),
        ("COALESCE(c, o) IS NULL", True),
        ("COALESCE(c, 'a') IS NULL", False),
        ("COALESCE(c, x) = 'a'", True),
        ("NULLIF(c, 'a') = 'a'", False),
        ("CASE WHEN c IS NULL THEN o IS NULL ELSE c = o END", True),
        ("CASE WHEN c = o THEN TRUE END", False),
        ("CASE c WHEN 'a' THEN FALSE ELSE TRUE END", True),
        ("CAST((c = o) AS BOOLEAN)", False),
        ("x = 'a'", True),
        ("CONCAT(c, '') = CONCAT(o, '')", True),
        ("1", True),
    ],
)
def test_a_condition_where_two_columns_are_null(condition: str, holds: bool) -> None:
    ((rows,),) = (
        duckdb.connect()
        .execute(
            "SELECT COUNT(*) FROM (SELECT NULL::VARCHAR AS c, NULL::VARCHAR AS o, x "
            f"FROM (VALUES ('a'), ('b'), (NULL)) t(x)) WHERE {condition}"
        )
        .fetchall()
    )
    assert (rows > 0) is holds
    tree = sqlglot.parse_one(condition, read="duckdb")
    assert may_hold(tree, lambda column: column.name in ("c", "o")) is holds


@pytest.mark.parametrize(
    ("condition", "dialect", "holds"),
    [
        ("c IN ('a', 'b')", "clickhouse", False),
        ("c IN ('a', NULL)", "clickhouse", True),
        ("c NOT IN ('a', 'b')", "clickhouse", True),
        ("CASE c WHEN NULL THEN 1 ELSE 0 END = 1", "clickhouse", True),
        ("c NOT IN ('a', 'b')", "postgres", False),
        ("c = NULL", "postgres", True),
        ("c = NULL", "duckdb", False),
    ],
)
def test_a_setting_may_let_null_match(
    condition: str, dialect: str, holds: bool
) -> None:
    """ClickHouse's transform_null_in, PostgreSQL's transform_null_equals."""
    tree = sqlglot.parse_one(condition, read=dialect)
    assert may_hold(tree, lambda _: True, dialect) is holds


@pytest.mark.parametrize(
    ("value", "against", "holds"),
    [
        ("'a'", "'b'", False),
        ("'a'", "'A'", True),  # under a collation that ignores case
        ("'a'", "'a '", True),
        ("'1'", "1.0", True),
        ("1", "-1", False),
        ("'2024-01-01'", "'2024-1-1'", True),
        ("'e'", "'\u00e9'", True),
    ],
)
def test_two_values_differ_only_where_that_is_certain(
    value: str, against: str, holds: bool
) -> None:
    only = stated(sqlglot.parse_one(value))
    tree = sqlglot.parse_one(f"COALESCE(c, {against}) = o")
    assert (
        may_hold(tree, lambda column: True if column.name == "c" else {only}) is holds
    )
