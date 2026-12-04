# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Indexing a schema embeds and writes off the event loop, one schema at a time.

Embedding is 99% of indexing on MiniLM, the default backend: 8.2 s of the 8.3 s
a 60-table schema costs. It ran on the event loop, so every other session on
the server was frozen for that whole time. It runs in a worker now, and so do
the vector store's writes, the next 0.8 s at 300 tables; only the graph is
published back on the loop, and searches wait until it is.

That changes what can interleave, which is the other half of these tests: two
indexings on one connection used to be serialized by the blocked loop, and are
now serialized by a lock -- otherwise each would find no manager and build one.
"""

import asyncio
import threading
from typing import Any
from unittest.mock import Mock

import pytest

from src.graphrag.manager import GraphRAGManager
from src.handlers import graphrag as handler
from src.session import GraphRAGState


def _tables(count: int = 2) -> list[dict[str, Any]]:
    return [
        {
            "name": f"t{i}",
            "schema": "public",
            "columns": [
                {"name": "id", "data_type": "INTEGER", "is_primary_key": True},
                {"name": "value", "data_type": "VARCHAR"},
            ],
            "foreign_keys": [],
        }
        for i in range(count)
    ]


@pytest.fixture
def manager(tmp_path, monkeypatch) -> GraphRAGManager:
    monkeypatch.setattr(
        "src.graphrag.vector_store_chromadb.OUTPUT_DIR", tmp_path / "chroma"
    )
    return GraphRAGManager(
        embedding_model="tfidf", connection_id="testconn", schema_name="public"
    )


class TestEmbeddingLeavesTheLoop:
    """The loop must keep serving while a schema is embedded."""

    async def test_the_loop_runs_while_embedding(self, manager, monkeypatch):
        embedding = threading.Event()
        release = threading.Event()
        real = manager.embedder.batch_embed_schema

        def slow(tables, views=None):
            embedding.set()
            assert release.wait(timeout=10)
            return real(tables, views)

        monkeypatch.setattr(manager.embedder, "batch_embed_schema", slow)
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while not release.is_set():
                ticks += 1
                await asyncio.sleep(0)

        indexing = asyncio.create_task(
            manager.aindex_schema(_tables(), "public", accumulate=False)
        )
        ticking = asyncio.create_task(tick())
        # Wait for the worker to reach the embedder without blocking the loop.
        assert await asyncio.to_thread(embedding.wait, 10), "embedding never started"
        release.set()
        await indexing
        await ticking

        assert ticks > 0
        assert manager.graph_retriever.graph.number_of_nodes() == 2

    async def test_embedding_runs_in_another_thread(self, manager, monkeypatch):
        threads: list[int] = []
        real = manager.embedder.batch_embed_schema

        def record(tables, views=None):
            threads.append(threading.get_ident())
            return real(tables, views)

        monkeypatch.setattr(manager.embedder, "batch_embed_schema", record)

        await manager.aindex_schema(_tables(), "public", accumulate=False)

        assert threads and threads[0] != threading.get_ident()

    async def test_the_graph_is_never_seen_half_built(self, manager):
        """Publishing is synchronous, so a reader sees before or after."""
        await manager.aindex_schema(_tables(3), "public", accumulate=False)
        seen: list[int] = []

        async def watch() -> None:
            for _ in range(200):
                seen.append(manager.graph_retriever.graph.number_of_nodes())
                await asyncio.sleep(0)

        watching = asyncio.create_task(watch())
        await manager.aindex_schema(_tables(5), "public", accumulate=False)
        await watching

        # 3 before the rebuild, 5 after; never 0 from the clear, never partial.
        assert set(seen) <= {3, 5}


class TestResultsMatchTheSyncPath:
    """Off-loop indexing must index exactly what the sync method did."""

    async def test_the_same_elements_and_graph(self, manager, tmp_path, monkeypatch):
        tables = _tables(4)
        await manager.aindex_schema(tables, "public", accumulate=False)
        async_stats = manager.vector_store.get_statistics()["total_elements"]
        async_nodes = manager.graph_retriever.graph.number_of_nodes()
        async_schemas = list(manager._schema_names)

        monkeypatch.setattr(
            "src.graphrag.vector_store_chromadb.OUTPUT_DIR", tmp_path / "chroma2"
        )
        sync = GraphRAGManager(
            embedding_model="tfidf", connection_id="testconn2", schema_name="public"
        )
        sync.initialize_from_schema(tables, schema_name="public")

        assert async_stats == sync.vector_store.get_statistics()["total_elements"]
        assert async_nodes == sync.graph_retriever.graph.number_of_nodes()
        assert async_schemas == sync._schema_names
        assert manager._initialized is True

    async def test_accumulating_adds_rather_than_replaces(self, manager):
        await manager.aindex_schema(_tables(2), "public", accumulate=False)
        other = [
            dict(t, name=f"other_{t['name']}", schema="analytics") for t in _tables(2)
        ]

        await manager.aindex_schema(other, "analytics", accumulate=True)

        assert manager.graph_retriever.graph.number_of_nodes() == 4
        assert manager._schema_names == ["public", "analytics"]


class TestOneIndexingAtATime:
    """The lock is what a blocked loop used to provide."""

    async def test_two_background_inits_build_one_manager(self, monkeypatch):
        state = GraphRAGState()
        built: list[Any] = []
        indexed: list[str] = []

        class Recording:
            def __init__(self, connection_id=None, schema_name=None, **_kw):
                built.append(schema_name)
                self.graph_retriever = Mock()
                self.graph_retriever.graph.number_of_nodes.return_value = 1
                self.vector_store = Mock()
                self.vector_store.get_statistics.return_value = {"total_elements": 1}
                self._schema_names: list[str] = []

            async def aindex_schema(self, schema_name="", accumulate=False, **_kw):
                # Suspend where the embedding would be, so the other call runs.
                await asyncio.sleep(0.01)
                indexed.append(f"{schema_name}:{'add' if accumulate else 'new'}")
                self._schema_names.append(schema_name)

        session = Mock()
        session.graphrag = state
        session.connection_id = "conn-1"
        monkeypatch.setattr(handler, "GraphRAGManager", Recording)
        monkeypatch.setattr(handler, "_save_graphrag_state", _noop)
        monkeypatch.setattr(handler, "update_workspace_section", _noop)
        monkeypatch.setattr(handler, "_table_info_to_dict", lambda t: t)
        monkeypatch.setattr(handler, "_view_info_to_dict", lambda v: v)
        monkeypatch.setenv("AUTO_ONTOLOGY", "false")

        await asyncio.gather(
            handler._auto_initialize_graphrag_background(
                "public", _tables(1), session, Mock()
            ),
            handler._auto_initialize_graphrag_background(
                "analytics", _tables(1), session, Mock()
            ),
        )

        assert len(built) == 1
        assert indexed in (
            ["public:new", "analytics:add"],
            ["analytics:new", "public:add"],
        )

    async def test_the_manager_is_built_in_another_thread(self, monkeypatch):
        """The first one in a process imports the backend and opens ChromaDB."""
        threads: list[int] = []

        class Recording:
            def __init__(self, **_kw):
                threads.append(threading.get_ident())
                self.graph_retriever = Mock()
                self.graph_retriever.graph.number_of_nodes.return_value = 1
                self._schema_names: list[str] = []

            async def aindex_schema(self, **_kw):
                pass

        session = Mock()
        session.graphrag = GraphRAGState()
        session.connection_id = "conn-1"
        monkeypatch.setattr(handler, "GraphRAGManager", Recording)
        monkeypatch.setattr(handler, "_save_graphrag_state", _noop)
        monkeypatch.setattr(handler, "update_workspace_section", _noop)
        monkeypatch.setattr(handler, "_table_info_to_dict", lambda t: t)
        monkeypatch.setattr(handler, "_view_info_to_dict", lambda v: v)
        monkeypatch.setenv("AUTO_ONTOLOGY", "false")

        await handler._auto_initialize_graphrag_background(
            "public", _tables(1), session, Mock()
        )

        assert threads and threads[0] != threading.get_ident()


def _hold_vector_writes(manager: GraphRAGManager, monkeypatch) -> tuple[Any, Any]:
    """Make the manager's vector writes wait for a release.

    Returns:
        An event set once the writes have started, and the release.
    """
    started, release = threading.Event(), threading.Event()
    real = manager._write_vectors

    def held(embeddings, dropped):
        started.set()
        assert release.wait(timeout=10)
        real(embeddings, dropped)

    monkeypatch.setattr(manager, "_write_vectors", held)
    return started, release


class TestVectorWritesLeaveTheLoop:
    """After embedding, the vector store's writes held the loop next: 0.8 s
    at 300 tables of 12 columns, nearly all of indexing on TF-IDF."""

    async def test_they_run_in_another_thread(self, manager, monkeypatch):
        threads: list[int] = []
        real = manager.vector_store.add_elements_batch

        def record(elements):
            threads.append(threading.get_ident())
            return real(elements)

        monkeypatch.setattr(manager.vector_store, "add_elements_batch", record)

        await manager.aindex_schema(_tables(), "public", accumulate=False)

        assert threads and threading.get_ident() not in threads
        assert manager.vector_store.get_statistics()["total_elements"] > 0

    async def test_the_loop_runs_while_they_write(self, manager, monkeypatch):
        started, release = _hold_vector_writes(manager, monkeypatch)
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while not release.is_set():
                ticks += 1
                await asyncio.sleep(0)

        indexing = asyncio.create_task(
            manager.aindex_schema(_tables(), "public", accumulate=False)
        )
        ticking = asyncio.create_task(tick())
        assert await asyncio.to_thread(started.wait, 10), "writes never started"
        release.set()
        await indexing
        await ticking

        assert ticks > 0
        assert manager.graph_retriever.graph.number_of_nodes() == 2


class TestSearchesSeeTheSchemaWhole:
    """With the vectors written from a worker, the index holds some of a
    schema while the graph holds none of it; searches wait that out."""

    async def test_a_search_waits_for_the_graph(self, manager, monkeypatch):
        await manager.aindex_schema(_tables(2), "public", accumulate=False)
        other = [dict(t, name=f"o_{t['name']}", schema="sales") for t in _tables(2)]
        started, release = _hold_vector_writes(manager, monkeypatch)
        nodes_seen: list[int] = []
        real_search = manager.search_schema

        def search(*args, **kwargs):
            nodes_seen.append(manager.graph_retriever.graph.number_of_nodes())
            return real_search(*args, **kwargs)

        monkeypatch.setattr(manager, "search_schema", search)

        indexing = asyncio.create_task(
            manager.aindex_schema(other, "sales", accumulate=True)
        )
        assert await asyncio.to_thread(started.wait, 10)
        searching = asyncio.create_task(manager.asearch_schema("value"))
        for _ in range(50):
            await asyncio.sleep(0)
        assert not searching.done(), "the search read a half-written index"

        release.set()
        await indexing
        await searching

        assert nodes_seen == [4]

    async def test_nothing_to_wait_for_returns_at_once(self, manager):
        await manager.settled()
        await manager.aindex_schema(_tables(), "public", accumulate=False)
        await manager.settled()
        assert manager._writing is None

    async def test_a_failed_write_lets_searches_go_on(self, manager, monkeypatch):
        def fail(_elements):
            raise RuntimeError("disk full")

        monkeypatch.setattr(manager.vector_store, "add_elements_batch", fail)

        with pytest.raises(RuntimeError, match="disk full"):
            await manager.aindex_schema(_tables(), "public", accumulate=False)

        await asyncio.wait_for(manager.settled(), timeout=1)
        assert manager._initialized is False

    async def test_a_cancelled_indexing_holds_searches_until_its_writes_end(
        self, manager, monkeypatch
    ):
        """The worker keeps writing after its task is cancelled."""
        await manager.aindex_schema(_tables(2), "public", accumulate=False)
        started, release = _hold_vector_writes(manager, monkeypatch)
        indexing = asyncio.create_task(
            manager.aindex_schema(_tables(3), "public", accumulate=True)
        )
        assert await asyncio.to_thread(started.wait, 10)

        indexing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await indexing
        waiting = asyncio.create_task(manager.settled())
        for _ in range(20):
            await asyncio.sleep(0)
        assert not waiting.done()

        release.set()
        await asyncio.wait_for(waiting, timeout=10)
        assert manager._writing is None

    async def test_a_cancelled_indexing_still_publishes_the_graph_it_wrote_for(
        self, manager, monkeypatch
    ):
        """Its vectors land; a search let through then must find them joinable.

        Releasing searches with the vectors in and the graph not, a search found
        public.t2 while the graph held only t0 and t1.
        """
        await manager.aindex_schema(_tables(2), "public", accumulate=False)
        started, release = _hold_vector_writes(manager, monkeypatch)
        indexing = asyncio.create_task(
            manager.aindex_schema(_tables(3), "public", accumulate=True)
        )
        assert await asyncio.to_thread(started.wait, 10)
        indexing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await indexing

        release.set()
        await asyncio.wait_for(manager.settled(), timeout=10)

        found = {
            hit["element"]["name"]
            for hit in await manager.asearch_schema("t2", element_type="table")
        }
        assert "t2" in found
        assert manager.graph_retriever.graph.number_of_nodes() == 3

    async def test_the_next_indexing_writes_after_a_cancelled_ones_writes(
        self, manager, monkeypatch
    ):
        """The caller's lock ends with the cancelled task, not its worker."""
        started, release = threading.Event(), threading.Event()
        events: list[str] = []
        real = manager._write_vectors

        def held(embeddings, dropped):
            events.append("start")
            if len(events) == 1:
                started.set()
                assert release.wait(timeout=10)
            real(embeddings, dropped)
            events.append("end")

        monkeypatch.setattr(manager, "_write_vectors", held)
        first = asyncio.create_task(
            manager.aindex_schema(_tables(2), "public", accumulate=False)
        )
        assert await asyncio.to_thread(started.wait, 10)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second = asyncio.create_task(
            manager.aindex_schema(_tables(3), "public", accumulate=False)
        )
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert events == ["start"], "the next writes started alongside"

        release.set()
        await asyncio.wait_for(second, timeout=10)
        assert events == ["start", "end", "start", "end"]
        assert manager.graph_retriever.graph.number_of_nodes() == 3

    async def test_a_cancelled_search_leaves_the_others_waiting(
        self, manager, monkeypatch
    ):
        started, release = _hold_vector_writes(manager, monkeypatch)
        indexing = asyncio.create_task(
            manager.aindex_schema(_tables(), "public", accumulate=False)
        )
        assert await asyncio.to_thread(started.wait, 10)
        first = asyncio.create_task(manager.settled())
        second = asyncio.create_task(manager.settled())
        await asyncio.sleep(0)

        first.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not second.done()

        release.set()
        await indexing
        await asyncio.wait_for(second, timeout=10)


