# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""The fan-trap benchmark's numbers, as docs/fan-trap-prevention.md states them.

scripts/bench_fan_traps.py runs queries that name only real tables and columns
through OBQC and through DuckDB, and calls a query wrong when its numbers
differ from a correct query's. These tests keep its cases honest -- each still
shows on the data what it claims -- and pin the results the documentation
quotes, so a change to OBQC that moves them has to say so.
"""

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import dotenv.main
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "bench_fan_traps.py"


@pytest.fixture(scope="module")
def bench() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_fan_traps", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def observed(
    bench: ModuleType, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    """One run, in a shell that would leak into it if it could.

    A home directory of its own, a master password that makes every
    credential manager the server builds keep a salt there, and a note of
    every .env that python-dotenv is asked to load.
    """
    home = tmp_path_factory.mktemp("home")
    loads: list[Any] = []
    real_init = dotenv.main.DotEnv.__init__

    def spy(self: Any, *args: Any, **kwargs: Any) -> None:
        loads.append(kwargs.get("dotenv_path", args[0] if args else None))
        real_init(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(home))
        mp.setenv("USERPROFILE", str(home))
        mp.setenv("MCP_MASTER_PASSWORD", "not-for-a-benchmark")
        mp.setattr(dotenv.main.DotEnv, "__init__", spy)
        before = dict(os.environ)
        outcome = bench.run()
        after = dict(os.environ)
    return {
        "outcome": outcome,
        "dotenv_loads": loads,
        "home": sorted(p.name for p in home.iterdir()),
        "environment": (before, after),
    }


@pytest.fixture(scope="module")
def outcome(observed: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = observed["outcome"]
    return result


def test_it_reads_no_env_file_and_writes_nothing_home(
    observed: dict[str, Any],
) -> None:
    assert observed["dotenv_loads"] == []
    assert observed["home"] == []
    # And it hands the environment back as it found it, whatever that was.
    before, after = observed["environment"]
    assert after == before
    assert after["MCP_MASTER_PASSWORD"] == "not-for-a-benchmark"


def test_an_answer_that_merges_rows_has_no_percentage(bench: ModuleType) -> None:
    # Two students named Kim Lee, 3 and 8 credits; merged by name, 11. No one
    # number is what 11 should have been, so the answer is off by its rows.
    assert bench._error([("Kim Lee", 11)], [("Kim Lee", 3), ("Kim Lee", 8)]) is None
    assert bench._error([("a", 1), ("a", 2)], [("a", 1)]) is None
    # Paired rows still say by how much; rows only on one side are not paired.
    assert bench._error([("a", 12), ("b", 5)], [("a", 10), ("b", 5), ("c", 1)]) == (
        pytest.approx(0.2)
    )
    assert bench._error([(12,)], [(10,)]) == pytest.approx(0.2)
    assert bench._error([(12,), (5,)], [(10,), (5,)]) is None


def test_the_case_that_merges_two_students_reports_rows(
    outcome: dict[str, Any],
) -> None:
    (case,) = [c for c in outcome["cases"] if c["id"] == "credits-per-student-name"]
    assert case["label"] == "wrong"
    assert case["error"] is None


def _ids(outcome: dict[str, Any], label: str, scenario: str, verdict: str) -> set[str]:
    return {
        c["id"]
        for c in outcome["cases"]
        if c["label"] == label and c["outcome"][scenario] == verdict
    }


def test_every_case_shows_on_the_data_what_it_claims(outcome: dict[str, Any]) -> None:
    assert [c["id"] for c in outcome["cases"] if c["label"] != c["expect"]] == []
    wrong = [c for c in outcome["cases"] if c["label"] == "wrong"]
    assert len(wrong) == 21
    # Wrong by a margin, not by rounding.
    assert all(c["error"] is None or c["error"] >= 0.05 for c in wrong)


def test_a_check_of_names_lets_every_wrong_number_through(
    outcome: dict[str, Any],
) -> None:
    assert outcome["summary"]["names only"] == {
        "wrong": {"blocked": 0, "warned": 0, "passed": 21},
        "right": {"blocked": 0, "warned": 0, "passed": 25},
    }


def test_the_numbers_the_documentation_quotes(outcome: dict[str, Any]) -> None:
    firm = {
        "wrong": {"blocked": 17, "warned": 4, "passed": 0},
        "right": {"blocked": 1, "warned": 0, "passed": 24},
    }
    assert outcome["summary"]["declared"] == firm
    assert outcome["summary"]["inferred + checked"] == firm
    assert outcome["summary"]["inferred"] == {
        "wrong": {"blocked": 0, "warned": 21, "passed": 0},
        "right": {"blocked": 0, "warned": 1, "passed": 24},
    }
    assert outcome["verdicts"] == {"confirmed": 9}


def test_the_misses_and_the_false_alarm_are_the_documented_ones(
    outcome: dict[str, Any],
) -> None:
    for scenario in ("declared", "inferred", "inferred + checked"):
        assert _ids(outcome, "wrong", scenario, "passed") == set(), scenario
    assert _ids(outcome, "right", "declared", "blocked") == {
        "order-value-and-shipping-per-customer"
    }


def test_distinct_values_added_up_across_a_fan_out_are_warned(
    outcome: dict[str, Any],
) -> None:
    """DISTINCT undoes the repeat by value: equal orders count once.

    The same SQL is right where the distinct values are the question, so it
    warns, even on a declared key.
    """
    for scenario in ("declared", "inferred + checked"):
        assert {
            "sum-distinct-total-per-customer",
            "avg-distinct-order-per-customer",
        } <= _ids(outcome, "wrong", scenario, "warned"), scenario


def test_a_count_of_rows_a_join_repeats_is_warned(outcome: dict[str, Any]) -> None:
    """COUNT(*) of orders through their items or payments counts those.

    Lines per category through COUNT(*) counts lines, which it is meant to.
    """
    by_id = {c["id"]: c for c in outcome["cases"]}
    for scenario in ("declared", "inferred", "inferred + checked"):
        for wrong in ("orders-with-books-count-star", "paid-orders-count-star"):
            assert by_id[wrong]["outcome"][scenario] == "warned", (wrong, scenario)
        assert by_id["items-per-category-count-star"]["outcome"][scenario] == "passed"


@pytest.fixture(scope="module")
def declared(bench: ModuleType, tmp_path_factory: pytest.TempPathFactory) -> Any:
    """OBQC with the declared scenario's ontology, for queries of no case."""
    tmp = tmp_path_factory.mktemp("declared")
    with bench._defaults(tmp / "home"):
        path = tmp / "shop.duckdb"
        bench.create_database(path, bench.generate_data(), declared=True)
        return bench.obqc(bench.ontology(path))


