# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Coverage tests for server_state helpers and the ServerState registry."""

import types
import unittest
from datetime import timedelta

from src.database_manager import ColumnInfo, TableInfo
from src.exceptions import SessionRequiredError
from src.server_state import (
    ErrorResponse,
    ServerState,
    _calculate_schema_hash,
    _clear_session_state,
    create_error_response,
    get_session_id,
)
from src.session import SessionData
from src.utils import utc_now


def _table():
    return TableInfo(
        name="t",
        schema="public",
        columns=[
            ColumnInfo("id", "INTEGER", False, True, False, comment=None),
            ColumnInfo("name", "VARCHAR", True, False, False, comment=None),
        ],
        primary_keys=["id"],
        foreign_keys=[],
        comment=None,
        row_count=1,
    )


class TestSessionIdAndErrors(unittest.TestCase):
    def test_get_session_id_from_session_id(self):
        ctx = types.SimpleNamespace(session_id="abc")
        self.assertEqual(get_session_id(ctx), "abc")

    def test_get_session_id_never_falls_back_to_a_shared_bucket(self):
        """A request without a session ID is an error, not a common session.

        This is what the sessionless 2026-07-28 protocol era looks like. A
        shared fallback would hand every such client the same database
        manager, ontology and GraphRAG state.
        """
        for ctx in (
            types.SimpleNamespace(),
            types.SimpleNamespace(session_id=None),
            types.SimpleNamespace(session_id=""),
        ):
            with self.assertRaises(SessionRequiredError) as raised:
                get_session_id(ctx)
            self.assertEqual(
                raised.exception.to_response()["error_type"], "session_required"
            )

    def test_get_session_id_ignores_session_object_identity(self):
        """A memory address is reused after collection, so it is no identity."""
        ctx = types.SimpleNamespace(session=object())
        with self.assertRaises(SessionRequiredError):
            get_session_id(ctx)

    def test_error_response(self):
        r = create_error_response("boom", "bad", "details")
        self.assertEqual(r["error"], "boom")
        self.assertEqual(r["error_type"], "bad")
        self.assertEqual(ErrorResponse(error="x").error_type, "unknown")


class TestSchemaHash(unittest.TestCase):
    def test_hash_is_deterministic_and_order_independent(self):
        h1 = _calculate_schema_hash([_table()])
        h2 = _calculate_schema_hash([_table()])
        self.assertEqual(h1, h2)

    def test_hash_changes_with_structure(self):
        t = _table()
        t2 = _table()
        t2.name = "other"
        self.assertNotEqual(_calculate_schema_hash([t]), _calculate_schema_hash([t2]))


class TestClearSessionState(unittest.TestCase):
    def test_clears_connection_scoped_state(self):
        session = SessionData()
        session.graphrag_initialized = True
        session.oxigraph_initialized = True
        _clear_session_state(session, reason="test")
        self.assertFalse(session.graphrag_initialized)
        self.assertIsNone(session.graphrag_manager)
        self.assertFalse(session.oxigraph_initialized)


class TestServerState(unittest.IsolatedAsyncioTestCase):
    """Async-capable base, because test_evict_idle_sessions is a coroutine.

    Under plain TestCase an ``async def`` test is never awaited: unittest calls
    it, gets a coroutine back, discards it and reports a pass. The eviction test
    below silently did nothing for its whole life -- it only surfaced as a
    RuntimeWarning about a coroutine never awaited. Sync test methods run
    unchanged under this base.
    """

    def test_session_lifecycle(self):
        ss = ServerState()
        s = ss.get_session("s1")
        self.assertIsInstance(s, SessionData)
        self.assertEqual(ss.session_count, 1)
        # Same id returns same object
        self.assertIs(ss.get_session("s1"), s)
        ss.cleanup_session("s1")
        self.assertEqual(ss.session_count, 0)

    def test_get_ontology_generator(self):
        gen = ServerState().get_ontology_generator(base_uri="http://x/")
        self.assertTrue(hasattr(gen, "generate_from_schema"))

    async def test_evict_idle_sessions(self):
        ss = ServerState()
        s = ss.get_session("old")
        s.last_activity = utc_now() - timedelta(hours=1)
        await ss._evict_idle_sessions(idle_timeout=1)
        self.assertEqual(ss.session_count, 0)

    def test_cleanup_all(self):
        ss = ServerState()
        ss.get_session("a")
        ss.get_session("b")
        ss.cleanup()
        self.assertEqual(ss.session_count, 0)


if __name__ == "__main__":
    unittest.main()
