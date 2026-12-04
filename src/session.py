# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Session state management for OrionBelt Analytics.

Provides decomposed, focused state objects for per-session isolation.
Each MCP session gets its own SessionData instance containing:
- ConnectionState: database connection tracking
- SchemaCache: cached schema analysis results (multi-schema)
- SchemaState: per-schema ontology + GraphRAG state (multi-schema)
- RDFStoreState: Oxigraph RDF store (connection-scoped, multi-schema via named graphs)
"""

import asyncio
import logging
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from .utils import utc_now

logger = logging.getLogger(__name__)


class ConnectionState:
    """Database connection tracking."""

    def __init__(self) -> None:
        self.connection_id: str | None = None
        self.connected_at: datetime | None = None
        self.db_manager: Any | None = None  # DatabaseManager (avoid circular import)


class OntologyState:
    """Ontology generation and loading state."""

    def __init__(self) -> None:
        self.ontology_file: str | None = None
        self.r2rml_file: str | None = None
        self.loaded_ontology: str | None = None  # TTL content
        self.loaded_ontology_path: str | None = None  # File path
        self.obqc_validator: Any | None = None  # OBQCValidator (avoid circular import)
        self.ontology_enriched: bool = False  # True after semantic names applied
        # The RDF named graph the active ontology was loaded into; tools that
        # rewrite the ontology refresh this graph, not a default one.
        self.rdf_graph_uri: str | None = None
        # The connection's join graph extended with the loaded ontology's
        # relationships, with what it was built from: (graph, generation,
        # validator, extended graph). Rebuilt when any of those changes.
        self.join_graph: tuple[Any, int, Any, Any] | None = None


class SchemaCache:
    """Cached schema analysis results (multi-schema capable)."""

    def __init__(self) -> None:
        self._cached_schema: dict[str, list[Any]] | None = (
            None  # schema_name -> List[TableInfo]
        )
        # Views are cached separately, not folded into _cached_schema, because
        # every consumer of that dict feeds the ontology -- and views are
        # deliberately kept out of it. They exist here only to reach GraphRAG.
        self._cached_views: dict[str, list[Any]] | None = (
            None  # schema_name -> List[ViewInfo]
        )
        self._last_analyzed_schema: str | None = None

    def cache_schema_analysis(self, schema_name: str, tables_info: list[Any]) -> None:
        """Cache schema analysis results for reuse."""
        if self._cached_schema is None:
            self._cached_schema = {}
        cache_key = schema_name or "_default_"
        self._cached_schema[cache_key] = tables_info
        self._last_analyzed_schema = schema_name
        logger.debug(
            f"Cached schema analysis for '{cache_key}': {len(tables_info)} tables"
        )

    def get_cached_schema(self, schema_name: str) -> list[Any] | None:
        """Get cached schema analysis results if available."""
        if self._cached_schema is None:
            return None
        cache_key = schema_name or "_default_"
        cached = self._cached_schema.get(cache_key)
        if cached:
            logger.debug(f"Using cached schema for '{cache_key}': {len(cached)} tables")
        return cached

    def get_all_cached_tables(self) -> list[Any]:
        """Every discovered table across all schemas on this connection.

        A table's near-copy may sit in another schema -- staging beside
        production -- so finding near-copies needs the union.
        """
        if self._cached_schema is None:
            return []
        return [table for tables in self._cached_schema.values() for table in tables]

    def cache_views(self, schema_name: str, views_info: list[Any]) -> None:
        """Cache discovered views for reuse by GraphRAG indexing."""
        if self._cached_views is None:
            self._cached_views = {}
        cache_key = schema_name or "_default_"
        self._cached_views[cache_key] = views_info
        logger.debug(f"Cached views for '{cache_key}': {len(views_info)} views")

    def get_cached_views(self, schema_name: str) -> list[Any]:
        """Get cached views, or an empty list when none were discovered."""
        if self._cached_views is None:
            return []
        return self._cached_views.get(schema_name or "_default_", [])

    def has_cached_views(self, schema_name: str) -> bool:
        """Whether views were ever discovered for *schema_name*.

        Distinct from an empty list on purpose: a schema with no views and a
        schema nobody has looked at both read as "no views", so a truthiness
        check sent every caller back to the database forever.

        Args:
            schema_name: Schema to ask about.

        Returns:
            True if a discovery recorded a view set, empty or not.
        """
        if self._cached_views is None:
            return False
        return (schema_name or "_default_") in self._cached_views

    def get_all_cached_views(self) -> list[Any]:
        """Every discovered view across all schemas on this connection.

        OBQC is per session, not per schema, so it needs the union: a query may
        name a view from a schema discovered earlier.
        """
        if self._cached_views is None:
            return []
        return [view for views in self._cached_views.values() for view in views]

    def clear(self, schema_name: str | None = None) -> None:
        """Clear cached schema analysis.

        Args:
            schema_name: If provided, clear only that schema's cache.
                         If None, clear all cached schemas.
        """
        # Views clear with their schema. Leaving them behind outlives the
        # tables they came from, and OBQC would keep accepting objects from a
        # connection or schema that is no longer loaded.
        if schema_name is not None:
            cache_key = schema_name or "_default_"
            if self._cached_schema is not None:
                self._cached_schema.pop(cache_key, None)
            if self._cached_views is not None:
                self._cached_views.pop(cache_key, None)
            if self._last_analyzed_schema == schema_name:
                self._last_analyzed_schema = None
            logger.debug(f"Cleared schema cache for '{cache_key}'")
        else:
            self._cached_schema = None
            self._cached_views = None
            self._last_analyzed_schema = None
            logger.debug("Cleared all schema caches")

    def get_last_analyzed_schema(self) -> str | None:
        """Get the name of the last analyzed schema."""
        return self._last_analyzed_schema


class GraphRAGState:
    """GraphRAG integration state with background init tracking."""

    def __init__(self) -> None:
        self.graphrag_manager: Any | None = None  # GraphRAGManager
        self.graphrag_initialized: bool = False
        # Every in-flight background init, not just the newest. A single slot
        # lost earlier tasks whenever discover_schema overlapped -- normal in
        # the accumulative multi-schema flow -- leaving them running against a
        # session that teardown had already finished with.
        self.init_tasks: set[asyncio.Task[Any]] = set()
        # Serializes indexing on this connection. Embedding now happens off the
        # event loop, so two indexings that used to be serialized by a blocked
        # loop can interleave: both would see no manager and each build one, and
        # the embedder's vocabulary would be fitted from two threads at once.
        # Deliberately not the runtime's writer lock, which a teardown can hold
        # while awaiting these very tasks.
        self.index_lock = asyncio.Lock()

    def track_init_task(self, task: "asyncio.Task[Any]") -> None:
        """Register a background init task and forget it once it finishes.

        Args:
            task: The task to track until completion.
        """
        self.init_tasks.add(task)
        task.add_done_callback(self.init_tasks.discard)


class RDFStoreState:
    """Oxigraph RDF store state with Future-based init tracking.

    Connection-scoped (not per-schema). Oxigraph supports multiple schemas
    via named graphs within a single store.
    """

    def __init__(self) -> None:
        self.oxigraph_store: Any | None = None  # OxigraphStoreManager
        self.oxigraph_initialized: bool = False
        self._init_task: asyncio.Task[Any] | None = None


class SchemaState:
    """Per-schema state for ontology data.

    Each analyzed schema gets its own SchemaState so that switching
    schemas does not destroy the previous schema's ontology state.
    GraphRAG is connection-scoped (accumulative across schemas).
    """

    def __init__(self, schema_name: str):
        self.schema_name = schema_name
        self.schema_file: str | None = None
        self.ontology = OntologyState()


class PreparedOntologyCache:
    """A few ontology extractions, keyed by revision, newest kept.

    Bounded because an extraction of a large ontology is not small and two
    sessions on one database may hold different ones: a single slot would have
    them evict each other on every query.
    """

    def __init__(self, capacity: int = 4) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        # Read and written from worker threads as well as the loop -- an
        # ontology is prepared off the loop -- and a get moves an entry while a
        # put may be evicting one.
        self._guard = threading.Lock()

    def get(self, key: tuple[Any, ...]) -> Any | None:
        """The extraction stored under *key*, or None.

        Args:
            key: The revision identity the extraction was stored under.

        Returns:
            The prepared ontology, or None if it is not held.
        """
        with self._guard:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: tuple[Any, ...], prepared: Any) -> None:
        """Store an extraction, dropping the least recently used if full.

        Args:
            key: The revision identity to store it under.
            prepared: The prepared ontology.
        """
        with self._guard:
            self._entries[key] = prepared
            self._entries.move_to_end(key)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Drop every held extraction."""
        with self._guard:
            self._entries.clear()

    def __len__(self) -> int:
        """How many extractions are held."""
        with self._guard:
            return len(self._entries)


