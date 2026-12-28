# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a condition can hold for NULLs, judged against DuckDB."""

import duckdb
import pytest
import sqlglot
from sqlglot import exp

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
        ("'1'", "'01'", True),
        ("'NaN'", "'NaN'", True),
        ("'A1'", "'A2'", False),
        ("''", "'~'", True),  # under one that ignores punctuation
        ("'e'", "'\u00e9'", True),
    ],
)
def test_two_values_differ_only_where_that_is_certain(
    value: str, against: str, holds: bool
) -> None:
    only = stated(sqlglot.parse_one(value))

    def held(column: exp.Column) -> bool | set[str]:
        return True if column.name == "c" else {only or ""}

    tree = sqlglot.parse_one(f"COALESCE(c, {against}) = o")
    assert may_hold(tree, held, kind="text") is holds
    # Beside anything but text, either may be read as another type.
    for other in ("c, d", "CAST(c AS DATE)", "c, 1"):
        tree = sqlglot.parse_one(f"COALESCE({other}, {against}) = o")
        known = {"c": True, "o": {only or ""}}
        assert may_hold(tree, lambda x: known.get(x.name), kind="text")


def test_a_number_is_no_certain_value() -> None:
    """16777216 and 16777217 are one REAL."""
    assert stated(sqlglot.parse_one("16777216")) is None


@pytest.mark.parametrize(
    ("value", "kind", "dialect", "holds"),
    [
        ("CAST(o AS BIGINT)", "exact", "duckdb", False),
        ("CAST(o AS INT)", "exact", "postgres", False),
        ("CAST(o AS VARCHAR)", "exact", "databricks", False),
        ("LOWER(o)", "text", "duckdb", False),
        ("CAST(o AS INT)", "exact", "databricks", True),
        ("TRY_CAST(o AS INT)", "exact", "duckdb", True),
        ("CAST(o AS INT)", "text", "duckdb", True),
        ("CAST(o AS BIGINT)", "", "duckdb", True),
        ("NULLIF(o, 1)", "exact", "duckdb", True),
    ],
)
def test_a_cast_that_holds_the_value_is_not_null(
    value: str, kind: str, dialect: str, holds: bool
) -> None:
    tree = sqlglot.parse_one(f"c IS NOT DISTINCT FROM {value}", read=dialect)
    assert may_hold(tree, lambda x: x.name == "c", dialect, kind) is holds


@pytest.mark.parametrize(
    ("query", "holds"),
    [
        ("SELECT 1 FROM t WHERE t.x = c", False),
        ("SELECT * FROM t WHERE t.x = c", False),
        ("SELECT t.x AS y FROM t JOIN u ON u.x = t.x WHERE t.x = c", False),
        ("SELECT 1 FROM t WHERE t.x = c LIMIT 1", False),
        ("SELECT DISTINCT t.x FROM t WHERE t.x = c", False),
        ("SELECT DISTINCT ON (t.x) t.x FROM t WHERE t.x = c", False),
        ("SELECT t.x FROM t WHERE t.x = c ORDER BY t.x DESC LIMIT 1 OFFSET 0", False),
        ("SELECT * EXCLUDE (x) FROM t WHERE t.x = c", False),
        ("SELECT t.x FROM t WHERE t.x = c GROUP BY t.x HAVING COUNT(*) > 0", False),
        ("SELECT * REPLACE (COUNT(*) AS x) FROM t WHERE t.x = c", True),
        ("SELECT t.* REPLACE (COUNT(*) AS x) FROM t WHERE t.x = c", True),
        ("SELECT COUNT(*) FROM t WHERE t.x = c LIMIT 1", True),
        ("SELECT DISTINCT COUNT(*) FROM t WHERE t.x = c", True),
        ("SELECT COUNT(*) FROM t WHERE t.x = c GROUP BY ROLLUP (t.x)", True),
        (
            "SELECT COUNT(*) FROM t WHERE t.x = c GROUP BY GROUPING SETS ((t.x), ())",
            True,
        ),
        ("SELECT 1 FROM t WHERE t.x IS NOT DISTINCT FROM c", True),
        ("SELECT COUNT(*) FROM t WHERE t.x = c", True),
        ("SELECT HISTOGRAM(t.x) FROM t WHERE t.x = c", True),
        ("SELECT anything(t.x) FROM t WHERE t.x = c", True),
        ("SELECT 1 FROM t WHERE t.x = c ORDER BY COUNT(*)", True),
        ("SELECT 1 FROM t WHERE t.x = c HAVING COUNT(*) = 0", True),
        ("SELECT 1 FROM t WHERE t.x = c GROUP BY ()", True),
        ("SELECT 1 FROM t WHERE t.x = c UNION ALL SELECT 1", True),
    ],
)
def test_exists_is_false_only_where_no_row_can_come(query: str, holds: bool) -> None:
    tree = sqlglot.parse_one(f"EXISTS ({query})", read="duckdb")
    known = {"c": True}
    assert may_hold(tree, lambda x: known.get(x.name), "duckdb") is holds