def test_a_count_of_a_join_narrowed_to_one_row_per_key_passes(
    bench: ModuleType, declared: Any
) -> None:
    """The latest line of each order: COUNT(*) counts each order once."""
    sql = (
        "SELECT COUNT(*) FROM orders o JOIN order_items i ON i.order_id = o.id "
        "AND i.id = (SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = o.id)"
    )
    assert bench.judge(declared, sql)[0] == bench.PASSED
    # Without the subquery, each order is counted once per line.
    plain = "SELECT COUNT(*) FROM orders o JOIN order_items i ON i.order_id = o.id"
    assert bench.judge(declared, plain)[0] == bench.WARNED


@pytest.mark.parametrize(
    "reader",
    [
        # A key compared in the reader, as the relation's filter was.
        "SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id AND i.id = 1",
        # Grouped by the line's key: each order's total twice per line.
        "SELECT i.id, SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.id GROUP BY i.id",
    ],
)
def test_a_relation_that_repeats_its_rows_proves_no_key_in_its_reader(
    bench: ModuleType, declared: Any, reader: str
) -> None:
    sql = (
        "WITH order_items AS (SELECT id, order_id, UNNEST([1, 2]) AS tag "
        f"FROM main.order_items) {reader}"
    )
    verdict, _, sketch = bench.judge(declared, sql)
    assert verdict == "blocked"
    # The rewrite's own marker is no sketch to hand back.
    assert sketch is None