@dataclass(frozen=True)
class QueryResult:
    """One query result's rows, as the client received them."""

    rows: list[dict[str, Any]]
    columns: list[str]


class QueryResultCache:
    """A session's latest query results, by the result ID it was given.

    ``execute_sql_query`` keeps each result that has rows here and returns its
    ID, so ``generate_chart`` reads the rows on the server. Without it a model
    charting a result had to copy every row back into the call -- up to 5,000
    of them, paid for in tokens a second time and open to transcription errors.

    Bounded two ways, least recently used dropped first: by count, and by rows
    in all, since at 5,000 rows a result ten of them would hold 50,000 rows for
    one session. The newest result is always kept, whatever its size. Used on
    the event loop only.
    """

    def __init__(self, capacity: int = 10, max_rows: int = 20_000) -> None:
        self._capacity = capacity
        self._max_rows = max_rows
        self._entries: OrderedDict[str, QueryResult] = OrderedDict()
        self._rows = 0

    def put(self, rows: list[dict[str, Any]], columns: list[str]) -> str:
        """Keep a result and return its new ID.

        Args:
            rows: The result rows, as returned to the client.
            columns: The result's column names, in order.

        Returns:
            The result ID, e.g. ``qr_3fa91c0e``.
        """
        result_id = f"qr_{secrets.token_hex(4)}"
        while result_id in self._entries:
            result_id = f"qr_{secrets.token_hex(4)}"
        self._entries[result_id] = QueryResult(rows=rows, columns=columns)
        self._rows += len(rows)
        while len(self._entries) > 1 and (
            len(self._entries) > self._capacity or self._rows > self._max_rows
        ):
            _, dropped = self._entries.popitem(last=False)
            self._rows -= len(dropped.rows)
        return result_id

    def get(self, result_id: str) -> QueryResult | None:
        """The result kept under *result_id*, or None if it is not (or no longer).

        Args:
            result_id: An ID :meth:`put` returned.

        Returns:
            The result, now the most recently used one, or None.
        """
        entry = self._entries.get(result_id)
        if entry is not None:
            self._entries.move_to_end(result_id)
        return entry

    def __len__(self) -> int:
        """How many results are kept."""
        return len(self._entries)


