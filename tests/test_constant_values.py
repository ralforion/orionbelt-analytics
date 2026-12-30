# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Constants and written lists, each checked against what DuckDB returns."""

from decimal import Decimal

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from src.constant_values import (
    UNKNOWN,
    Held,
    are_one_to,
    elements,
    may_round,
    other_value,
    row_limit,
    same_value,
    value_of,
)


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
        "'a' = 'a'",
        "128::SMALLINT",
        "TRY_CAST(128 AS TINYINT)",
        "TRY_CAST(-129 AS TINYINT)",
        "16777217::FLOAT",
        "16777218::FLOAT",
        "1 OR FALSE",
        "0 OR FALSE",
        "NOT 2",
        "1 AND NULL",
        "2::BOOLEAN",
        "0::BOOLEAN",
        "'true'::BOOLEAN",
        "TRUE::INT",
        "2 BETWEEN 1 AND 2",
        "3 IN (1, 2)",
        "3 IN (1, NULL)",
        "NULL IS NULL",
        "TRUE = 2",
        "NULL IS NOT DISTINCT FROM NULL",
        "1 IS DISTINCT FROM NULL",
        "1 IS NOT DISTINCT FROM 1.0",
        "5 IN (1, 2::FLOAT)",
        "1 BETWEEN 0::FLOAT AND 2",
        "NOT (1 > 2)",
        "FALSE AND NULL",
        "TRUE AND NULL",
        "TRUE OR NULL",
        "1 = 1 OR random() > 2",
        # Of the type of what is beside them, not of what is cast inside.
        "COALESCE(16777217, NULL::FLOAT)",
        "16777217 = 16777216::FLOAT::INT",
        "CASE WHEN 1::FLOAT = 1 THEN 16777217 ELSE 3 END",
        "CASE WHEN TRUE THEN 16777217 ELSE 3::FLOAT END",
        "CASE 2 WHEN 1 THEN 'x' WHEN 2 THEN 'y' END",
        "CASE WHEN NULL THEN 1 END",
        "IF(1 > 2, 'a', 'b')",
        "'a' || 'b'",
        "'a' || NULL",
        "CONCAT('a', NULL, 'b')",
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
    [
        "random()",
        "x + 1",
        "1 / 3",
        "1 % 0",
        "1.5::INT",
        "'x'::INT",
        "LOWER('É')",
        # A collation says.
        "'a' = 'b'",
        # It does not fit, or not each type it may have holds it.
        "128::TINYINT",
        "9007199254740993::DOUBLE",
        "99999999999999999999999999999.0 + 1",
        "123456789 * 123456789",
        "0.1::FLOAT",
        "123456.789::DECIMAL(5, 1)",
        # Written otherwise than it is here.
        "1::DOUBLE::VARCHAR",
        "'1_000'::INT",
        "'\uff11'::INT",
        "'yes'::BOOLEAN",
        "COALESCE('1', 2)",
        # Rounded by the FLOAT beside it.
        "16777217 = 16777216::FLOAT",
        "16777217 IN (16777216, 1::FLOAT)",
        "16777217 BETWEEN 16777216::FLOAT AND 16777216",
        "COALESCE(1, qty)",
        "CASE WHEN x THEN 1 ELSE 1 END",
        "CASE WHEN TRUE THEN 16777217 ELSE x END",
        "[16777216, 16777217][1]",
        "16777217 BETWEEN x AND 16777216",
        "1::FLOAT + 16777216",
        # 0.30000000000000004 where they are DOUBLEs.
        "0.1 + 0.2",
        "x IN (1, 2)",
    ],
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
    ("left", "right", "other"),
    [
        ("1", "2", True),
        ("1", "1.0", False),
        ("1", "NULL", True),
        ("x", "x + 1", True),
        ("x - 1", "x + 1", True),
        ("x + 1", "x + 1.0", False),
        ("x", "y + 1", False),
        ("'a'", "'b'", False),
        ("random()", "random() + 1", False),
    ],
)
def test_two_values_are_told_apart_only_where_they_are_known_to_differ(
    left: str, right: str, other: bool
) -> None:
    assert other_value(_parsed(left), _parsed(right), {"x"}, False) is other
    if "x" in left:
        # NULL, or a FLOAT, for all that is known.
        assert not other_value(_parsed(left), _parsed(right), set(), False)


