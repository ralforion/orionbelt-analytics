# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What OBA does with a real database, end to end, for every database in OBA_LIVE.

The server's path through each test, short of MCP: connect, list the schema
and its tables, read columns and keys, sample rows, build the ontology, check
a query with OBQC, run it, refuse a write, and check an inferred relationship
on the data. See conftest.py for how to run them.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from typing import Any

import pytest

if not os.environ.get("OBA_LIVE"):
    pytest.skip(
        "live database tests: set OBA_LIVE (see docs/development.md)",
        allow_module_level=True,
    )

from .conftest import ORDER_VALUE, ORDER_VALUE_ACROSS_LINES, SHOP, Live

BASE_URI = "http://example.com/live/"
TABLES = sorted(t.name for t in SHOP)


def _names(values: list[str]) -> set[str]:
    return {v.lower() for v in values}


def _tables(live: Live) -> dict[str, Any]:
    """analyze_tables for the shop, by lower-cased table name."""
    listed = live.manager.get_tables(live.schema)
    names = [t for t in listed if t.lower() in TABLES]
    analyzed = live.manager.analyze_tables(names, live.schema)
    return {name.lower(): info for name, info in analyzed.items()}


def _per_customer(result: dict[str, Any]) -> dict[int, Decimal]:
    """{customer: value} from a two-column result, whatever its row shape."""
    assert result.get("success"), result.get("error")
    values: dict[int, Decimal] = {}
    for row in result["data"]:
        first, second = list(row.values()) if isinstance(row, dict) else list(row)
        values[int(first)] = Decimal(str(second)).quantize(Decimal("0.01"))
    return values


def _validator(live: Live) -> Any:
    from src.obqc_validator import OBQCValidator
    from src.ontology_generator import OntologyGenerator

    tables = _tables(live)
    generator = OntologyGenerator(base_uri=BASE_URI)
    generator.generate_from_schema([tables[name] for name in TABLES])
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, BASE_URI)
    return generator.graph, validator


def _dialect(live: Live) -> str:
    from src.constants import DB_SQLGLOT_DIALECTS

    return DB_SQLGLOT_DIALECTS[live.backend.db_type]


def _right(live: Live) -> str:
    return (
        f"SELECT o.customer_id, SUM(o.total) AS order_value FROM {live.q('orders')} o "
        "GROUP BY o.customer_id"
    )


def _across_lines(live: Live) -> str:
    return (
        f"SELECT o.customer_id, SUM(o.total) AS order_value FROM {live.q('orders')} o "
        f"JOIN {live.q('order_items')} oi ON oi.order_id = o.id "
        "GROUP BY o.customer_id"
    )


def _fan_trap(result: Any) -> list[str]:
    from src.obqc_validator import OBQCIssueType

    return [
        issue.severity.value
        for issue in result.issues
        if issue.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
    ]


# --- Reading the database ---------------------------------------------------------


def test_the_schema_and_its_tables_are_listed(live: Live) -> None:
    assert live.schema.lower() in _names(live.manager.get_schemas())
    assert set(TABLES) <= _names(live.manager.get_tables(live.schema))


def test_columns_are_read(live: Live) -> None:
    tables = _tables(live)
    assert set(tables) == set(TABLES)
    for table in SHOP:
        columns = _names([c.name for c in tables[table.name].columns])
        assert columns == {name for name, _ in table.columns}, table.name


def test_declared_keys_are_read(live: Live) -> None:
    if not live.backend.declares_keys:
        pytest.skip(f"{live.backend.name} declares no keys")
    tables = _tables(live)
    for table in SHOP:
        info = tables[table.name]
        assert _names(info.primary_keys) == {"id"}, table.name
        found = {
            (fk["column"].lower(), fk["referenced_table"].lower())
            for fk in info.foreign_keys
        }
        assert found == set(table.references), table.name


def test_rows_are_sampled(live: Live) -> None:
    rows = live.manager.sample_table_data(
        next(t for t in live.manager.get_tables(live.schema) if t.lower() == "orders"),
        live.schema,
        limit=2,
    )
    assert len(rows) == 2


# --- Running queries --------------------------------------------------------------


def test_a_query_returns_the_numbers_in_the_data(live: Live) -> None:
    assert _per_customer(live.manager.execute_sql_query(_right(live))) == ORDER_VALUE
    # The shop is built so that summing across lines inflates: the case OBQC
    # exists to stop.
    inflated = _per_customer(live.manager.execute_sql_query(_across_lines(live)))
    assert inflated == ORDER_VALUE_ACROSS_LINES


def test_a_bad_column_is_caught_before_it_runs(live: Live) -> None:
    check = live.manager.validate_sql_syntax(
        f"SELECT no_such_column FROM {live.q('orders')}"
    )
    assert not check["is_valid"]


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM {orders}",
        "UPDATE {orders} SET total = 0",
        "DROP TABLE {orders}",
        "INSERT INTO {orders} (id, customer_id, total) VALUES (99, 1, 1)",
    ],
)
def test_a_write_is_refused_and_changes_nothing(live: Live, statement: str) -> None:
    result = live.manager.execute_sql_query(statement.format(orders=live.q("orders")))
    assert not result.get("success")
    # Refused by OBA's own check, not by the database after OBA let it through.
    assert result.get("error_type") in ("security_error", "forbidden_operation"), result
    assert _per_customer(live.manager.execute_sql_query(_right(live))) == ORDER_VALUE


# --- The ontology and OBQC --------------------------------------------------------


def test_obqc_stops_the_total_summed_across_lines(live: Live) -> None:
    _, validator = _validator(live)
    dialect = _dialect(live)

    right = validator.validate(_right(live), dialect=dialect)
    assert right.is_valid and not _fan_trap(right), [i.message for i in right.issues]

    across = validator.validate(_across_lines(live), dialect=dialect)
    if live.backend.declares_keys:
        # Declared keys are firm: the query is refused.
        assert not across.is_valid
        assert "error" in _fan_trap(across)
    else:
        # Keys inferred from names only: reported, not refused.
        assert across.is_valid
        assert _fan_trap(across) == ["warning"]


def test_inferred_keys_are_checked_on_the_data(live: Live) -> None:
    """Where OBA guessed the keys, the data confirms them, and OBQC then blocks."""
    if live.backend.declares_keys:
        pytest.skip(f"{live.backend.name} declares its keys")

    from src.handlers.ontology_validation import _measure
    from src.relationship_validation import (
        inferred_relationships_to_check,
        record_in_graph,
    )

    graph, _ = _validator(live)
    refs = inferred_relationships_to_check(graph)
    found = {(r.from_table.lower(), r.column.lower(), r.to_table.lower()) for r in refs}
    assert {
        ("orders", "customer_id", "customers"),
        ("order_items", "order_id", "orders"),
        ("order_items", "product_id", "products"),
    } <= found

    for ref in refs:
        record = asyncio.run(_measure(live.manager, ref))
        assert record.status == "confirmed", (ref, record)
        record_in_graph(graph, record)

    from src.obqc_validator import OBQCValidator

    validator = OBQCValidator()
    validator.load_ontology(graph, BASE_URI)
    across = validator.validate(_across_lines(live), dialect=_dialect(live))
    assert not across.is_valid
    assert "error" in _fan_trap(across)