class ConnectionRuntime:
    """Facts about one database, shared by every session connected to it.

    The line runs between what the *database* is and what a *user* is doing
    with it. Shared here: the database manager (it connects with the server's
    own credentials), the schema cache (tables, columns and keys as the
    database reports them) and GraphRAG (an index built from that schema).
    Owning those per session meant every reconnect and every second tab
    rebuilt them.

    Deliberately not shared: ontology state. Which ontology is active, a
    custom one brought in with ``load_my_ontology``, the semantic names applied
    to it and the OBQC validator built from it are a user's choices. Two
    people on one database may work with different ontologies, and one of them
    changing theirs must not swap the other's validator mid-conversation. That
    state stays on ``SessionData``, as does the current-schema pointer.

    The registry in ``ServerState`` keeps one runtime per connection ID and
    counts the sessions bound to it.
    """

    def __init__(self, connection_id: str) -> None:
        self.connection_id = connection_id
        self.db_manager: Any | None = None  # DatabaseManager
        self.schema_cache = SchemaCache()
        self.graphrag = GraphRAGState()
        # One parsed-and-extracted ontology review, keyed by the file it came
        # from and that file's mtime and size. Parsing an ontology dominates
        # suggest_semantic_names -- 1.7s of 1.9s for 400 tables -- and the same
        # file is read again by the second round of a 2026-07-28 request, and by
        # every repeat call. Keyed by the file rather than by the session, since
        # the file lives in this connection's workspace; one entry, because a
        # parsed ontology is large and the next call almost always wants the
        # same one.
        self.ontology_review: tuple[tuple[str, int, int], Any] | None = None
        # What OBQC extracts from an ontology, keyed by which ontology it was
        # and the base URI it was read under. The extraction is the same for
        # every session and every query -- 930ms of parsing and extracting at
        # 300 tables, against 89ms when the graph is already in memory -- while
        # the validator built from it stays per session, because its views and
        # its per-query state are a user's.
        self.obqc_prepared: PreparedOntologyCache = PreparedOntologyCache()

        # Serializes the tools that rewrite this state or the connection's
        # workspace on disk, which every session on the database shares
        # whatever it keeps in memory (discover_schema, generate_ontology,
        # apply_semantic_names, load_my_ontology, reset_cache,
        # cleanup_workspace, cleanup_old_versions, and the restore on connect).
        self.lock = asyncio.Lock()
        self.holders = 0  # sessions currently bound; managed by ServerState
        self.created_at: datetime = utc_now()


