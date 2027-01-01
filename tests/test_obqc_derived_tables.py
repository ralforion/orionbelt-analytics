# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A fan-out inside a CTE or derived table is judged where its rows are added up.

``WITH x AS (SELECT o.total FROM orders o JOIN order_items oi ...) SELECT
SUM(total) FROM x`` sums each order once per item. The CTE aggregates nothing
and the outer query joins nothing, so judged SELECT by SELECT it passed. OBQC
now also judges the query with its CTEs and derived tables written into their
readers -- only those that keep their rows, so the patterns that undo a
fan-out (pre-aggregation, DISTINCT, ROW_NUMBER() = 1) still pass.
"""

import pytest
import sqlglot

from src.database_manager import ColumnInfo, TableInfo
from src.derived_inlining import MAX_VARIANTS, _sees, inlined, worth_inlining
from src.obqc_validator import OBQCSeverity, OBQCValidator
from src.ontology_generator import OntologyGenerator

VOCAB = "http://example.com/ontology/"


def _table(name: str, columns: str, *refs: tuple[str, str]) -> TableInfo:
    """*columns* as "name:type ..."; the first is the primary key."""
    cols = [c.split(":") for c in columns.split()]
    keys = {column for column, _ in refs}
    return TableInfo(
        name=name,
        schema="shop",
        columns=[
            ColumnInfo(
                name=n,
                data_type=t,
                is_nullable=True,
                is_primary_key=i == 0,
                is_foreign_key=n in keys,
            )
            for i, (n, t) in enumerate(cols)
        ],
        primary_keys=[cols[0][0]],
        foreign_keys=[
            {"column": c, "referenced_table": t, "referenced_column": "id"}
            for c, t in refs
        ],
    )


def _validator(upper: bool = False) -> OBQCValidator:
    def name(n: str) -> str:
        return n.upper() if upper else n

    def table(n: str, columns: str, *refs: tuple[str, str]) -> TableInfo:
        cols = " ".join(
            f"{name(c.split(':')[0])}:{c.split(':')[1]}" for c in columns.split()
        )
        return _table(name(n), cols, *((name(c), name(t)) for c, t in refs))

    tables = [
        table("customers", "id:integer name:varchar"),
        table(
            "orders",
            "id:integer customer_id:integer total:decimal",
            ("customer_id", "customers"),
        ),
        table(
            "order_items",
            "id:integer order_id:integer quantity:integer price:decimal",
            ("order_id", "orders"),
        ),
        table(
            "payments",
            "id:integer order_id:integer amount:decimal",
            ("order_id", "orders"),
        ),
    ]
    generator = OntologyGenerator(base_uri=VOCAB)
    generator.generate_from_schema(tables)
    v = OBQCValidator()
    v.load_ontology(generator.graph, VOCAB)
    return v


@pytest.fixture(scope="module")
def validator() -> OBQCValidator:
    return _validator()


FAN_OUT = "FROM orders o JOIN order_items oi ON oi.order_id = o.id"

WRONG = {
    "a CTE summed outside": (
        f"WITH x AS (SELECT o.total {FAN_OUT}) SELECT SUM(total) FROM x"
    ),
    "a derived table in FROM": (
        f"SELECT SUM(t) FROM (SELECT o.total AS t {FAN_OUT}) d"
    ),
    "a derived table joined": (
        "SELECT c.name, SUM(x.total) FROM customers c "
        f"JOIN (SELECT o.customer_id, o.total {FAN_OUT}) x "
        "ON x.customer_id = c.id GROUP BY c.name"
    ),
    "a CTE read twice": (
        f"WITH x AS (SELECT o.total {FAN_OUT}) "
        "SELECT (SELECT SUM(total) FROM x), (SELECT COUNT(*) FROM x)"
    ),
    "chained CTEs": (
        f"WITH x AS (SELECT o.total {FAN_OUT}), y AS (SELECT total FROM x) "
        "SELECT SUM(total) FROM y"
    ),
    "a UNION ALL leg that fans out": (
        "WITH legs AS ("
        f"SELECT o.customer_id, o.total AS t, NULL AS q {FAN_OUT} "
        "UNION ALL SELECT o.customer_id, NULL, oi.quantity "
        "FROM order_items oi JOIN orders o ON o.id = oi.order_id) "
        "SELECT customer_id, SUM(t), SUM(q) FROM legs GROUP BY customer_id"
    ),
    "unqualified columns inside": (
        "WITH x AS (SELECT total, quantity FROM orders "
        "JOIN order_items ON order_id = orders.id) SELECT SUM(total) FROM x"
    ),
    "a star inside": (f"WITH x AS (SELECT * {FAN_OUT}) SELECT SUM(total) FROM x"),
}

RIGHT = {
    "legs that each read their own fact": (
        "WITH legs AS (SELECT o.customer_id, oi.quantity * oi.price AS ordered, "
        "NULL AS paid FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "UNION ALL SELECT o.customer_id, NULL, p.amount FROM payments p "
        "JOIN orders o ON o.id = p.order_id) "
        "SELECT customer_id, SUM(ordered), SUM(paid) FROM legs GROUP BY customer_id"
    ),
    "grouped at the item's grain": (
        f"WITH x AS (SELECT o.total, oi.id AS item {FAN_OUT}) "
        "SELECT item, SUM(total) FROM x GROUP BY item"
    ),
    "one row per order by ROW_NUMBER": (
        "SELECT SUM(total) FROM (SELECT o.total, ROW_NUMBER() OVER "
        f"(PARTITION BY o.id ORDER BY oi.id) AS rn {FAN_OUT}) d WHERE rn = 1"
    ),
    "a DISTINCT CTE": (
        f"WITH x AS (SELECT DISTINCT o.id, o.total {FAN_OUT}) "
        "SELECT SUM(total) FROM x"
    ),
    "pre-aggregated": (
        "WITH i AS (SELECT order_id, COUNT(*) AS n FROM order_items "
        "GROUP BY order_id) SELECT SUM(o.total), SUM(i.n) FROM orders o "
        "JOIN i ON i.order_id = o.id"
    ),
    "the many side summed": (
        f"WITH x AS (SELECT o.customer_id, oi.quantity {FAN_OUT}) "
        "SELECT customer_id, SUM(quantity) FROM x GROUP BY 1"
    ),
    "lookups only": (
        "WITH x AS (SELECT c.name, o.total FROM orders o "
        "JOIN customers c ON c.id = o.customer_id) "
        "SELECT name, SUM(total) FROM x GROUP BY name"
    ),
    "a semi-join inside": (
        "WITH x AS (SELECT o.total FROM orders o WHERE EXISTS "
        "(SELECT 1 FROM order_items oi WHERE oi.order_id = o.id)) "
        "SELECT SUM(total) FROM x"
    ),
    "a CTE named like the table it reads": (
        "WITH orders AS (SELECT * FROM orders WHERE total > 0) "
        "SELECT SUM(o.total) FROM orders o"
    ),
    "an aggregate repeats cannot change": (
        f"WITH x AS (SELECT o.total {FAN_OUT}) SELECT MAX(total) FROM x"
    ),
    "a recursive CTE": (
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r "
        "WHERE n < 3) SELECT SUM(n) FROM r"
    ),
}


@pytest.mark.parametrize("sql", WRONG.values(), ids=WRONG.keys())
def test_a_fan_out_inside_is_blocked_where_it_is_summed(
    validator: OBQCValidator, sql: str
) -> None:
    result = validator.validate(sql, dialect="duckdb")
    assert not result.is_valid and result.fan_trap_blocking
    (issue,) = [
        i
        for i in result.issues
        if i.issue_type.name == "FAN_TRAP_DETECTED" and i.severity == OBQCSeverity.ERROR
    ]
    assert issue.message.endswith(OBQCValidator.INLINED_NOTE)
    assert issue.location == "Inside a CTE or derived table"
    (finding,) = result.to_dict()["obqc_fan_trap"]["findings"]
    assert finding["kind"] == "measure_across_fan_out"
    assert finding["measure_table"] == "orders"
    assert finding["fan_out_table"] == "order_items"


@pytest.mark.parametrize("sql", RIGHT.values(), ids=RIGHT.keys())
def test_what_keeps_each_row_once_still_passes(
    validator: OBQCValidator, sql: str
) -> None:
    result = validator.validate(sql, dialect="duckdb")
    assert result.is_valid, [i.message for i in result.issues]
    assert not result.fan_trap_risk


def test_a_fan_out_the_query_shows_is_reported_once(validator: OBQCValidator) -> None:
    """Written in, the outer query's own fan-out is the same finding."""
    sql = (
        "WITH o AS (SELECT * FROM orders) SELECT SUM(o.total) FROM o "
        "JOIN order_items oi ON oi.order_id = o.id"
    )
    result = validator.validate(sql, dialect="duckdb")
    assert not result.is_valid
    assert len(result.fan_trap_findings) == 1