def test_two_numbers_may_be_one_to_a_float() -> None:
    left, right = _parsed("16777216"), _parsed("16777217")
    assert other_value(left, right, set(), False)
    assert not other_value(left, right, set(), True)
    assert not other_value(_parsed("x"), _parsed("x + 1"), {"x"}, True)


@pytest.mark.parametrize(
    ("sql", "rounded"),
    [
        ("x", False),
        ("x + 1", False),
        ("ABS(x)::INT", False),
        ("x::FLOAT::INT", False),
        ("LENGTH(x)", False),
        ("DATE '2026-01-01'", False),
        ("y", True),
        ("y + 1", True),
        ("x::FLOAT", True),
        ("x + 1::DOUBLE", True),
        ("GREATEST(x, 1::FLOAT)", True),
        ("f(x)", True),
        ("POWER(2, 53)", True),
        ("x / 1", True),
        ("x // 1", False),
        ("SQRT(x)", True),
        ("(SELECT POWER(2, 53))", True),
        ("COUNT(*)", False),
        ("MAX(x) OVER ()", False),
    ],
)
def test_what_is_compared_with_a_float_may_be_rounded(sql: str, rounded: bool) -> None:
    assert may_round(_parsed(sql), {"x"}) is rounded


@pytest.mark.parametrize(
    ("sql", "apart"),
    [
        ("[16777216, 16777217]", True),
        ("[16777216::FLOAT, 16777217]", False),
        ("[16777216, 16777217, NULL::FLOAT]", False),
        ("[16777216::FLOAT, 16777217::DOUBLE]", True),
        # What y holds decides what all of them are.
        ("[16777216, 16777217, y]", False),
        ("[x, x + 1]", True),
        ("[x, x + 1, y]", False),
        ("[x, x + 1, 1::FLOAT]", False),
        ("[16777216::FLOAT::INT, 16777217]", True),
        ("[(1::FLOAT = 1)::INT * 16777216, 16777217]", True),
        ("[COALESCE(16777216, 1::FLOAT), 16777217]", False),
        ("[0, y::INT]", False),
        ("[0, y::INT, 1]", False),
    ],
)
def test_the_elements_of_a_list_are_of_one_type(sql: str, apart: bool) -> None:
    first, second, *_ = elements(_parsed(sql)) or []
    assert other_value(first, second, {"x"}, False) is apart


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
    [
        "[x FOR x IN range(3)]",
        "range(n)",
        "ARRAY(SELECT 1)",
        "range(0, 9, 2)",
        "range(1000)",
        "x",
    ],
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


@pytest.mark.parametrize(
    ("sql", "other", "several"),
    [
        ("n", "n", False),
        ("n", "n::DOUBLE", False),
        ("n", "n / 1", False),
        ("n", "n::FLOAT", True),
        ("big", "big", False),
        ("big", "big::DOUBLE", True),
        ("big", "POWER(2, 53)", True),
        ("big", "9007199254740992 / 1", True),
        ("t", "n", True),
        ("t", "t", False),
        ("t", "'1'", False),
        ("t || ''", "n", True),
        ("t::VARCHAR", "n", True),
        ("COALESCE(t, 'x')", "n", True),
        ("t::INT", "n", False),
        # The text of an integer is one for each, that of two types is not.
        ("n::VARCHAR", "n", False),
        ("COALESCE(n::VARCHAR, (n + 0.5)::VARCHAR)", "n", True),
        ("f(n)", "n", True),
    ],
)
def test_two_values_may_be_equal_to_one(sql: str, other: str, several: bool) -> None:
    columns = {
        "n": frozenset({Held.SMALL}),
        "big": frozenset({Held.EXACT}),
        "t": frozenset({Held.TEXT}),
    }
    assert are_one_to(_parsed(sql), _parsed(other), columns) is several


def test_a_window_is_one_value_only_in_one_row() -> None:
    window = _parsed("COUNT(*) OVER () * 1")
    assert not same_value(window, window.copy())
    assert same_value(window, window.copy(), windowed=True)
    volatile = _parsed("MAX(random()) OVER ()")
    assert not same_value(volatile, volatile.copy(), windowed=True)