class SessionData:
    """Per-session data storage with multi-schema support.

    Connection-level state (ConnectionState, RDFStoreState) is shared
    across all schemas. Per-schema state (ontology, GraphRAG) is isolated
    in SchemaState instances keyed by schema name.
    """

    def __init__(self) -> None:
        # The authenticated user who opened it (issuer|subject), or None
        # without authentication. Only that user may resolve to it again.
        self.owner: str | None = None
        self.connection = ConnectionState()
        self.schema_cache = SchemaCache()
        self.rdf_store = RDFStoreState()

        # Held while this session is rebound to a database, and while any of its
        # tools publishes into the database it is bound to. Without it a
        # `connect_database` could land between a tool's await and its write,
        # and the write would reach whichever database the session had moved
        # to -- another database's cache, workspace, RDF store and GraphRAG,
        # shared with every session on it. The runtime's writer lock cannot
        # prevent that: it belongs to the runtime being written, and a rebind
        # makes it a different runtime. Not reentrant: take it once per call.
        self.binding_lock = asyncio.Lock()

        # Shared per-connection state, once ServerState has bound this session
        # to it. Unbound (tests, no registry) the session owns private copies.
        self.runtime: ConnectionRuntime | None = None

        # Connection-scoped state (shared across schemas)
        self.graphrag = GraphRAGState()

        # Multi-schema state (ontology is per-schema)
        self._schema_states: dict[str, SchemaState] = {}
        self._current_schema: str | None = None

        # Which schema this session last analysed: the default target of every
        # tool called without an explicit schema_name. A pointer to what the
        # *user* is working on, so it stays here even though the cached schema
        # data it points into is shared with the other sessions on this
        # database. Sharing it let one client's discover_schema redirect
        # another client's next generate_ontology.
        self._last_analyzed_schema: str | None = None

        # The name a client without a transport session uses to come back to
        # this session: minted by ServerState, passed as the `connection` tool
        # argument. An address, not a secret.
        self.handle: str | None = None
        # The schema tables are qualified with when the caller names none:
        # configured for the connection this session made, else the database's
        # current schema. The session's own -- two named connections may share
        # one database manager and differ only in their schema.
        self.working_schema: str | None = None
        # Whether the log has already said that a caller without session or
        # handle was placed here (the sole-session fallback). Once is enough.
        self.fallback_noted: bool = False

        # Rows of this session's latest query results, for generate_chart to
        # read by result_id. The user's own, like the queries that made them:
        # never on the shared runtime, where another session could chart them.
        # Kept across a connection change -- a result stays what it was.
        self.query_results = QueryResultCache()

        # Activity tracking for idle eviction
        self.created_at: datetime = utc_now()
        self.last_activity: datetime = utc_now()

    def touch(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = utc_now()

    # --- Multi-schema management ---

    @property
    def current_schema(self) -> str | None:
        """Name of the currently active schema."""
        return self._current_schema

    def set_current_schema(self, schema_name: str) -> "SchemaState":
        """Set the active schema, creating a SchemaState if needed.

        Args:
            schema_name: Schema name to activate

        Returns:
            The SchemaState for the activated schema
        """
        key = schema_name or "default"
        if key not in self._schema_states:
            self._schema_states[key] = SchemaState(key)
            logger.debug(f"Created SchemaState for '{key}'")
        self._current_schema = key
        logger.debug(f"Current schema set to '{key}'")
        return self._schema_states[key]

    def get_schema_state(
        self, schema_name: str | None = None
    ) -> Optional["SchemaState"]:
        """Get SchemaState for a specific or the current schema.

        Args:
            schema_name: Schema name to look up. If None, uses current schema.

        Returns:
            SchemaState if found, None otherwise.
        """
        key = schema_name or self._current_schema
        if key is None:
            return None
        key = key or "default"
        return self._schema_states.get(key)

    def get_or_create_schema_state(
        self, schema_name: str | None = None
    ) -> "SchemaState":
        """Get or create SchemaState for a specific or the current schema.

        If schema_name is None and no current schema is set, uses "default".
        """
        key = schema_name or self._current_schema or "default"
        if key not in self._schema_states:
            self._schema_states[key] = SchemaState(key)
        return self._schema_states[key]

    @property
    def schema_names(self) -> list[str]:
        """List of all schema names with active state."""
        return list(self._schema_states.keys())

    def clear_all_schema_states(self) -> None:
        """Clear all per-schema state (ontology, GraphRAG) for all schemas."""
        self._schema_states.clear()
        self._current_schema = None
        logger.debug("Cleared all schema states")

    # --- Convenience accessors ---
    # Delegate to the current schema's state for backward compatibility.
    # Handler code can also access schema state directly via
    # get_schema_state() for explicit schema targeting.

    @property
    def _current_schema_state(self) -> Optional["SchemaState"]:
        """Internal helper: get current SchemaState or None."""
        if self._current_schema is None:
            return None
        return self._schema_states.get(self._current_schema)

    def _ensure_schema_state(self) -> "SchemaState":
        """Internal helper: get or create current SchemaState."""
        return self.get_or_create_schema_state()

    # --- Shared connection runtime ---

    def bind_runtime(self, runtime: ConnectionRuntime) -> None:
        """Share ``runtime``'s state instead of this session's private copies.

        Only ``ServerState`` calls this; it owns the holder count.
        """
        self.runtime = runtime
        self.schema_cache = runtime.schema_cache
        self.graphrag = runtime.graphrag
        # Whatever manager this session brought is the runtime's business now.
        self.connection.db_manager = None

    def unbind_runtime(self, detach: bool = True) -> None:
        """Leave the runtime, leaving the shared state intact.

        Args:
            detach: True for a session that lives on (a connection change): it
                gets private, empty state back. False for a session being torn
                down: it keeps its references, so background work it started
                still lands in the shared state the other sessions read,
                rather than in objects nobody will look at again.
        """
        self.runtime = None
        if not detach:
            return
        self.schema_cache = SchemaCache()
        self.graphrag = GraphRAGState()
        self._last_analyzed_schema = None
        self.connection.db_manager = None

    # Connection properties

    @property
    def db_manager(self) -> Any | None:
        if self.runtime is not None:
            return self.runtime.db_manager
        return self.connection.db_manager

    @db_manager.setter
    def db_manager(self, value: Any | None) -> None:
        if self.runtime is not None:
            self.runtime.db_manager = value
        else:
            self.connection.db_manager = value

    @property
    def connection_id(self) -> str | None:
        return self.connection.connection_id

    @connection_id.setter
    def connection_id(self, value: str | None) -> None:
        self.connection.connection_id = value

    @property
    def connected_at(self) -> datetime | None:
        return self.connection.connected_at

    @connected_at.setter
    def connected_at(self, value: datetime | None) -> None:
        self.connection.connected_at = value

    # Ontology properties (per-schema via current schema)

    @property
    def ontology_file(self) -> str | None:
        ss = self._current_schema_state
        return ss.ontology.ontology_file if ss else None

    @ontology_file.setter
    def ontology_file(self, value: str | None) -> None:
        self._ensure_schema_state().ontology.ontology_file = value

    @property
    def r2rml_file(self) -> str | None:
        ss = self._current_schema_state
        return ss.ontology.r2rml_file if ss else None

    @r2rml_file.setter
    def r2rml_file(self, value: str | None) -> None:
        self._ensure_schema_state().ontology.r2rml_file = value

    @property
    def loaded_ontology(self) -> str | None:
        ss = self._current_schema_state
        return ss.ontology.loaded_ontology if ss else None

    @loaded_ontology.setter
    def loaded_ontology(self, value: str | None) -> None:
        self._ensure_schema_state().ontology.loaded_ontology = value

    @property
    def ontology_graph_uri(self) -> str | None:
        """The RDF named graph this schema's active ontology lives in."""
        ss = self._current_schema_state
        return ss.ontology.rdf_graph_uri if ss else None

    @ontology_graph_uri.setter
    def ontology_graph_uri(self, value: str | None) -> None:
        self._ensure_schema_state().ontology.rdf_graph_uri = value

    @property
    def ontology_join_graph(self) -> tuple[Any, int, Any, Any] | None:
        """The join graph extended by this schema's loaded ontology, if built."""
        ss = self._current_schema_state
        return ss.ontology.join_graph if ss else None

    @ontology_join_graph.setter
    def ontology_join_graph(self, value: tuple[Any, int, Any, Any] | None) -> None:
        self._ensure_schema_state().ontology.join_graph = value

    @property
    def loaded_ontology_path(self) -> str | None:
        ss = self._current_schema_state
        return ss.ontology.loaded_ontology_path if ss else None

    @loaded_ontology_path.setter
    def loaded_ontology_path(self, value: str | None) -> None:
        self._ensure_schema_state().ontology.loaded_ontology_path = value

    @property
    def obqc_validator(self) -> Any | None:
        ss = self._current_schema_state
        return ss.ontology.obqc_validator if ss else None

    @obqc_validator.setter
    def obqc_validator(self, value: Any | None) -> None:
        self._ensure_schema_state().ontology.obqc_validator = value

    @property
    def ontology_enriched(self) -> bool:
        ss = self._current_schema_state
        return ss.ontology.ontology_enriched if ss else False

    @ontology_enriched.setter
    def ontology_enriched(self, value: bool) -> None:
        self._ensure_schema_state().ontology.ontology_enriched = value

    # Schema file (per-schema via current schema)

    @property
    def schema_file(self) -> str | None:
        ss = self._current_schema_state
        return ss.schema_file if ss else None

    @schema_file.setter
    def schema_file(self, value: str | None) -> None:
        self._ensure_schema_state().schema_file = value

    # GraphRAG properties (connection-scoped, accumulative across schemas)

    @property
    def graphrag_manager(self) -> Any | None:
        return self.graphrag.graphrag_manager

    @graphrag_manager.setter
    def graphrag_manager(self, value: Any | None) -> None:
        self.graphrag.graphrag_manager = value

    @property
    def graphrag_initialized(self) -> bool:
        return self.graphrag.graphrag_initialized

    @graphrag_initialized.setter
    def graphrag_initialized(self, value: bool) -> None:
        self.graphrag.graphrag_initialized = value

    # RDF Store properties (connection-scoped, unchanged)

    @property
    def oxigraph_store(self) -> Any | None:
        return self.rdf_store.oxigraph_store

    @oxigraph_store.setter
    def oxigraph_store(self, value: Any | None) -> None:
        self.rdf_store.oxigraph_store = value

    @property
    def oxigraph_initialized(self) -> bool:
        return self.rdf_store.oxigraph_initialized

    @oxigraph_initialized.setter
    def oxigraph_initialized(self, value: bool) -> None:
        self.rdf_store.oxigraph_initialized = value

    # --- Delegated methods ---

    def cache_schema_analysis(self, schema_name: str, tables_info: list[Any]) -> None:
        """Cache schema analysis results for reuse, and make this the active schema."""
        self.schema_cache.cache_schema_analysis(schema_name, tables_info)
        self.mark_schema_analyzed(schema_name)

    def mark_schema_analyzed(self, schema_name: str) -> None:
        """Make ``schema_name`` this session's default target.

        Called when the session analyses a schema, *including* when the answer
        came from the cache another session filled: what matters is that this
        client asked for this schema, not who paid for the round trip.

        Args:
            schema_name: The schema just discovered.
        """
        self._last_analyzed_schema = schema_name

    def get_cached_schema(self, schema_name: str) -> list[Any] | None:
        """Get cached schema analysis results if available."""
        return self.schema_cache.get_cached_schema(schema_name)

    def cache_views(self, schema_name: str, views_info: list[Any]) -> None:
        """Cache discovered views for reuse by GraphRAG indexing."""
        self.schema_cache.cache_views(schema_name, views_info)

    def get_cached_views(self, schema_name: str) -> list[Any]:
        """Get cached views, or an empty list when none were discovered."""
        return self.schema_cache.get_cached_views(schema_name)

    def has_cached_views(self, schema_name: str) -> bool:
        """Whether views were ever discovered for *schema_name*."""
        return self.schema_cache.has_cached_views(schema_name)

    def get_all_cached_views(self) -> list[Any]:
        """Every discovered view across all schemas on this connection."""
        return self.schema_cache.get_all_cached_views()

    def get_all_cached_tables(self) -> list[Any]:
        """Every discovered table across all schemas on this connection."""
        return self.schema_cache.get_all_cached_tables()

    def clear_schema_cache(self, schema_name: str | None = None) -> None:
        """Clear cached schema analysis.

        Args:
            schema_name: If provided, clear only that schema. If None, clear all.
        """
        self.schema_cache.clear(schema_name)
        if schema_name is None or schema_name == self._last_analyzed_schema:
            self._last_analyzed_schema = None

    def get_last_analyzed_schema(self) -> str | None:
        """The schema this session last analysed, if any.

        This session's own pointer, never another session's: they share the
        cached schema data, not which schema is being worked on.
        """
        return self._last_analyzed_schema