def test_allow_fan_out_downgrades_it_like_any_other(validator: OBQCValidator) -> None:
    result = validator.validate(WRONG["a CTE summed outside"], allow_fan_out=True)
    assert result.is_valid
    assert result.fan_trap_risk and result.fan_trap_overridden
    assert not result.fan_trap_blocking


def test_upper_case_names_are_followed_too() -> None:
    """Snowflake folds unquoted names to upper case, as its tables are named."""
    result = _validator(upper=True).validate(
        WRONG["a CTE summed outside"], dialect="snowflake"
    )
    assert not result.is_valid and result.fan_trap_blocking


def test_an_outer_join_to_a_derived_table_of_joins_is_judged_as_inner(
    validator: OBQCValidator,
) -> None:
    """x repeats each order once per line, and the outer join passes them on.

    sqlglot writes no relation in across an outer join; with the join inner,
    which repeats a matched row as often, it is written in and judged.
    """
    sql = (
        "SELECT SUM(x.total) FROM customers c "
        f"LEFT JOIN (SELECT o.customer_id, o.total {FAN_OUT}) x "
        "ON x.customer_id = c.id"
    )
    result = validator.validate(sql, dialect="duckdb")
    assert not result.is_valid and result.fan_trap_blocking


# --- The rewrite itself -----------------------------------------------------------