@pytest.mark.parametrize("kind", ["exact", "date", "", "approx"])
def test_a_text_beside_another_type_is_read_as_that(kind: str) -> None:
    """COALESCE(n, '2') = '2.0' holds for an INTEGER n that is NULL."""
    for one, two in (("'2'", "'2.0'"), ("'2026-01-01'", "'2026-1-1'")):
        tree = sqlglot.parse_one(f"COALESCE(c, {one}) = {two}")
        assert may_hold(tree, lambda _: True, "duckdb", kind)


@pytest.mark.parametrize(
    ("value", "dialect", "holds"),
    [
        ("2", "", False),
        ("-1", "duckdb", False),
        ("1.5", "", False),
        ("COALESCE(o, 0)", "", False),
        ("o + 0", "duckdb", False),
        ("DATE '2026-01-31'", "duckdb", False),
        ("CAST('2026-01-31' AS DATE)", "databricks", False),
        ("CURRENT_DATE", "duckdb", False),
        ("LENGTH(o)", "duckdb", False),
        ("CAST('none' AS DATE)", "databricks", True),
        ("TRY_CAST('none' AS INT)", "duckdb", True),
        ("o / 0", "duckdb", True),
        ("o + 0", "databricks", True),
    ],
)
def test_a_constant_is_not_null(value: str, dialect: str, holds: bool) -> None:
    tree = sqlglot.parse_one(f"c IS NOT DISTINCT FROM {value}", read=dialect or None)
    assert may_hold(tree, lambda x: x.name == "c", dialect, "exact") is holds


@pytest.mark.parametrize(
    ("value", "dialect", "holds"),
    [
        ("TRIM(o)", "duckdb", False),
        ("RTRIM(o, ' ')", "duckdb", False),
        ("TRIM(o, p)", "duckdb", True),
        ("RTRIM(o, p)", "duckdb", True),
        ("LTRIM(o, p)", "duckdb", True),
        ("TRIM(BOTH p FROM o)", "mysql", True),
        ("CURRENT_DATE", "bigquery", False),
        ("CURRENT_DATE(p)", "bigquery", True),
        ("CURRENT_TIMESTAMP", "duckdb", False),
        ("SAFE_CAST(o AS STRING)", "bigquery", False),
        ("CAST(o AS STRING FORMAT 'x')", "bigquery", True),
        ("TRY_CAST(o AS VARCHAR(2))", "snowflake", True),
        ("TRY_CAST('2026-01-31' AS DATE)", "duckdb", False),
        ("TRY_CAST('2026-01-31 10:00:00' AS TIMESTAMP)", "duckdb", False),
        ("TRY_CAST('20260131' AS DATE)", "duckdb", True),
        ("TRY_CAST('2026-W05-6' AS DATE)", "duckdb", True),
        ("TRY_CAST('2026-02-30' AS DATE)", "duckdb", True),
        ("TRY_CAST('1500-01-01 00:00:00' AS TIMESTAMP_NS)", "duckdb", True),
    ],
)
def test_every_argument_may_make_a_value_null(
    value: str, dialect: str, holds: bool
) -> None:
    tree = sqlglot.parse_one(f"c IS NOT DISTINCT FROM {value}", read=dialect)
    known = {"c": True, "o": False}
    assert may_hold(tree, lambda x: known.get(x.name), dialect, "text") is holds


@pytest.mark.parametrize(
    "condition",
    [
        "c > ALL (SELECT 1 WHERE FALSE)",
        "c = ALL (SELECT 1 WHERE FALSE)",
        "c <> ALL (SELECT 1 WHERE FALSE)",
        "NOT (c = ANY (SELECT 1 WHERE FALSE))",
    ],
)
def test_null_compares_with_each_of_no_values(condition: str) -> None:
    ((rows,),) = (
        duckdb.connect()
        .execute(f"SELECT COUNT(*) FROM (SELECT NULL::INT AS c) WHERE {condition}")
        .fetchall()
    )
    assert rows == 1
    assert may_hold(sqlglot.parse_one(condition, read="duckdb"), lambda _: True)
