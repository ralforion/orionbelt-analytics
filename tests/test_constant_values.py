# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Constants and written lists, each checked against what DuckDB returns."""

from decimal import Decimal

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from src.constant_values import UNKNOWN, elements, row_limit, same_value, value_of


def _parsed(sql: str) -> exp.Expr:
    return sqlglot.parse_one(sql, dialect="duckdb")


@pytest.mark.parametrize(
    "sql",
    [
        "-1",
        "ABS(-1)",
        "SIGN(-3)",
        "2 * (3 - 1) + 1",
        "-7 % 3",
        "7 % -3",
        "'01'::INT",
        "' 7 '::INT",
        "12::VARCHAR",
        "3::DOUBLE",
        "LOWER('Ab')",
        "UPPER('Ab')",
        "COALESCE(NULL, 4)",
        "NULL + 1",
        "ABS(NULL)",
        "1 = 1.0",
        "2 < 1",
        "'a' = 'b'",
        "NOT (1 > 2)",
        "FALSE AND NULL",
        "TRUE AND NULL",
        "TRUE OR NULL",
        "1 = 1 OR random() > 2",
    ],
)
def test_a_constant_has_the_value_duckdb_gives_it(sql: str) -> None:
    (expected,) = duckdb.execute(f"SELECT {sql}").fetchone() or ()
    value = value_of(_parsed(sql))
    assert value is not UNKNOWN
    if isinstance(value, Decimal):
        assert value == Decimal(str(expected))
    else:
        assert value == expected and type(value) is type(expected)


@pytest.mark.parametrize(
    "sql",
    ["random()", "x + 1", "1 / 3", "1 % 0", "1.5::INT", "'x'::INT", "LOWER('É')"],
)
def test_what_is_not_worked_out_is_unknown(sql: str) -> None:
    assert value_of(_parsed(sql)) is UNKNOWN


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("1", "1.0", True),
        ("ABS(-1)", "1", True),
        ("1", "2", False),
        ("x + 1", "x + 1", True),
        ("x", "x + 1", False),
        ("uuid()", "uuid()", False),
        ("random()", "random()", False),
        ("my_function(x)", "my_function(x)", False),
        ("NULL", "NULL", True),
    ],
)
def test_equal_text_is_an_equal_value_only_of_what_returns_one(
    left: str, right: str, same: bool
) -> None:
    assert same_value(_parsed(left), _parsed(right)) is same


@pytest.mark.parametrize(
    "sql",
    [
        "[1, 2]",
        "([1])",
        "[]",
        "NULL::INT[]",
        "['1', '2']::INT[]",
        "TRY_CAST([1] AS INT[])",
        "range(3)",
        "range(2, 1)",
        "generate_series(1, 1 + 1)",
    ],
)
def test_a_written_list_holds_what_duckdb_unnests(sql: str) -> None:
    rows = duckdb.execute(f"SELECT UNNEST({sql})").fetchall()
    held = elements(_parsed(sql))
    assert held is not None
    assert [(value_of(e),) for e in held] == rows


@pytest.mark.parametrize(
    "sql",
    ["[x FOR x IN range(3)]", "range(n)", "ARRAY(SELECT 1)", "range(0, 9, 2)", "x"],
)
def test_a_list_that_is_not_written_is_not_counted(sql: str) -> None:
    assert elements(_parsed(sql)) is None


@pytest.mark.parametrize(
    ("clause", "rows"),
    [
        ("LIMIT 1", 1),
        ("LIMIT (1)", 1),
        ("LIMIT 1 + 1", 2),
        ("LIMIT 0", 0),
        ("LIMIT 1.4", 1),
        ("FETCH FIRST ROW ONLY", 1),
        ("LIMIT 1%", None),
        ("LIMIT 1 PERCENT", None),
        ("LIMIT ?", None),
        ("", None),
    ],
)
def test_a_limit_states_its_rows(clause: str, rows: int | None) -> None:
    assert row_limit(_parsed(f"SELECT x FROM t {clause}")) == rows