def test_only_queries_that_aggregate_over_a_relation_are_rewritten() -> None:
    assert not worth_inlining(sqlglot.parse_one("SELECT SUM(total) FROM orders"))
    assert not worth_inlining(
        sqlglot.parse_one("WITH x AS (SELECT total FROM orders) SELECT total FROM x")
    )
    assert worth_inlining(sqlglot.parse_one(WRONG["a CTE summed outside"]))


def test_the_rewrite_leaves_the_query_alone() -> None:
    parsed = sqlglot.parse_one(WRONG["a CTE read twice"], dialect="duckdb")
    before = parsed.sql()
    (merged,) = inlined(parsed, "duckdb")
    assert parsed.sql() == before
    assert merged.find(sqlglot.exp.With) is None


def test_each_union_branch_is_its_own_variant() -> None:
    parsed = sqlglot.parse_one(WRONG["a UNION ALL leg that fans out"], dialect="duckdb")
    variants = inlined(parsed, "duckdb")
    # One per branch, the union gone from each; what lies outside the union
    # is in every one of them.
    assert len(variants) == 2
    assert all("UNION" not in v.sql() for v in variants)


def test_the_variants_are_capped() -> None:
    legs = " UNION ALL ".join(f"SELECT {i} AS v" for i in range(MAX_VARIANTS * 2))
    parsed = sqlglot.parse_one(f"SELECT SUM(v) FROM ({legs}) u", dialect="duckdb")
    assert len(inlined(parsed, "duckdb")) == MAX_VARIANTS


def test_a_query_it_cannot_qualify_judges_nothing_more() -> None:
    parsed = sqlglot.parse_one(
        "WITH x AS (SELECT a FROM t) SELECT SUM(x.a) FROM x JOIN x USING (a, a)",
        dialect="duckdb",
    )
    # Whatever sqlglot makes of it, no exception reaches the caller.
    assert isinstance(inlined(parsed, "duckdb"), list)


# --- Review findings: evidence, scoping, limits, nesting, cost ---------------------