async def _noop(*_args: Any, **_kwargs: Any) -> Any:
    return None


class _IndexingManager:
    """A manager with an indexing to wait out; the wait is where a
    ``connect_database`` can land."""

    def __init__(self) -> None:
        self.during_wait: Any = None
        self.written: list[str] = []

    async def settled(self) -> None:
        if self.during_wait is not None:
            self.during_wait()

    def add_semantic_context(self, target, context, source="client"):
        self.written.append(target)
        return {"element_id": f"semantic:{target}", "searchable": True}

    def get_schema_overview(self) -> dict[str, Any]:
        return {"schema_name": "public"}


def _switching_session() -> tuple[Any, _IndexingManager, _IndexingManager]:
    """A session on one database that moves to another during the wait."""
    from src.session import ConnectionRuntime, SessionData

    old_manager, new_manager = _IndexingManager(), _IndexingManager()
    session = SessionData()
    old = ConnectionRuntime("old-database")
    old.graphrag.graphrag_manager = old_manager
    old.graphrag.graphrag_initialized = True
    session.bind_runtime(old)
    session.connection_id = "old-database"

    def reconnect() -> None:
        session.unbind_runtime()
        new = ConnectionRuntime("new-database")
        new.graphrag.graphrag_manager = new_manager
        new.graphrag.graphrag_initialized = True
        session.bind_runtime(new)
        session.connection_id = "new-database"

    old_manager.during_wait = reconnect
    return session, old_manager, new_manager


