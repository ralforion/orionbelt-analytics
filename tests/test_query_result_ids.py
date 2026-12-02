"""generate_chart reads a query's rows on the server, by result_id.

A model charting a result used to copy every row back into generate_chart as
data_source: up to 5,000 rows written out a second time, paid for in tokens and
open to transcription errors. execute_sql_query now keeps the rows in the
session and returns a result_id; data_source still works for rows from
anywhere else.
"""

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import plotly.graph_objects as go
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import src.main as main_module
import src.server_state as state_module
from src.handler_context import HandlerContext
from src.handlers import connection as connection_handler
from src.handlers.chart import generate_chart
from src.handlers.query import execute_sql_query
from src.main import mcp
from src.server_state import ServerState
from src.session import QueryResultCache, SessionData

ROWS = [{"region": "north", "total": 3}, {"region": "south", "total": 5}]


@pytest.fixture(autouse=True)
def no_png_export(monkeypatch):
    """The static PNG export takes seconds; the handler treats it as optional."""

    def refuse(*_args: Any, **_kwargs: Any) -> bytes:
        raise RuntimeError("no PNG export in tests")

    monkeypatch.setattr(go.Figure, "to_image", refuse)


def _ctx() -> Any:
    ctx = MagicMock()
    ctx.info = AsyncMock()
    return ctx


def _query_services(session: Any, rows: list[dict[str, Any]]) -> HandlerContext:
    db_manager = MagicMock()
    db_manager.has_engine.return_value = True
    db_manager.connection_info = {"type": "postgresql"}
    db_manager.execute_sql_query.return_value = {
        "success": True,
        "data": rows,
        "columns": list(rows[0]) if rows else [],
        "row_count": len(rows),
        "execution_time_ms": 1,
    }
    return HandlerContext(
        get_session_db_manager=lambda ctx: db_manager,
        get_session_obqc_validator=lambda ctx: None,
        get_session_data=lambda ctx: session,
    )


async def _chart(session: Any, **kwargs: Any) -> Any:
    arguments = {
        "data_source": None,
        "chart_type": "bar",
        "x_column": "region",
        "y_column": "total",
        "color_column": None,
        "title": None,
        "chart_style": "grouped",
        "sort_by": None,
        "sort_order": None,
        "output_format": "interactive",
    }
    arguments.update(kwargs)
    return await generate_chart(
        _ctx(),
        services=HandlerContext(get_session_data=lambda ctx: session),
        **arguments,
    )


class TestQueryResultCache:
    def test_a_kept_result_is_returned_by_its_id(self):
        cache = QueryResultCache()

        result_id = cache.put(ROWS, ["region", "total"])

        assert re.fullmatch(r"qr_[0-9a-f]{8}", result_id)
        kept = cache.get(result_id)
        assert kept is not None
        assert kept.rows == ROWS
        assert kept.columns == ["region", "total"]
        assert cache.get("qr_00000000") is None

    def test_the_oldest_result_goes_beyond_capacity(self):
        cache = QueryResultCache(capacity=2)

        first = cache.put(ROWS, [])
        second = cache.put(ROWS, [])
        third = cache.put(ROWS, [])

        assert cache.get(first) is None
        assert cache.get(second) is not None
        assert cache.get(third) is not None

    def test_charting_a_result_keeps_it_longer(self):
        cache = QueryResultCache(capacity=2)
        first = cache.put(ROWS, [])
        second = cache.put(ROWS, [])

        cache.get(first)
        cache.put(ROWS, [])

        assert cache.get(first) is not None
        assert cache.get(second) is None

    def test_rows_in_all_are_bounded_but_the_newest_result_stays(self):
        cache = QueryResultCache(capacity=10, max_rows=3)
        first = cache.put(ROWS, [])

        big = cache.put([{"n": i} for i in range(5)], ["n"])

        assert cache.get(first) is None
        assert cache.get(big) is not None
        assert len(cache) == 1