def test_a_filter_of_a_relation_that_repeats_rows_repeats_them_too(
    bench: ModuleType, declared: Any
) -> None:
    sql = (
        "WITH expanded AS (SELECT id, order_id, UNNEST([1, 2]) AS tag "
        "FROM main.order_items), "
        "order_items AS (SELECT order_id FROM expanded WHERE id = 1) "
        "SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id"
    )
    assert bench.judge(declared, sql)[0] == "blocked"


@pytest.mark.parametrize(
    ("output", "where", "verdict"),
    [
        # DuckDB spreads a struct over columns: the one line, once.
        ("UNNEST({'val': price, 'item': id})", "id = 1", "passed"),
        # A list of one element is one row.
        ("UNNEST([1]) AS tag", "id = 1", "passed"),
        # Not pinned, each order once per line as across the table.
        ("UNNEST({'val': price})", "price > 0", "blocked"),
    ],
)
def test_an_unnest_that_yields_one_row_repeats_nothing(
    bench: ModuleType, declared: Any, output: str, where: str, verdict: str
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o LEFT JOIN "
        f"(SELECT order_id, {output} FROM main.order_items WHERE {where}) i "
        "ON i.order_id = o.id"
    )
    assert bench.judge(declared, sql)[0] == verdict


@pytest.mark.parametrize(
    "output",
    [
        # Expanded level by level, or by a query: more than one row each.
        "UNNEST([[1, 2]], recursive := true) AS tag",
        "UNNEST([[1, 2]], max_depth := 2) AS tag",
        "UNNEST(ARRAY(SELECT id FROM customers WHERE id < 3)) AS tag",
    ],
)
def test_an_unnest_that_may_yield_several_rows_repeats_them(
    bench: ModuleType, declared: Any, output: str
) -> None:
    sql = (
        f"WITH order_items AS (SELECT order_id, {output} FROM main.order_items "
        "WHERE id = 1) SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id"
    )
    assert bench.judge(declared, sql)[0] == "blocked"


@pytest.mark.parametrize(
    ("output", "compared", "verdict"),
    [
        # The one row's id is the line's price, not its key.
        ("UNNEST([price]) AS id", "i.id = 10", "blocked"),
        # ... and here the key, under another name.
        ("UNNEST([id]) AS line", "i.line = 10", "passed"),
        # A struct's field is a column DuckDB spreads it into.
        ("UNNEST({'val': price})", "i.val = 10", "blocked"),
    ],
)
def test_an_unnest_of_one_row_is_read_as_what_it_yields(
    bench: ModuleType, declared: Any, output: str, compared: str, verdict: str
) -> None:
    sql = (
        f"WITH order_items AS (SELECT order_id, {output} FROM main.order_items "
        "WHERE price > 0) SELECT SUM(o.total) FROM orders o "
        f"LEFT JOIN order_items i ON i.order_id = o.id AND {compared}"
    )
    assert bench.judge(declared, sql)[0] == verdict


def test_no_sketch_is_promised_where_the_rewrite_dropped_it(
    bench: ModuleType, declared: Any
) -> None:
    from src.obqc_validator import SKETCH_NOTE

    result = declared.validate(
        "SELECT o.customer_id, SUM(o.total) FROM orders o JOIN "
        "(SELECT order_id, UNNEST([1, 2]) AS tag FROM main.order_items) i "
        "ON i.order_id = o.id GROUP BY o.customer_id",
        dialect="duckdb",
    )
    assert not result.is_valid
    assert not any("example" in f for f in result.fan_trap_findings)
    assert not any(SKETCH_NOTE in (i.suggestion or "") for i in result.issues)


