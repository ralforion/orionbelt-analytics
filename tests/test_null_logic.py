# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a condition can hold for NULLs, judged against DuckDB."""

import duckdb
import pytest
import sqlglot

from src.null_logic import may_hold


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