class TestExecuteKeepsTheRows:
    async def test_a_result_with_rows_gets_an_id_and_no_next_tool(self):
        session = SessionData()

        result = await execute_sql_query(
            _ctx(), "SELECT 1", 100, True, None, _query_services(session, ROWS)
        )

        assert result["success"]
        kept = session.query_results.get(result["result_id"])
        assert kept is not None
        assert kept.rows == ROWS
        assert kept.columns == ["region", "total"]
        # The rows still come back: the model reads them to answer.
        assert result["data"] == ROWS
        assert "next_tool" not in result

    async def test_an_empty_result_gets_no_id(self):
        session = SessionData()

        result = await execute_sql_query(
            _ctx(), "SELECT 1", 100, True, None, _query_services(session, [])
        )

        assert result["success"]
        assert "result_id" not in result
        assert len(session.query_results) == 0

    async def test_a_session_without_a_cache_still_answers(self):
        from types import SimpleNamespace

        result = await execute_sql_query(
            _ctx(),
            "SELECT 1",
            100,
            True,
            None,
            _query_services(SimpleNamespace(), ROWS),
        )

        assert result["success"]
        assert "result_id" not in result


class TestChartByResultId:
    async def test_the_chart_reads_the_kept_rows(self):
        session = SessionData()
        result_id = session.query_results.put(ROWS, ["region", "total"])

        chart = await _chart(session, result_id=result_id)

        assert chart.startswith("Chart generated: ui://orionbelt/chart/")

    async def test_rows_sent_as_data_source_still_work(self):
        chart = await _chart(SessionData(), data_source=ROWS)

        assert chart.startswith("Chart generated: ui://orionbelt/chart/")

    async def test_an_unknown_id_says_how_to_get_one(self):
        with pytest.raises(ToolError, match="Run execute_sql_query again"):
            await _chart(SessionData(), result_id="qr_00000000")

    async def test_another_sessions_result_is_not_found(self):
        owner = SessionData()
        result_id = owner.query_results.put(ROWS, ["region", "total"])

        with pytest.raises(ToolError, match=result_id):
            await _chart(SessionData(), result_id=result_id)

    @pytest.mark.parametrize(
        "data_source", [ROWS, [], ""], ids=["rows", "empty list", "empty string"]
    )
    async def test_both_sources_at_once_are_refused(self, data_source):
        session = SessionData()
        result_id = session.query_results.put(ROWS, ["region", "total"])

        with pytest.raises(ToolError, match="not both"):
            await _chart(session, result_id=result_id, data_source=data_source)

    async def test_neither_source_is_refused(self):
        with pytest.raises(ToolError, match="result_id"):
            await _chart(SessionData())


@pytest.fixture
def duck(monkeypatch, tmp_path):
    import duckdb

    path = tmp_path / "r.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE sales (region VARCHAR, total INTEGER)")
    con.execute("INSERT INTO sales VALUES ('north', 3), ('south', 5)")
    con.close()
    fresh = ServerState()
    monkeypatch.setattr(state_module, "_server_state", fresh)
    monkeypatch.setattr(main_module, "_server_state", fresh)
    monkeypatch.setattr("src.paths.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "detect_workspace", lambda _cid: None)
    monkeypatch.setenv("AUTO_GRAPHRAG", "false")
    monkeypatch.delenv("OBA_DATABASES", raising=False)
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    yield fresh
    fresh.cleanup()


async def test_a_query_is_charted_by_its_id_over_mcp(duck):
    async with Client(mcp) as client:
        connected = (
            await client.call_tool("connect_database", {"db_type": "duckdb"})
        ).data
        handle = re.search(r"(ob_[a-z0-9]{6})", connected).group(1)
        on = {"connection": handle}
        queried = (
            await client.call_tool(
                "execute_sql_query",
                {
                    **on,
                    "sql_query": "SELECT region, total FROM main.sales",
                    "checklist_completed": True,
                },
            )
        ).data
        charted = await client.call_tool(
            "generate_chart",
            {
                **on,
                "result_id": queried["result_id"],
                "chart_type": "bar",
                "x_column": "region",
                "y_column": "total",
            },
        )

    assert "next_tool" not in queried
    (step,) = queried["next_steps"]
    assert step["tool"] == "generate_chart"
    assert step["arguments"]["result_id"] == queried["result_id"]
    assert "data_source" not in step["arguments"]
    assert "Chart generated: ui://orionbelt/chart/" in charted.content[0].text