@pytest.mark.parametrize(
    ("outputs", "verdict"),
    [
        # DuckDB names the second price price_1: i.price is the lines' price.
        ("order_id, price, id AS price", "blocked"),
        # ... and here the key, the first of the two: one line per order.
        ("order_id, id AS price, price", "passed"),
    ],
)
def test_of_two_outputs_of_one_name_the_first_keeps_it(
    bench: ModuleType, declared: Any, outputs: str, verdict: str
) -> None:
    sql = (
        f"WITH order_items AS (SELECT {outputs} FROM main.order_items "
        "WHERE quantity > 0) "
        "SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id AND i.price = 10"
    )
    assert bench.judge(declared, sql)[0] == verdict


def test_a_join_narrowed_to_one_row_per_key_passes(outcome: dict[str, Any]) -> None:
    """The latest payment of each order, or one line by its key: nothing repeats."""
    by_id = {c["id"]: c for c in outcome["cases"]}
    for case in ("order-value-per-customer-latest-payment", "order-value-of-one-line"):
        for scenario in ("declared", "inferred", "inferred + checked"):
            assert by_id[case]["outcome"][scenario] == "passed", (case, scenario)


def test_returns_of_order_lines_are_judged_like_any_other_fact(
    outcome: dict[str, Any],
) -> None:
    """A fact pointing at another: blocked when it repeats one, never as a path.

    Summing lines across their returns is blocked; one leg per fact, a
    semi-join, and reaching the customer through the returned line all pass.
    """
    by_id = {c["id"]: c for c in outcome["cases"]}
    for scenario in ("declared", "inferred + checked"):
        for wrong in ("sold-and-refunded-per-category", "value-of-returned-lines-join"):
            assert by_id[wrong]["outcome"][scenario] == "blocked", (wrong, scenario)
        for right in (
            "sold-and-refunded-per-category-legs",
            "value-of-returned-lines-semi-join",
            "refunds-per-customer-through-the-sale",
        ):
            assert by_id[right]["outcome"][scenario] == "passed", (right, scenario)


def test_the_sketch_of_the_fix_fits_the_shape_of_the_question(
    outcome: dict[str, Any],
) -> None:
    """Both facts summed: one leg each. A table joined only to filter: EXISTS.

    Grouped through a bridge by a name, no sketch: no shape keeps that
    question, and the bridge advice stands alone.
    """
    sketches = {
        c["id"]: c["sketch"]["declared"]
        for c in outcome["cases"]
        if c["label"] == "wrong" and c["outcome"]["declared"] == "blocked"
    }
    assert sketches == {
        "total-per-customer-with-item-count": "union_all_legs",
        "credit-limit-per-region-with-orders": "union_all_legs",
        "total-per-customer-left-joins": "union_all_legs",
        "ordered-and-paid-per-customer": "union_all_legs",
        "sold-and-refunded-per-category": "union_all_legs",
        "average-order-with-electronics": "semi_join",
        "value-of-orders-with-books-join": "semi_join",
        "window-total-per-customer-across-items": "semi_join",
        "value-of-returned-lines-join": "semi_join",
        "orders-with-books-count-column": "semi_join",
        "tuition-of-enrolled-students": "semi_join",
        "total-per-customer-through-a-cte": "semi_join",
        "customers-over-600-with-items": "semi_join",
        "order-value-per-order-across-items": "semi_join",
        "paid-orders-value-through-a-derived-table": "semi_join",
        "credits-per-student-name": None,
        "ordered-and-paid-legs-joined-back": None,
    }


def test_rows_repeated_inside_a_cte_are_judged_where_they_are_added_up(
    outcome: dict[str, Any],
) -> None:
    """A fan-out inside a CTE or a UNION ALL leg blocks; ROW_NUMBER() undoes it."""
    by_id = {c["id"]: c for c in outcome["cases"]}
    for scenario in ("declared", "inferred + checked"):
        for wrong in (
            "total-per-customer-through-a-cte",
            "ordered-and-paid-legs-joined-back",
        ):
            assert by_id[wrong]["outcome"][scenario] == "blocked", (wrong, scenario)
        for right in (
            "total-per-customer-through-a-cte-row-number",
            "order-value-per-region-through-a-cte",
        ):
            assert by_id[right]["outcome"][scenario] == "passed", (right, scenario)