@pytest.fixture(scope="module")
def evidence() -> OBQCValidator:
    """orders.customer_id is only guessed; orders.referrer_id is declared."""

    def col(name: str, data_type: str = "integer", fk: bool = False) -> ColumnInfo:
        return ColumnInfo(
            name=name,
            data_type=data_type,
            is_nullable=True,
            is_primary_key=name == "id",
            is_foreign_key=fk,
        )

    tables = [
        TableInfo(
            name="customers",
            schema="main",
            columns=[col("id"), col("credit", "decimal")],
            primary_keys=["id"],
            foreign_keys=[],
        ),
        TableInfo(
            name="orders",
            schema="main",
            columns=[
                col("id"),
                col("customer_id"),
                col("referrer_id", fk=True),
                col("total", "decimal"),
            ],
            primary_keys=["id"],
            foreign_keys=[
                {
                    "column": "referrer_id",
                    "referenced_table": "customers",
                    "referenced_column": "id",
                }
            ],
        ),
    ]
    generator = OntologyGenerator(base_uri=VOCAB)
    generator.generate_from_schema(tables)
    v = OBQCValidator()
    v.load_ontology(generator.graph, VOCAB)
    return v


def _severities(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [
        i.severity.value
        for i in result.issues
        if i.issue_type.name == "FAN_TRAP_DETECTED" and i.severity.value != "info"
    ]


def test_firmer_evidence_inside_replaces_a_guess_outside(
    evidence: OBQCValidator,
) -> None:
    """The same tables, a guessed key outside and a declared one inside."""
    guessed = (
        "SELECT SUM(c.credit) FROM customers c JOIN orders o ON o.customer_id = c.id"
    )
    alone = evidence.validate(guessed, dialect="duckdb")
    assert alone.is_valid and _severities(alone) == ["warning"]
    both = evidence.validate(
        "SELECT SUM(c.credit) + (SELECT SUM(credit) FROM (SELECT c2.credit "
        "FROM customers c2 JOIN orders o2 ON o2.referrer_id = c2.id) d) "
        "FROM customers c JOIN orders o ON o.customer_id = c.id",
        dialect="duckdb",
    )
    assert not both.is_valid and both.fan_trap_blocking
    assert _severities(both) == ["error"]
    (finding,) = both.fan_trap_findings
    assert finding["assumed"] is False
    assert finding["relationship"] == "orders.referrer_id -> customers.id"


@pytest.mark.parametrize("operator", ["=", "IS NOT DISTINCT FROM"])
@pytest.mark.parametrize(
    "source",
    [
        "customers c JOIN orders o ON {}",
        "customers c JOIN orders o ON o.total > 0 WHERE {}",
        "customers c, orders o WHERE {}",
    ],
)
def test_a_null_safe_equality_says_which_key_it_compares(
    evidence: OBQCValidator, source: str, operator: str
) -> None:
    """The guessed customer_id, which warns; not the declared referrer_id."""
    source = source.format(f"c.id {operator} o.customer_id")
    result = evidence.validate(f"SELECT SUM(c.credit) FROM {source}", dialect="duckdb")
    assert result.is_valid and _severities(result) == ["warning"]
    (finding,) = result.fan_trap_findings
    assert finding["assumed"] is True


def test_a_join_moved_out_of_a_cte_keeps_the_key_it_compares(
    evidence: OBQCValidator,
) -> None:
    """Wrapping orders in a CTE must not trade the guessed key for the declared."""
    result = evidence.validate(
        "WITH o2 AS (SELECT * FROM orders) SELECT SUM(c.credit) FROM customers c "
        "JOIN o2 ON o2.customer_id = c.id",
        dialect="duckdb",
    )
    assert result.is_valid and _severities(result) == ["warning"]
    (finding,) = result.fan_trap_findings
    assert finding["relationship"] == "orders.customer_id -> customers.id"


def test_the_joins_keep_their_conditions_when_reordered() -> None:
    parsed = sqlglot.parse_one(WRONG["a derived table joined"], dialect="duckdb")
    (merged,) = inlined(parsed, "duckdb")
    sql = merged.sql(dialect="duckdb")
    assert "JOIN customers AS c ON o.customer_id = c.id" in sql
    assert "WHERE" not in sql


def test_a_cte_sees_only_the_ctes_declared_before_it(
    validator: OBQCValidator,
) -> None:
    """x reads the table orders; the CTE named orders after it fans out."""
    sql = (
        f"WITH x AS (SELECT total FROM orders), orders AS (SELECT o.total {FAN_OUT}) "
        "SELECT SUM(total) FROM x"
    )
    result = validator.validate(sql, dialect="duckdb")
    assert result.is_valid and not result.fan_trap_risk


def test_an_inner_with_hides_an_outer_name(validator: OBQCValidator) -> None:
    sql = (
        f"WITH x AS (SELECT o.total {FAN_OUT}) "
        "SELECT SUM(total) FROM (WITH x AS (SELECT total FROM orders) "
        "SELECT total FROM x) d"
    )
    assert validator.validate(sql, dialect="duckdb").is_valid


def test_a_union_that_limits_its_rows_is_left_as_written(
    validator: OBQCValidator,
) -> None:
    sql = (
        f"SELECT SUM(total) FROM (SELECT o.total {FAN_OUT} "
        "UNION ALL SELECT total FROM orders LIMIT 1) x"
    )
    assert validator.validate(sql, dialect="duckdb").is_valid


def test_a_union_read_by_a_union_is_written_in_with_it(
    validator: OBQCValidator,
) -> None:
    sql = (
        f"WITH a AS (SELECT o.total AS t {FAN_OUT} UNION ALL SELECT total FROM orders), "
        "b AS (SELECT t FROM a UNION ALL SELECT total FROM orders) "
        "SELECT SUM(t) FROM b"
    )
    result = validator.validate(sql, dialect="duckdb")
    assert not result.is_valid and result.fan_trap_blocking


def test_the_cap_counts_choices_of_branches() -> None:
    """40 branches under an outer join: 32 choices, each also with it inner."""
    legs = " UNION ALL ".join(
        f"SELECT m.id FROM orders m JOIN customers c ON c.id = m.customer_id "
        f"WHERE m.total > {i}"
        for i in range(40)
    )
    parsed = sqlglot.parse_one(
        f"SELECT SUM(c.id) FROM customers c LEFT JOIN ({legs}) u ON u.id = c.id",
        dialect="duckdb",
    )
    assert len(inlined(parsed, "duckdb")) == 2 * MAX_VARIANTS


def test_the_cap_holds_before_the_copies() -> None:
    """128 branches: at most MAX_VARIANTS copies of the query are made."""
    from unittest import mock

    from sqlglot import exp

    from src import derived_inlining

    legs = " UNION ALL ".join(f"SELECT {i} AS v" for i in range(128))
    parsed = sqlglot.parse_one(f"SELECT SUM(v) FROM ({legs}) u", dialect="duckdb")
    copies = {"n": 0}
    original = exp.Expression.copy

    def counting(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if isinstance(self, exp.Select) and self.parent is None:
            copies["n"] += 1
        return original(self, *args, **kwargs)

    with mock.patch.object(exp.Expression, "copy", counting):
        variants = derived_inlining.inlined(parsed, "duckdb")
    assert len(variants) == MAX_VARIANTS
    # The parse is copied once to qualify it; then one copy per variant.
    assert copies["n"] <= MAX_VARIANTS + 1


@pytest.mark.parametrize(
    "sql",
    [
        f"WITH x AS (SELECT o.total {FAN_OUT}) SELECT SUM(t) FROM x AS y(t)",
        f"WITH x AS (SELECT o.id, o.total {FAN_OUT}) SELECT SUM(u) FROM x AS y(i, u)",
        f"WITH x AS (SELECT o.total {FAN_OUT} UNION ALL SELECT total FROM orders) "
        "SELECT SUM(t) FROM x AS y(t)",
    ],
)
def test_a_reference_renaming_the_outputs_keeps_them(
    validator: OBQCValidator, sql: str
) -> None:
    """FROM x AS y(t): y.t is the body's first output, written in or not."""
    result = validator.validate(sql, dialect="duckdb")
    assert not result.is_valid and result.fan_trap_blocking


def test_a_column_list_the_body_cannot_take_judges_as_written() -> None:
    for sql in (
        # More names than outputs.
        f"WITH x AS (SELECT o.total {FAN_OUT}) SELECT SUM(t) FROM x AS y(t, u)",
        # A star whose columns are not known without a schema.
        f"WITH x AS (SELECT * {FAN_OUT}) SELECT SUM(t) FROM x AS y(t)",
    ):
        assert inlined(sqlglot.parse_one(sql, dialect="duckdb"), "duckdb") == []


def _chain(stages: int) -> str:
    """Each stage joins its predecessor to itself: twice the copies a stage."""
    ctes = [f"s0 AS (SELECT o.total AS t {FAN_OUT})"] + [
        f"s{i} AS (SELECT a.t FROM s{i - 1} a JOIN s{i - 1} b ON a.t = b.t)"
        for i in range(1, stages + 1)
    ]
    return f"WITH {', '.join(ctes)} SELECT SUM(t) FROM s{stages}"


def test_writing_ctes_in_has_a_budget(validator: OBQCValidator) -> None:
    """Ten stages would copy the first body 1,024 times: judged as written."""
    assert inlined(sqlglot.parse_one(_chain(10), dialect="duckdb"), "duckdb") == []
    # Within the budget, the same shape is written in and judged.
    result = validator.validate(_chain(2), dialect="duckdb")
    assert not result.is_valid and result.fan_trap_blocking


def test_a_relation_that_only_filters_a_table_keeps_its_join() -> None:
    """Written in where it stands: same join, same method, filter in its ON."""
    parsed = sqlglot.parse_one(
        "SELECT SUM(o.total) FROM order_items i "
        "ASOF JOIN (SELECT * FROM orders WHERE total > 0) o "
        "ON o.id = i.order_id AND o.id <= i.order_id",
        dialect="duckdb",
    )
    (merged,) = inlined(parsed, "duckdb")
    (join,) = merged.args["joins"]
    assert join.args.get("method") == "ASOF"
    assert isinstance(join.this, sqlglot.exp.Table)
    assert (join.this.name, join.this.alias) == ("orders", "o")
    assert "o.total > 0" in join.args["on"].sql()


def test_a_subquery_in_a_filter_leaves_the_rows_as_they_are() -> None:
    from src.derived_inlining import keeps_rows

    assert keeps_rows(
        sqlglot.parse_one(
            "SELECT * FROM order_items WHERE qty >= (SELECT MAX(qty) FROM order_items)"
        )
    )
    assert not keeps_rows(sqlglot.parse_one("SELECT MAX(qty) FROM order_items"))


def test_a_renamed_output_is_read_as_the_column_it_renames() -> None:
    parsed = sqlglot.parse_one(
        "SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN (SELECT order_id AS oid FROM order_items WHERE qty > 0) x "
        "ON x.oid = o.id",
        dialect="duckdb",
    )
    (merged,) = inlined(parsed, "duckdb")
    (join,) = merged.args["joins"]
    assert join.side == "LEFT"
    assert (join.this.name, join.this.alias) == ("order_items", "x")
    assert "x.order_id = o.id" in join.args["on"].sql()


def test_a_relation_in_from_before_a_right_join_is_written_in() -> None:
    parsed = sqlglot.parse_one(
        "SELECT SUM(o.total) FROM (SELECT * FROM order_items WHERE qty > 0) x "
        "RIGHT JOIN orders o ON x.order_id = o.id",
        dialect="duckdb",
    )
    (merged,) = inlined(parsed, "duckdb")
    assert merged.args["from_" if "from_" in merged.args else "from"].this.name == (
        "order_items"
    )
    (join,) = merged.args["joins"]
    assert join.side == "RIGHT"
    assert "x.qty > 0" in join.args["on"].sql()


@pytest.mark.parametrize(
    ("relation", "written"),
    [
        # The correlated column is the relation's line, not the reader's o.
        (
            "SELECT * FROM order_items o WHERE o.id = "
            "(SELECT MAX(x.id) FROM order_items x WHERE x.order_id = o.order_id)",
            "WHERE x.order_id = i.order_id",
        ),
        # The subquery's own i keeps reading its own rows, renamed.
        (
            "SELECT * FROM order_items z WHERE z.id = "
            "(SELECT MAX(i.id) FROM order_items i WHERE i.order_id = z.order_id)",
            "FROM order_items AS i_1 WHERE i_1.order_id = i.order_id",
        ),
    ],
)
def test_a_correlated_column_still_reads_the_relations_table(
    relation: str, written: str
) -> None:
    parsed = sqlglot.parse_one(
        f"SELECT SUM(o.total) FROM orders o LEFT JOIN ({relation}) i "
        "ON i.order_id = o.id",
        dialect="duckdb",
    )
    (merged,) = inlined(parsed, "duckdb")
    assert written in merged.sql("duckdb")


@pytest.mark.parametrize(
    ("relation", "written"),
    [
        (
            "(SELECT t.order_id FROM order_items AS t(real_id, order_id, id) "
            "WHERE t.id = 10) i",
            "LEFT JOIN order_items AS i(real_id, order_id, id) ON i.order_id = o.id "
            "AND i.id = 10",
        ),
        (
            "(SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
            "FROM order_items x SEMI JOIN orders r ON r.id = x.order_id "
            "WHERE x.qty = r.qty)) i",
            "WHERE x.qty = i.qty",
        ),
        # Inside a LATERAL relation or an UNNEST, r is the one before it.
        (
            "(SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
            "FROM order_items x JOIN LATERAL (SELECT r.qty AS qty) r "
            "ON x.qty = r.qty)) i",
            "JOIN LATERAL (SELECT i.qty AS qty) AS r ON x.qty = r.qty",
        ),
        (
            "(SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
            "FROM order_items x JOIN UNNEST([r.qty]) AS r(qty) "
            "ON x.qty = r.qty)) i",
            "JOIN UNNEST([i.qty]) AS r(qty) ON x.qty = r.qty",
        ),
        # The relation's own column list names its outputs by position.
        (
            "(SELECT order_id, id FROM order_items WHERE qty > 0) AS i(oid, line)",
            "ON i.order_id = o.id AND i.qty > 0",
        ),
    ],
)
def test_names_keep_reading_what_they_read_once_written_in(
    relation: str, written: str
) -> None:
    on = "i.oid" if "(oid, line)" in relation else "i.order_id"
    parsed = sqlglot.parse_one(
        f"SELECT SUM(o.total) FROM orders o LEFT JOIN {relation} ON {on} = o.id",
        dialect="duckdb",
    )
    (merged,) = inlined(parsed, "duckdb")
    assert written in merged.sql("duckdb")


@pytest.mark.parametrize(
    ("dialect", "reader", "written"),
    [
        ("duckdb", "SUM(o.total)", True),
        ("duckdb", "SUM(i.qty)", True),
        ("clickhouse", "SUM(o.total)", True),
        ("clickhouse", "SUM(i.qty)", False),
    ],
)
def test_a_semi_join_narrows_a_relation_only_where_it_shows_nothing(
    dialect: str, reader: str, written: bool
) -> None:
    """ClickHouse's SEMI join shows the shipments: qty may be one of theirs.

    So it is written in only for a reader that reads no such output.
    """
    parsed = sqlglot.parse_one(
        f"SELECT {reader} FROM orders o LEFT JOIN (SELECT r.order_id, qty "
        "FROM order_items r SEMI JOIN shipments s ON s.order_id = r.order_id) i "
        "ON i.order_id = o.id",
        dialect=dialect,
    )
    (merged,) = inlined(parsed, dialect)
    assert ("LEFT JOIN order_items AS i" in merged.sql(dialect)) is written


_SEMI_CTE = (
    "WITH order_items AS (SELECT {outputs} FROM shop.order_items i "
    "LEFT SEMI JOIN orders x ON x.id = i.order_id{where}) "
    "SELECT SUM(o.total) FROM orders o LEFT JOIN order_items i ON i.order_id = o.id"
)


@pytest.mark.parametrize(
    "outputs", ["i.order_id", "order_id", "*", "i.order_id, x.total"]
)
def test_a_relation_a_clickhouse_semi_join_narrows_is_judged_in_its_reader(
    outputs: str,
) -> None:
    """Each order once per line it has: 400 for 300 on ClickHouse.

    Left unjudged, as a relation showing the orders it tests for, it
    passed where the other dialects blocked it.
    """
    sql = _SEMI_CTE.format(outputs=outputs, where="")
    result = _validator().validate(sql, dialect="clickhouse")
    assert not result.is_valid
    assert [f["kind"] for f in result.fan_trap_findings] == ["measure_across_fan_out"]


@pytest.mark.parametrize(
    ("where", "valid"),
    [
        # One line, of one order.
        (" WHERE i.id = 5", True),
        # What reads the orders narrows nothing it proves; the rest still does.
        (" WHERE x.total > 0 AND i.id = 5", True),
        (" WHERE total > 0 AND i.id = 5", True),
        (" WHERE x.total > 0", False),
    ],
)
def test_a_clickhouse_semi_join_filter_keeps_only_what_reads_the_table(
    where: str, valid: bool
) -> None:
    sql = _SEMI_CTE.format(outputs="i.order_id", where=where)
    assert _validator().validate(sql, dialect="clickhouse").is_valid is valid


_SEMI_SHOWN = (
    "WITH order_items AS (SELECT oi.order_id, x.total FROM shop.order_items oi "
    "LEFT SEMI JOIN orders x ON x.id = oi.order_id) SELECT SUM(o.total) "
    "FROM orders o LEFT JOIN order_items i ON i.order_id = o.id WHERE o.id IN "
    "(SELECT {a}.id FROM orders {a} WHERE {a}.total > 0)"
)


@pytest.mark.parametrize("inner", ["i", "x"])
def test_a_subquerys_own_relation_is_not_the_relation_of_its_name(
    inner: str,
) -> None:
    """The subquery's i.total is its own orders', no output of the CTE.

    Taken for the CTE's total, which may be the tested orders', it left the
    CTE unjudged: 400 for 300 on ClickHouse passed.
    """
    sql = _SEMI_SHOWN.format(a=inner)
    result = _validator().validate(sql, dialect="clickhouse")
    assert [f["kind"] for f in result.fan_trap_findings] == ["measure_across_fan_out"]


@pytest.mark.parametrize(
    ("subquery", "written"),
    [
        # Its own i: written in.
        ("SELECT i.id FROM orders i WHERE i.total > 0", True),
        # The CTE's total, read through the subquery: no column of the table.
        ("SELECT y.id FROM orders y WHERE y.total > i.total", False),
    ],
)
def test_an_output_of_the_tested_table_is_read_only_through_its_relation(
    subquery: str, written: bool
) -> None:
    parsed = sqlglot.parse_one(
        "WITH order_items AS (SELECT oi.order_id, x.total FROM order_items oi "
        "LEFT SEMI JOIN orders x ON x.id = oi.order_id) SELECT SUM(o.total) "
        "FROM orders o LEFT JOIN order_items i ON i.order_id = o.id "
        f"WHERE o.id IN ({subquery})",
        dialect="clickhouse",
    )
    (merged,) = inlined(parsed, "clickhouse")
    assert ("LEFT JOIN order_items AS i" in merged.sql("clickhouse")) is written


@pytest.mark.parametrize(
    ("sql", "sees"),
    [
        ("WITH x AS (SELECT 1) SELECT * FROM x", True),
        ("WITH x AS (SELECT 1) SELECT * FROM (SELECT * FROM x) t", True),
        ("WITH x AS (SELECT 1), a AS (SELECT * FROM x) SELECT * FROM a", True),
        # A CTE sees only those declared before it.
        ("WITH a AS (SELECT * FROM x), x AS (SELECT 1) SELECT * FROM a", False),
        # Nor does a query see the WITH of a subquery of its own.
        ("SELECT * FROM x WHERE 1 IN (WITH x AS (SELECT 1) SELECT * FROM x)", False),
    ],
)
def test_a_reference_reads_only_a_cte_it_sees(sql: str, sees: bool) -> None:
    """Which reference to x reads the CTE: the first one written."""
    parsed = sqlglot.parse_one(sql)
    cte = next(c for c in parsed.find_all(sqlglot.exp.CTE) if c.alias == "x")
    reference = next(t for t in parsed.find_all(sqlglot.exp.Table) if t.name == "x")
    assert _sees(reference, cte) is sees