def _services_for(session: Any) -> Any:
    from src.handler_context import HandlerContext

    return HandlerContext(
        get_session_data=lambda _ctx: session,
        create_error_response=lambda message, code=None, *rest: {
            "success": False,
            "error": message,
            "error_type": code,
        },
    )


class TestWaitingWorkStaysWithItsDatabase:
    """After waiting for an indexing, a call writes into the index it waited
    on, and only while the session is still on that database: the newly
    connected database's index is shared by every session on it."""

    async def test_semantic_context_is_not_written_into_another_database(self):
        session, old, new = _switching_session()

        result = await handler.graphrag_add_semantic_context(
            Mock(), "orders.total", "revenue", _services_for(session)
        )

        assert result["error_type"] == "connection_changed"
        assert old.written == [] and new.written == []

    async def test_an_unchanged_connection_still_writes(self):
        session, old, _new = _switching_session()
        old.during_wait = None

        result = await handler.graphrag_add_semantic_context(
            Mock(), "orders.total", "revenue", _services_for(session)
        )

        assert result["success"] is True
        assert old.written == ["orders.total"]

    async def test_the_overview_is_not_another_databases(self):
        session, _old, _new = _switching_session()

        result = await handler.graphrag_overview(Mock(), _services_for(session))

        assert result["error_type"] == "connection_changed"
