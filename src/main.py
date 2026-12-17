# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Main MCP server application using FastMCP.

This module is a thin registration layer: it builds the FastMCP server, wires up
resources, and exposes one ``@mcp.tool()`` wrapper per tool that delegates to a
handler in ``src/handlers/``. The supporting machinery lives in dedicated
modules so this file stays mostly decorators + delegation:

- session state, request helpers, error responses -> :mod:`src.server_state`
- constrained MCP parameter types -> :mod:`src.tool_types`
- skill resources -> :mod:`src.resources`
"""

import functools
import inspect
import logging
import os
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal, cast

from dotenv import load_dotenv
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Image
from mcp import MCPDeprecationWarning
from mcp.types import InputRequiredResult, ToolAnnotations
from pydantic import Field

from . import __name__ as SERVER_NAME
from . import __version__

# --- Centralized path and env loading (Task 1 & 2) ---
from .auth import (
    build_auth_provider,
    current_bearer,
    current_user,
    tool_scope_middleware,
)
from .config import config_manager, resolve_mcp_cache_ttl
from .paths import ensure_output_dir, get_env_file_path

# Load environment variables using centralized path resolution (Task 1: C4 fix)
env_path = get_env_file_path()
env_loaded = False
if env_path:
    load_dotenv(str(env_path))
    env_loaded = True

# Configure logging
log_level = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, log_level),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Log environment loading info
if env_loaded:
    logger.info(f"Environment loaded from: {env_path}")
else:
    logger.warning("No .env file found - environment variables may not be available")

# Ensure output directory exists (Task 2: S3)
ensure_output_dir()


# --- MCP Server Setup ---


def _silence_logging_deprecation() -> None:
    """Drop the one deprecation warning an operator can do nothing about.

    Progress messages reach the client through MCP Logging, which the
    2026-07-28 revision deprecated with a removal window of at least twelve
    months. FastMCP 4 keeps sending them on purpose and the MCP SDK warns on
    every connection that does. Every message this server sends goes through
    ``notify_client`` in ``src/utils.py``; that function is what changes when
    Logging goes, and until then the warning is noise in the server log. Only
    this message is filtered: any other MCP deprecation still shows.
    """
    warnings.filterwarnings(
        "ignore",
        message=r"The logging capability is deprecated",
        category=MCPDeprecationWarning,
    )


_silence_logging_deprecation()

# Cache hints (MCP 2026-07-28, SEP-2549) let a client keep the tool list, the
# resource list and resource reads instead of fetching them again on every
# turn. All three are safe to keep here: the tool list and the skills only
# change with a release or a restart (skills, SKILLS_DIRS included, are read at
# startup), and every chart widget has a URI of its own, so a cached read can
# never be a stale chart. One hint covers them all, and chart
# reads carry a user's data, hence "private": a shared intermediary must not
# serve one user's cached result to another.
_CACHE_TTL = resolve_mcp_cache_ttl()

_AUTH_CONFIG = config_manager.get_auth_config()

mcp = FastMCP(
    name=SERVER_NAME,
    version=__version__,
    # Bearer-token verification on the HTTP transport when MCP_AUTH=jwt, and
    # each tool's scope when MCP_AUTH_TOOL_SCOPES=true.
    auth=build_auth_provider(_AUTH_CONFIG),
    middleware=tool_scope_middleware(_AUTH_CONFIG),
    cache_ttl=_CACHE_TTL or None,
    cache_scope="private" if _CACHE_TTL else None,
    instructions="""
# OrionBelt Analytics - AI-Powered Database Intelligence

Semantic database analysis with ontology-enhanced Text-to-SQL over 8 databases:
PostgreSQL, MySQL, Snowflake, ClickHouse, Dremio, BigQuery, DuckDB, Databricks.

## Capabilities

- **Schema Intelligence** - table/column analysis with relationship mapping
- **Ontology Generation** - RDF/OWL with the `oba:` namespace linking classes to SQL tables; auto JOIN conditions from relationships; load custom ontologies and emit R2RML
- **GraphRAG** - semantic schema discovery and join-path traversal
- **Persistent RDF Store** - Oxigraph-backed SPARQL 1.1 over generated ontologies
- **Safe SQL** - read-only enforcement, injection prevention, fan-trap detection, timeouts, max 5,000 rows
- **Visualization** - interactive Plotly/Matplotlib charts

## Recommended Workflow

`list_databases()` -> `connect_database(database=...)` -> `list_schemas()` -> `discover_schema()` ->
`generate_ontology()` -> `execute_sql_query()`. Only when the user asks for a chart: `generate_chart(result_id=...)`

## Skills (MCP resources)

Read a skill before the work it covers. Each is `skill://<name>/SKILL.md`; list resources for any more this server offers.

- `skill://fan-trap-prevention/SKILL.md` - prevent data multiplication in multi-table queries
- `skill://sql-best-practices/SKILL.md` - identifier qualification and safe patterns
- `skill://chart-examples/SKILL.md` - visualization guide for all chart types
- `skill://analytical-workflow/SKILL.md` - the tool chain for a whole analysis session

## Important Notes

- Always fully qualify identifiers: `schema.table.column`
- Review `foreign_keys` from `discover_schema()` before complex JOINs
- `execute_sql_query()` runs built-in syntax, security, and OBQC validation
- For multi-fact aggregation, use the UNION ALL pattern (see `skill://fan-trap-prevention/SKILL.md`)
- Databases are configured on the server by name; `list_databases()` shows them with descriptions. Match the user's wording ("the finance database") to one, and ask if more than one fits
- Successful results name the most likely next call: `next_steps` (a list of tool, arguments, why) or a "Next step" section. Follow it unless the user asked for something else
- `connect_database()` returns a connection handle (e.g. `ob_k2m9qa`). Every tool accepts it as the optional `connection` argument. If a call fails asking for a connection, pass the handle on every call from then on
""",
)


# --- MCP Resources: SKILL.md skills exposed over skill:// URIs ---
from .resources import register_resources  # noqa: E402

register_resources(mcp)


# --- Session state and per-request helpers (extracted to server_state) ---
# ServerState and _calculate_schema_hash are re-exported for tests that import
# them from main; F401 is suppressed for this re-export block.
from .exceptions import (  # noqa: E402
    SessionRequiredError,
    UnknownConnectionError,
)
from .handler_context import HandlerContext  # noqa: E402

# --- Handler imports (Task 7: C1/S2) ---
# Imported here to keep the handler layer decoupled from server setup.
from .handlers import chart as _h_chart  # noqa: E402
from .handlers import connection as _h_connection  # noqa: E402
from .handlers import graphrag as _h_graphrag  # noqa: E402
from .handlers import next_steps as _h_next_steps  # noqa: E402
from .handlers import ontology as _h_ontology  # noqa: E402
from .handlers import ontology_validation as _h_validation  # noqa: E402
from .handlers import query as _h_query  # noqa: E402
from .handlers import rdf as _h_rdf  # noqa: E402
from .handlers import schema as _h_schema  # noqa: E402
from .handlers import workspace as _h_workspace  # noqa: E402
from .server_state import (  # noqa: E402, F401
    ServerState,
    _calculate_schema_hash,
    _clear_session_state,
    _get_connection_fingerprint,
    _server_state,
    _transport_session_id,
    aclear_session_state,
    adopt_legacy_workspace,
    aget_session_obqc_validator,
    begin_connection_scope,
    create_error_response,
    end_connection_scope,
    get_oxigraph_store,
    get_session_data,
    get_session_db_manager,
    get_session_obqc_validator,
    get_session_safe_filename,
    load_ontology_from_session,
    peek_current_session,
    peek_session_data,
    remember_prepared_ontology,
    resolve_ontology_path,
)

# --- Constrained MCP parameter types (extracted to tool_types) ---
from .tool_types import (  # noqa: E402
    ReviewItem,
    _DbType,
    _DocBody,
    _FolderPath,
    _Identifier,
    _QueryBody,
    _QueryText,
    _ResultId,
    _SafeName,
    _ShortText,
    _Uri,
)
from .warehouse_login import DataSourceSignInError, UserLogin  # noqa: E402

_ConnectionHandle = Annotated[
    str,
    Field(
        max_length=64,
        description=(
            "Connection handle returned by connect_database (looks like "
            "'ob_k2m9qa'). Pass it on every call if your client does not keep "
            "an MCP session; otherwise omit it."
        ),
    ),
]

_ToolFunction = Callable[..., Awaitable[Any]]


def _connection_aware(
    mint: bool = False, renew: bool = True
) -> Callable[[_ToolFunction], _ToolFunction]:
    """Give a tool the optional ``connection`` argument and resolve it.

    MCP 2026-07-28 has no transport session, and the specification's answer is
    a server-minted handle passed as an ordinary tool argument. This decorator
    is that argument for every tool at once: it adds ``connection`` to the
    published signature, runs the call under the handle so that
    ``get_session_data(ctx)`` resolves the right session without any handler
    knowing about handles, and echoes the handle back to a caller who depends
    on it.

    Args:
        mint: True for ``connect_database``, which gives a caller with neither
            handle nor transport session a new session, and always announces
            the handle of the session it connected.
        renew: Whether the call may use the session's current warehouse
            connection, so a login as the user is renewed first. False for
            the tools that do not -- ``connect_database``, which signs in
            anew, and ``list_databases`` -- so a failed renewal never keeps a
            user from switching to another database.
    """

    def decorate(fn: _ToolFunction) -> _ToolFunction:
        signature = inspect.signature(fn)
        parameter = inspect.Parameter(
            "connection",
            inspect.Parameter.KEYWORD_ONLY,
            default=None,
            annotation=_ConnectionHandle | None,
        )

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            handle_argument = kwargs.pop("connection", None)
            ctx: Any = kwargs.get("ctx", args[0] if args else None)
            try:
                token = begin_connection_scope(ctx, handle_argument, mint)
                try:
                    if renew:
                        await _renew_user_login(ctx)
                    result = await fn(*args, **kwargs)
                    # Inside the scope: the echo resolves the session by the
                    # same handle the call ran under.
                    return _echo_handle(
                        ctx,
                        result,
                        explicit=handle_argument is not None,
                        announce=mint,
                    )
                finally:
                    end_connection_scope(token)
            except (
                SessionRequiredError,
                UnknownConnectionError,
                DataSourceSignInError,
            ) as e:
                # A caller that cannot be placed is an ordinary refusal, not a
                # fault. As a ToolError its message reaches the model verbatim,
                # survives mask_error_details, and is logged without the stack
                # trace FastMCP gives any other exception -- which a model that
                # forgets its handle would otherwise write on every call.
                raise ToolError(str(e)) from e

        # FastMCP builds the input schema from the signature and annotations.
        # Dropping __wrapped__ keeps it from looking through to ``fn``'s.
        wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
            parameters=[*signature.parameters.values(), parameter]
        )
        wrapper.__annotations__ = {
            **fn.__annotations__,
            "connection": _ConnectionHandle | None,
        }
        del wrapper.__wrapped__
        return wrapper

    return decorate


async def _renew_user_login(ctx: Any) -> None:
    """Renew the caller's warehouse token before a call that may use it.

    Only for a session whose connection logs in as the user
    (``DB_<NAME>_AUTH=user``): there the driver reads the token in a worker
    thread, which has no request to exchange from, so it is renewed here, in
    async code, from this request's token. Looked up without creating a
    session or reaching another user's.

    Raises:
        DataSourceSignInError: The caller must sign in (again), or the
            warehouse refused them; the tool answers with what to do.
    """
    session = peek_session_data(ctx)
    manager = getattr(session, "db_manager", None) if session is not None else None
    login = getattr(manager, "user_login", None)
    if isinstance(login, UserLogin):
        await login.renew(current_user(), current_bearer())


def _echo_handle(ctx: Any, result: Any, explicit: bool, announce: bool) -> Any:
    """Remind the caller of its handle when it has nothing else to go by.

    A client with a transport session is never bothered, except by
    ``connect_database``, which announces the handle once so that it is known
    before it is needed. Only text and dict results can carry it.
    """
    session = peek_current_session(ctx)
    handle = getattr(session, "handle", None)
    if not isinstance(handle, str):
        return result
    if announce:
        if not getattr(session, "connection_id", None):
            return result  # the connect failed; there is nothing to come back to
    elif not explicit and _transport_session_id(ctx) is not None:
        return result

    if isinstance(result, str):
        if announce:
            return (
                f"{result}\n\nConnection handle: {handle}\n"
                "If your client does not keep an MCP session, pass it as the "
                "`connection` argument of every following tool call."
            )
        return f"{result}\n\n[connection: {handle}]"
    if isinstance(result, dict):
        result.setdefault("connection", handle)
    return result


@asynccontextmanager
async def _writer_lock(ctx: Context) -> AsyncIterator[None]:
    """Locks held by the tools that rewrite shared per-connection state.

    Two, always in this order. The session's binding lock first: while it is
    held the session cannot be rebound, so the database this tool publishes
    into is the one it read. Then the runtime's writer lock, resolved only once
    the binding is fixed -- resolved earlier, it could name a runtime the
    session was about to leave. Sessions on the same database share schema,
    ontology and GraphRAG state, so two clients running ``discover_schema`` or
    ``cleanup_workspace`` at once would interleave; that is what the second
    lock is for. Readers take neither.
    """
    session = get_session_data(ctx)
    async with (
        _server_state.binding_lock(session),
        _server_state.writer_lock(session),
    ):
        yield


def _services() -> HandlerContext:
    """Build the per-request service bundle handed to handler functions.

    Reads the module-level helpers each call so test patches on these names
    (e.g. via ``src.main`` / ``src.server_state``) are honored.
    """
    return HandlerContext(
        get_session_data=get_session_data,
        get_session_db_manager=get_session_db_manager,
        get_session_safe_filename=get_session_safe_filename,
        get_session_obqc_validator=get_session_obqc_validator,
        aget_session_obqc_validator=aget_session_obqc_validator,
        remember_prepared_ontology=remember_prepared_ontology,
        get_oxigraph_store=get_oxigraph_store,
        load_ontology_from_session=load_ontology_from_session,
        resolve_ontology_path=resolve_ontology_path,
        create_error_response=create_error_response,
        server_state=_server_state,
        get_connection_fingerprint=_get_connection_fingerprint,
        adopt_legacy_workspace=adopt_legacy_workspace,
        clear_session_state=_clear_session_state,
        aclear_session_state=aclear_session_state,
        auto_initialize_graphrag_background=_h_graphrag._auto_initialize_graphrag_background,
        add_resource=mcp.add_resource,
    )


# What each tool does to its environment, as MCP tool annotations: a client or
# an approval layer can then tell the tools that only read from those that
# change state, and those from the ones that delete -- without a rule written
# for this server. Every tool's domain is the configured database and this
# server's workspace, so none is open-world. Hints, not guarantees: the
# confirmation cleanup_workspace asks for stays. query_sparql is closed-world
# because the store refuses SERVICE (federation).
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_WRITES = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False
)
_WRITES_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
# Deletes or overwrites: workspace files, archived versions, a saved semantic
# model or an uploaded ontology file of the same name, an ontology's named graph
# (whatever was added to it), a table's semantic context. Under the MCP
# specification anything short of purely additive is destructive.
_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False
)
_DESTRUCTIVE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)


def _with_next_steps[R](ctx: Context, tool: str, result: R) -> R:
    """The tool's result with the most likely next calls (handlers/next_steps).

    Returns a value of the same type: a dict gains ``next_steps``, a string a
    "Next step" section, anything else is returned as it came.
    """
    # Without a session the rules still work from the result alone -- the
    # first list_databases() of a sessionless client has none yet.
    session: Any = None
    try:
        session = get_session_data(ctx)
    except Exception as e:
        logger.debug(f"No session for next steps after {tool}: {e}")
    return cast(
        R,
        _h_next_steps.attach(result, _h_next_steps.for_tool(tool, session, result)),
    )


# ============================================================
# MCP Tool Registration
# ============================================================
# Each tool delegates to its handler module. The @mcp.tool()
# decorators MUST stay here for FastMCP registration.
# ============================================================


@mcp.tool(annotations=_WRITES)
@_connection_aware(mint=True, renew=False)
async def connect_database(
    ctx: Context,
    database: _Identifier | None = None,
    db_type: _DbType | None = None,  # type: ignore[valid-type]
) -> str | dict[str, Any]:
    """Connect to one of the databases this server is configured for.

    Name the database the user means -- call list_databases to see the names
    and what each holds. With only one configured, no argument is needed.
    Credentials stay on the server; they are never passed here.

    If a previous workspace exists for this connection, it is automatically
    restored (schema cache, ontology, GraphRAG, RDF store). The response
    indicates what was restored and which tools are ready to use.

    Args:
        database: Name of a configured database, e.g. 'finance-2025'
        db_type: Alternatively, a database type configured without a name -
            'postgresql', 'snowflake', 'dremio', 'clickhouse', 'bigquery',
            'duckdb', 'databricks', or 'mysql'

    Returns:
        Connection status with auto-restored workspace summary if available
    """
    # Rebinding is exactly what a publishing tool must not see happen halfway
    # through, so it waits for this session's own writers and they wait for
    # it. The handler takes the new runtime's writer lock itself, for the
    # restore, which keeps the order every tool uses: binding, then writer.
    async with _server_state.binding_lock(get_session_data(ctx)):
        return _with_next_steps(
            ctx,
            "connect_database",
            await _h_connection.connect_database(
                ctx,
                db_type,
                services=_services(),
                database=database,
            ),
        )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware(renew=False)
async def list_databases(ctx: Context) -> dict[str, Any]:
    """List the databases this server can connect to, by name.

    Call this first when the user names a database ("my finance-2025
    database") or does not say which one, then connect_database(database=...).
    Shows each one's name, type, description and target catalog/schema; never
    credentials. No connection needed.
    """
    return _with_next_steps(
        ctx, "list_databases", await _h_connection.list_databases(services=_services())
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def list_schemas(ctx: Context) -> list[str]:
    """Get a list of available schemas from the connected database.

    REQUIRES: connect_database must be called first.
    """
    return await _h_connection.list_schemas(ctx, services=_services())


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT)
@_connection_aware()
async def reset_cache(
    ctx: Context,
    cache_type: Literal["schema", "ontology", "all"] | None = None,
) -> dict[str, Any]:
    """Reset cached schema and/or ontology data to force re-analysis.

    Args:
        cache_type: Type of cache to reset ("schema", "ontology", "all", or None)

    Returns:
        Dictionary with status and cleared cache types
    """
    async with _writer_lock(ctx):
        return await _h_schema.reset_cache(ctx, cache_type, services=_services())


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def discover_schema(
    ctx: Context,
    schema_name: _Identifier | None = None,
    lightweight: bool = True,
) -> dict[str, Any]:
    """Analyze database schema and return table metadata with relationships.

    REQUIRES: connect_database must be called first and must complete before calling this tool.

    Args:
        schema_name: Schema to analyze (optional; without it, the connection's
            working schema, named in the connect_database response)
        lightweight: If True (default), return minimal data (table names, FK relationships, fan-trap warnings).
                     If False, return full schema with all column details.
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "discover_schema",
            await _h_schema.discover_schema(
                ctx,
                schema_name,
                lightweight,
                services=_services(),
            ),
        )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def get_table_details(
    ctx: Context,
    table_name: _Identifier,
    schema_name: _Identifier | None = None,
) -> dict[str, Any]:
    """Get detailed metadata for a single table. Only use when you need to
    inspect a specific table that the user asked about — do NOT call this for
    every table. discover_schema() and the ontology already contain full
    schema structure including columns, keys, and relationships.

    REQUIRES: connect_database must be called first.

    Args:
        table_name: Name of the table to analyze
        schema_name: Schema containing the table (optional, auto-detected)
    """
    return await _h_schema.get_table_details(
        ctx,
        table_name,
        schema_name,
        services=_services(),
    )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def generate_ontology(
    ctx: Context,
    schema_info: _DocBody | None = None,
    schema_name: _Identifier | None = None,
    base_uri: _Uri = "http://example.com/ontology/",
    auto_persist: bool = True,
    graph_uri: _Uri | None = None,
) -> str | dict[str, Any]:
    """Generate an RDF ontology from database schema. AUTO-ANALYZES schema if needed!

    Args:
        schema_name: Name of the schema to analyze and generate ontology for
        schema_info: Optional pre-analyzed schema JSON (usually not needed)
        base_uri: Base URI for the ontology (default: http://example.com/ontology/)
        auto_persist: If True (default), automatically store in Oxigraph RDF database.
        graph_uri: Optional custom graph URI for RDF storage

    Returns:
        Ontology TTL or status message
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "generate_ontology",
            await _h_ontology.generate_ontology(
                ctx,
                schema_info,
                schema_name,
                base_uri,
                auto_persist,
                graph_uri,
                services=_services(),
            ),
        )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def suggest_semantic_names(
    ctx: Context,
    ontology_file: _SafeName | None = None,
) -> dict[str, Any] | InputRequiredResult:
    """Extract and analyze names from a generated ontology to identify abbreviations and cryptic names.

    When the client advertises a model to sample from (and
    SEMANTIC_NAMING_MODE is not ``review``), the server asks it for names and
    pre-fills a ``suggestions`` dict, so the next call to
    ``apply_semantic_names`` can pass them through directly. Otherwise the
    response contains only the cryptic-name lists for manual review.

    Args:
        ontology_file: The ontology filename from generate_ontology response

    Returns:
        Dictionary containing extracted names, analysis results, and instructions
    """
    return _with_next_steps(
        ctx,
        "suggest_semantic_names",
        await _h_ontology.suggest_semantic_names(
            ctx,
            ontology_file,
            services=_services(),
        ),
    )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def apply_semantic_names(
    ctx: Context,
    suggestions: Annotated[str, Field(max_length=2000000)] | dict[str, Any],
    ontology_file: _SafeName | None = None,
    save_to_file: bool = True,
) -> str | dict[str, Any]:
    """Apply semantic name suggestions to an existing ontology.

    The suggestions parameter accepts a JSON object (or JSON string) with 'classes',
    'properties', and/or 'relationships' arrays. Each entry needs 'original_name'
    and 'suggested_name'.

    Example suggestions:
    {
      "classes": [
        {"original_name": "acctbal", "suggested_name": "AccountBalance", "description": "Account balance records"}
      ],
      "properties": [
        {"original_name": "bankid", "table_name": "acctbal", "suggested_name": "Bank Identifier"}
      ],
      "relationships": [
        {"original_name": "acctbal_to_banks", "suggested_name": "Account Bank Relationship"}
      ]
    }

    Args:
        suggestions: JSON object or string with classes/properties/relationships arrays (see example above)
        ontology_file: The ontology filename from generate_ontology response
        save_to_file: Whether to save the updated ontology to a file
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "apply_semantic_names",
            await _h_ontology.apply_semantic_names(
                ctx,
                suggestions,
                ontology_file,
                save_to_file,
                services=_services(),
            ),
        )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def validate_relationship(
    ctx: Context,
    from_table: _Identifier,
    column: _Identifier,
    to_table: _Identifier | None = None,
    from_schema: _Identifier | None = None,
) -> dict[str, Any]:
    """Check a relationship in the ontology against the data, and record the verdict.

    Use it on relationships inferred from column names or stated by an
    uploaded ontology, before relying on them -- or whenever a join's result
    looks wrong. Runs two read-only queries: how many non-null values of the
    key column exist in the referenced column, and whether that column is
    unique. Do not write your own queries or RDF notes for this.

    The verdict -- confirmed (>= 99% match), partial (>= 90%), refuted,
    target_not_unique (the join would multiply rows) or no_data -- is written
    into the active ontology with the oba: validation terms, refreshed in the
    RDF store, kept when the ontology is regenerated, and shown on joins by
    graphrag_find_join_path. Both tables are scanned, so on very large tables
    it takes as long as a full count.

    Args:
        from_table: Table holding the key column, e.g. 'purchases'
        column: The key column, e.g. 'purchasesupplier'
        to_table: The referenced table; needed only if the column references
            several tables
        from_schema: Schema of from_table; needed only if two schemas hold it

    Returns:
        The verdict with its counts, the queries run, and where it was recorded
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "validate_relationship",
            await _h_validation.validate_relationship(
                ctx,
                from_table,
                column,
                to_table,
                services=_services(),
                from_schema=from_schema,
            ),
        )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def review_ontology(
    ctx: Context,
    items: Annotated[list[ReviewItem], Field(max_length=500)] | None = None,
    reviewer: _Identifier | None = None,
) -> dict[str, Any]:
    """Mark ontology tables, columns and relationships as reviewed by a person.

    Generated ontologies are drafts. When the user has checked an element,
    record it: status 'reviewed' (checked and kept) or 'rejected' (wrong),
    or 'draft' to take a review back. A table is {table}; a column
    {table, column}; a relationship {table, column, to_table}. A composite
    key names all its columns comma-separated, with to_column in the same
    order. to_column, schema_name and to_schema choose when several elements
    match; an item that still matches several is reported, not marked.

    What it changes: execute_sql_query treats a reviewed relationship as a
    firm key -- a fan-trap across it blocks -- and a rejected one as no
    relationship to join on. suggest_semantic_names and apply_semantic_names
    leave reviewed elements' names alone: a reviewed element keeps the name
    and description it was reviewed with. Reviews are saved in the ontology
    (oba:reviewStatus, a new version) and kept when it is regenerated -- a
    relationship's only while it joins the same columns between the same
    schema-qualified tables.

    Call it without items to see what there is to review: every relationship
    with its identity (the fields to pass back as an item), where it comes
    from (declared, or inferred and how), its latest check on the data and
    its review status, and the counts.

    Args:
        items: The elements and their status, e.g.
            [{"table": "orders", "column": "cust", "to_table": "customers",
              "status": "reviewed", "note": "checked with finance"}]
        reviewer: Who reviewed them, as the user gives it; stored as given

    Returns:
        What was marked, what was not found, and the counts per status
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "review_ontology",
            await _h_validation.review_ontology(
                ctx,
                [item.model_dump() for item in items] if items else None,
                services=_services(),
                reviewer=reviewer,
            ),
        )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def confirm_join(
    ctx: Context,
    table: _Identifier,
    column: _Identifier,
    target_table: _Identifier,
    target_column: _Identifier | None = None,
    schema_name: _Identifier | None = None,
) -> dict[str, Any]:
    """Link a column to another table's key in the ontology, once the data confirms it.

    Use it for a column generate_ontology lists under JOINS TO CONFIRM --
    several keys hold its values, so the data cannot choose and you (or the
    user) pick the table the column means -- or for any reference the
    ontology misses. The join is checked on all rows first, as
    validate_relationship checks one: only a confirmed join is added, with
    its verdict, so execute_sql_query treats it like a checked key. The
    ontology is saved as a new version and the join kept when it is
    regenerated. A join the data does not confirm is reported, not added.

    Args:
        table: Table holding the column, e.g. 'orders'
        column: The column, e.g. 'buyer_id'
        target_table: The table it references, e.g. 'customers'
        target_column: The referenced column; by default the target's
            one-column primary key, or its id
        schema_name: The tables' schema; needed only if two schemas hold them

    Returns:
        Whether it was linked, the verdict and the counts behind it
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "confirm_join",
            await _h_validation.confirm_join(
                ctx,
                table,
                column,
                target_table,
                services=_services(),
                target_column=target_column,
                schema_name=schema_name,
            ),
        )


@mcp.tool(annotations=_DESTRUCTIVE)
@_connection_aware()
async def load_my_ontology(
    ctx: Context,
    import_folder: _FolderPath = "./import",
    auto_persist: bool = True,
    graph_uri: _Uri | None = None,
    ontology_content: _DocBody | None = None,
    file_name: _SafeName | None = None,
) -> dict[str, Any]:
    """Load an ontology in Turtle (.ttl) format.

    Accepts either inline content (e.g. when the user drops a .ttl file into the
    chat) or reads the newest .ttl file from the import folder.

    It replaces the active ontology for query validation (OBQC) and, for this
    session, adds its relationships to join discovery -- but only if it maps to
    the database with oba: annotations (namespace https://ralforion.com/ns/oba#):
    classes with oba:tableName, data properties with oba:columnName and
    oba:tableName, and for joins object properties with oba:foreignKeyColumn,
    oba:referencedTable and oba:referencedColumn. Otherwise it is loaded for
    SPARQL only; check "activated" and "oba_requirements" in the result.

    Args:
        import_folder: Path to the folder containing .ttl files (used when ontology_content is not provided)
        auto_persist: If True (default), store in Oxigraph RDF database
        graph_uri: Optional custom graph URI for RDF storage
        ontology_content: Optional TTL content passed directly (e.g. from a file dropped into chat)
        file_name: Optional original file name when providing ontology_content

    Returns:
        Dictionary with ontology information and status
    """
    async with _writer_lock(ctx):
        return _with_next_steps(
            ctx,
            "load_my_ontology",
            await _h_ontology.load_my_ontology(
                ctx,
                import_folder,
                auto_persist,
                graph_uri,
                ontology_content=ontology_content,
                file_name=file_name,
                services=_services(),
            ),
        )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def download_artifact(
    ctx: Context,
    artifact_type: Literal["ontology", "r2rml"],
    schema_name: _Identifier | None = None,
    source: Literal["rdf", "file"] = "rdf",
) -> dict[str, Any]:
    """Download a generated artifact as TTL file.

    Args:
        artifact_type: Type of artifact to download ("ontology" or "r2rml")
        schema_name: Name of the schema
        source: Where to get the artifact from ("rdf" or "file"), only applies to ontology

    Returns:
        Dictionary with artifact content and file info
    """
    if artifact_type == "ontology":
        return await _h_ontology.download_ontology(
            ctx,
            schema_name,
            source,
            services=_services(),
        )
    elif artifact_type == "r2rml":
        return await _h_ontology.download_r2rml(ctx, schema_name, services=_services())
    else:
        return create_error_response(  # type: ignore[unreachable]
            f"Invalid artifact_type: {artifact_type}. Must be 'ontology' or 'r2rml'.",
            "parameter_error",
        )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def sample_table_data(
    ctx: Context,
    table_name: _Identifier,
    schema_name: _Identifier | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Sample data from a specific table for analysis.

    REQUIRES: connect_database must be called first.

    Args:
        table_name: Name of the table to sample
        schema_name: Schema containing the table (optional)
        limit: Maximum number of rows to return (default: 10, max: 100)
    """
    return await _h_schema.sample_table_data(
        ctx,
        table_name,
        schema_name,
        limit,
        services=_services(),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def execute_sql_query(
    ctx: Context,
    sql_query: _QueryBody,
    limit: int = 1000,
    checklist_completed: bool = False,
    query_intent: _ShortText | None = None,
    allow_fan_out: bool = False,
) -> dict[str, Any] | InputRequiredResult:
    """Execute SQL query with built-in syntax validation, security checks, OBQC
    validation, and fan-trap protection.

    PREFER SEMANTIC LAYER: If the OrionBelt Semantic Layer MCP server is available,
    create an OBML model and use execute_query/compile_query instead of raw SQL.
    Only use this tool when no semantic model is loaded or the user explicitly asks
    for raw SQL.

    Automatically validates SQL syntax and security before execution. If an ontology
    is loaded, OBQC checks (fan-trap detection, semantic validation) run too — errors
    block execution, warnings are included in the result.

    Aggregating across a 1:many join returns a silently inflated number, so a
    provable fan-trap blocks execution rather than answering wrongly. Fix it by
    pre-aggregating in a CTE or using the UNION ALL Composite Fact Layer; pass
    allow_fan_out=True only to run it anyway.

    Every response carries `obqc_fan_trap`: {evaluated, detected, blocking,
    findings}. Read `evaluated` first -- false means the rules never ran (no
    ontology loaded, or the request failed before validation), which is "unknown",
    not "clean". `blocking` says whether the verdict actually stopped this query.
    Not every finding blocks: a `conditional_row_count` (SUM(CASE WHEN ... THEN 1
    END) over a join that repeats what it counts) is reported as a warning,
    because the same shape is a correct star-join idiom, and so is a
    `distinct_measure_across_fan_out` (SUM or AVG of DISTINCT values across
    such a join: DISTINCT drops equal values, not repeated rows), and a
    `row_count_across_fan_out` (COUNT(*) over the rows such a join repeats,
    which counts the joined rows). A finding may carry
    `example`: a sketch of the query to write instead -- one leg per fact
    combined by UNION ALL, or an EXISTS semi-join -- with the query's tables
    and join columns and `<...>` placeholders. Adapt it to the question; it
    is not SQL and does not run as it stands.

    A result with rows carries `result_id`; the server keeps the rows for this
    session, so to chart them pass generate_chart(result_id=...) rather than
    copying `data`.

    REQUIRES: connect_database must be called first.

    Args:
        sql_query: SQL SELECT statement (fully qualified identifiers required)
        limit: Maximum rows to return (default: 1000, max: 5,000)
        checklist_completed: Confirmation that pre-execution checklist is complete
        query_intent: Optional natural language description of query intent
        allow_fan_out: Execute even when OBQC finds a fan-trap. Aggregates read
            across a 1:many join are inflated, so only set this when the
            multiplied rows are what you want (or you have verified the join is
            1:1 in practice). Where the client supports it the user is asked to
            confirm; if they decline, restructure the query instead of retrying. The finding is still reported, as a warning
            instead of a blocking error, and `obqc_fan_trap` names the tables.
    """
    return _with_next_steps(
        ctx,
        "execute_sql_query",
        await _h_query.execute_sql_query(
            ctx,
            sql_query,
            limit,
            checklist_completed,
            query_intent,
            services=_services(),
            allow_fan_out=allow_fan_out,
        ),
    )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def generate_chart(
    ctx: Context,
    chart_type: Literal["bar", "line", "scatter", "heatmap"],
    x_column: _Identifier,
    result_id: _ResultId | None = None,
    data_source: (
        list[dict[str, Any]] | Annotated[str, Field(max_length=5000000)] | None
    ) = None,
    y_column: _Identifier | list[_Identifier] | None = None,
    color_column: _Identifier | None = None,
    title: _ShortText | None = None,
    chart_style: Literal["grouped", "stacked"] = "grouped",
    sort_by: _Identifier | None = None,
    sort_order: Literal["ascending", "descending"] | None = None,
    output_format: Literal["interactive", "image"] = "interactive",
) -> str | list[str | Image]:
    """Generate a chart from query results. Returns a ui:// MCP Apps widget for interactive use.

    Pass the `result_id` execute_sql_query returned: the server reads those
    rows itself, so do not copy them into the call. Pass `data_source` only
    for rows that came from somewhere else. One of the two is required.

    Args:
        chart_type: 'bar', 'line', 'scatter', or 'heatmap'
        x_column: Column name for X-axis
        result_id: The result_id of an execute_sql_query result in this session, e.g. 'qr_3fa91c0e'
        data_source: Rows to chart instead, as a JSON array of objects, e.g. [{"name": "A", "value": 10}, ...] — pass as array, not string
        y_column: Column name(s) for Y-axis — a string, or a list for multi-series bar/line charts
        color_column: Optional column for grouping/coloring (heatmap: numeric value column for color intensity)
        title: Chart title (auto-generated if omitted)
        chart_style: 'grouped' or 'stacked' — bar charts only
        sort_by: Column to sort by (auto-sorted per chart type if omitted)
        sort_order: 'ascending' or 'descending'
        output_format: "interactive" (default, responsive MCP Apps widget) or "image" (saves PNG file)
    """
    # The handler returns str (interactive widget URI) or a list of text and
    # image content for output_format="image". Declaring the union makes
    # FastMCP publish no output schema, so the image mode is not rejected for
    # lacking structured content.
    return await _h_chart.generate_chart(
        ctx,
        data_source,
        chart_type,
        x_column,
        y_column,
        color_column,
        title,
        chart_style,
        sort_by,
        sort_order,
        output_format,
        services=_services(),
        result_id=result_id,
    )


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT)
@_connection_aware()
async def cleanup_workspace(
    ctx: Context,
) -> str | dict[str, Any] | InputRequiredResult:
    """Delete all workspace files for the current database connection and clear session state.

    Removes schema JSON, ontology TTL, R2RML mappings, GraphRAG data, ChromaDB vectors,
    Oxigraph RDF store, semantic models, and metadata for this connection.
    The database connection itself remains active.

    A client that supports elicitation is asked to confirm first; if the user
    declines, nothing is deleted. Other clients are not asked.

    Use this to start fresh or free disk space. Requires an active connection.

    Returns:
        Summary of what was removed, or that the cleanup was cancelled
    """
    # Asked outside the writer lock: the answer may take a person a while.
    approval = await _h_workspace.confirm_cleanup(ctx, services=_services())
    if approval.response is not None:
        return approval.response
    # Waiting for the lock can take as long as another writer needs, and a
    # connect_database can land in that window, so the connection the approval
    # was given for is carried across it and checked again on the other side.
    async with _writer_lock(ctx):
        stale = await _h_workspace.approval_still_valid(
            ctx, _services(), approval.connection_id
        )
        if stale is not None:
            return stale
        return await _h_workspace.cleanup_workspace(
            ctx,
            services=_services(),
            approved_connection_id=approval.connection_id,
        )


@mcp.tool(annotations=_DESTRUCTIVE)
@_connection_aware()
async def cleanup_old_versions(
    ctx: Context,
    schema_name: _Identifier | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Prune old ontology and GraphRAG versions for a schema per the retention policy.

    Unlike cleanup_workspace(), which removes everything for the connection, this
    deletes only archived versions that have aged past the retention policy —
    the current generation and recent history are kept. Also returns the schema's
    remaining version history.

    Retention is controlled by GRAPHRAG_KEEP_VERSIONS, GRAPHRAG_MAX_AGE_DAYS,
    ONTOLOGY_KEEP_VERSIONS and ONTOLOGY_MAX_AGE_DAYS.

    Args:
        schema_name: Schema whose history to prune (last analyzed schema if omitted)
        dry_run: Report what would be deleted without deleting it (default True)
    """
    async with _writer_lock(ctx):
        return await _h_workspace.cleanup_old_versions(
            ctx,
            schema_name,
            dry_run,
            services=_services(),
        )


@mcp.tool(annotations=_DESTRUCTIVE)
@_connection_aware()
async def save_semantic_model(
    ctx: Context,
    model_yaml: _DocBody,
    model_name: _SafeName,
    schema_name: _Identifier | None = None,
) -> dict[str, Any]:
    """Save a semantic model (e.g., OBML YAML) to the workspace for reuse across sessions.

    Stores the model definition so it can be retrieved in future sessions via
    get_semantic_model() and loaded into a Semantic Layer if available.

    Args:
        model_yaml: The model definition in YAML format
        model_name: Name to identify this model (e.g., "sales_analytics")
        schema_name: Database schema this model is based on (auto-detected if omitted)
    """
    return await _h_workspace.save_semantic_model(
        ctx,
        model_yaml,
        model_name,
        schema_name,
        services=_services(),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def get_semantic_model(
    ctx: Context,
    model_name: _SafeName,
) -> dict[str, Any]:
    """Retrieve a stored semantic model YAML by name.

    Use this to get a previously saved model definition, e.g., to pass it
    to a Semantic Layer's load_model() tool.

    Args:
        model_name: Name of the model to retrieve
    """
    return await _h_workspace.get_semantic_model(
        ctx,
        model_name,
        services=_services(),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def list_semantic_models(ctx: Context) -> dict[str, Any]:
    """List all stored semantic models for the current database connection.

    Returns:
        List of available models with names, schemas, and save dates
    """
    return await _h_workspace.list_semantic_models(
        ctx,
        services=_services(),
    )


# --- GraphRAG Tools ---


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def graphrag_search(
    ctx: Context,
    query: _QueryText | None = None,
    top_k: int = 5,
    element_type: (
        Literal["table", "column", "relationship", "semantic_context", "view"] | None
    ) = None,
    overview: bool = False,
) -> dict[str, Any]:
    """Search schema using natural language via GraphRAG, or get a schema overview.

    GraphRAG is auto-initialized by discover_schema. Pass overview=True to get
    schema statistics and community clustering instead of search results.

    Matching is semantic, but it can only match what the schema says about
    itself. If a concept lives in business vocabulary the column names do not
    use ("profit", "churn"), index it first with add_semantic_context.

    Database views are indexed too, and are often the best answer to a
    business-vocabulary question: a view body is analyst-authored SQL naming
    the measures and joins someone already validated. A "view" hit carries its
    definition in the metadata, so the SQL can be read or reused directly.
    Views are searchable but are NOT in the ontology, so querying one still
    has to be judged on its own.

    Args:
        query: Natural language search query (required unless overview=True)
        top_k: Number of results to return
        element_type: Filter by type ("table", "column", "relationship",
            "semantic_context", "view", or None)
        overview: If True, return schema statistics and communities instead of search

    Returns:
        Dictionary with search results or schema overview
    """
    if overview:
        return await _h_graphrag.graphrag_overview(ctx, services=_services())
    if not query:
        return create_error_response(
            "query parameter is required when overview=False",
            "parameter_error",
        )
    return await _h_graphrag.graphrag_search(
        ctx,
        query,
        top_k,
        element_type,
        services=_services(),
    )


@mcp.tool(annotations=_DESTRUCTIVE)
@_connection_aware()
async def add_semantic_context(
    ctx: Context,
    target: _Identifier,
    context: _QueryText,
) -> dict[str, Any]:
    """Teach GraphRAG what a table or column means in business terms.

    Schema search can only match vocabulary the schema itself contains, which
    is usually abbreviations - salesamount, unitcost, returnquantity. Questions
    about "profit", "margin" or "churn" therefore find nothing, because no
    column name carries those words. Use this to supply the missing vocabulary
    so later graphrag_search calls can reach the right elements.

    Write what an analyst would need to know: what the element measures, the
    words users would search for it with, and any formula worth surfacing.

    The context is added to the semantic index as a separate element. It does
    NOT modify the schema, the ontology, or the RDF store, so rerunning
    discover_schema cannot overwrite it - but it is discarded if the index is
    rebuilt (for example after changing GRAPHRAG_EMBEDDING_MODEL). Treat it as
    session enrichment, not durable knowledge; use add_rdf_knowledge for facts
    that must persist.

    Calling this again for the same target REPLACES the previous context, so
    it can be revised freely.

    Check the returned "searchable" flag. Under the offline "tfidf" embedding
    backend the context is stored but cannot be matched, and the response
    carries a "warning" explaining why - do not report the concept as findable
    in that case.

    REQUIRES: discover_schema must have been called first.

    Args:
        target: Element the context describes, as "table" or "table.column".
        context: Business meaning in natural language, including the terms
            users would search with. Example for sales.salesamount:
            "Revenue per line item. Profit margin is salesamount minus
            unitcost. Used for profitability and margin analysis."

    Returns:
        Dictionary with the indexed element id, target, character count,
        whether it replaced existing context, and whether it is searchable
    """
    return await _h_graphrag.graphrag_add_semantic_context(
        ctx,
        target,
        context,
        services=_services(),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def graphrag_query_context(
    ctx: Context,
    query: _QueryText,
    max_tables: int = 5,
    max_columns: int = 20,
) -> dict[str, Any]:
    """Get optimized context for SQL query generation using GraphRAG.

    Args:
        query: Natural language description of what you want to query
        max_tables: Maximum tables to include in context
        max_columns: Maximum columns to include in context

    Returns:
        Optimized context with relevant tables, columns, relationships
    """
    return _with_next_steps(
        ctx,
        "graphrag_query_context",
        await _h_graphrag.graphrag_query_context(
            ctx,
            query,
            max_tables,
            max_columns,
            services=_services(),
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def graphrag_find_join_path(
    ctx: Context,
    from_table: _Identifier,
    to_table: _Identifier,
    max_hops: int = 3,
) -> dict[str, Any]:
    """Find join path between two tables using GraphRAG graph traversal.

    Args:
        from_table: Source table name
        to_table: Target table name
        max_hops: Maximum number of joins allowed

    Returns:
        Dictionary with join path specifications
    """
    return _with_next_steps(
        ctx,
        "graphrag_find_join_path",
        await _h_graphrag.graphrag_find_join_path(
            ctx,
            from_table,
            to_table,
            max_hops,
            services=_services(),
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def reachable_from(
    ctx: Context,
    table: _Identifier,
    max_hops: int | None = None,
) -> dict[str, Any]:
    """List the dimension-capable tables for a query anchored on a table.

    Follows foreign keys in the many-to-one (finer grain -> coarser grain)
    direction: the returned tables can be joined from `table` without row
    multiplication (each join is functional), so their columns are safe to use
    as dimensions (GROUP BY / filter). This is the directed reachability the
    bidirectional `graphrag_find_join_path` cannot express. Pair with
    `measurable_from` for the measure side.

    Args:
        table: Anchor table name (the query grain)
        max_hops: Maximum FK hops to follow (None = full closure)

    Returns:
        Dictionary with reachable (dimension-capable) tables and per-hop breakdown
    """
    return _with_next_steps(
        ctx,
        "reachable_from",
        await _h_graphrag.reachable_from(
            ctx,
            table,
            max_hops,
            services=_services(),
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def measurable_from(
    ctx: Context,
    table: _Identifier,
    max_hops: int | None = None,
) -> dict[str, Any]:
    """List the measure-capable tables for a query anchored on a table.

    Follows foreign keys in the one-to-many (toward finer grain) direction: the
    returned tables fan out `table`, so their values can only be aggregated into
    measures (SUM/COUNT/...) and must NOT be used as dimensions at this grain
    (doing so is a fan-trap). The inverse of `reachable_from`.

    Args:
        table: Anchor table name (the query grain)
        max_hops: Maximum FK hops to follow (None = full closure)

    Returns:
        Dictionary with measure-capable tables and per-hop breakdown
    """
    return _with_next_steps(
        ctx,
        "measurable_from",
        await _h_graphrag.measurable_from(
            ctx,
            table,
            max_hops,
            services=_services(),
        ),
    )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def plan_composite_query(
    ctx: Context,
    facts: list[_Identifier],
    dimensions: list[_Identifier] | None = None,
) -> dict[str, Any]:
    """Advise a Composite Fact Layer (CFL) decomposition for a multi-fact query.

    Given the fact (measure-source) tables a query needs, determines whether
    they are independent grains (disjoint siblings) requiring a UNION ALL
    composite, and returns the leg structure: per-leg dimensions, the conformed
    (shared) dimensions that become GROUP BY keys in every leg, and each leg's
    NULL-pad set. Use this before writing cross-fact SQL to avoid fan-traps.

    Advisory only: OBA does not compile SQL. When OrionBelt Semantic Layer is
    connected, defer the actual CFL compilation to it.

    Args:
        facts: The fact (measure-source) tables the query aggregates
        dimensions: Optional explicit dimension tables to project (default: all
            tables reachable from the facts)

    Returns:
        Dictionary with cfl_required flag, leg roots, conformed dimensions, and
        per-leg dimension/NULL-pad decomposition
    """
    return _with_next_steps(
        ctx,
        "plan_composite_query",
        await _h_graphrag.plan_composite_query(
            ctx,
            facts,
            dimensions,
            services=_services(),
        ),
    )


# --- Oxigraph RDF Store & SPARQL Tools ---


@mcp.tool(annotations=_DESTRUCTIVE_IDEMPOTENT)
@_connection_aware()
async def store_ontology_in_rdf(
    ctx: Context,
    schema_name: _Identifier | None = None,
    graph_uri: _Uri | None = None,
) -> str | dict[str, Any]:
    """Store current session ontology in persistent RDF store with SPARQL access.

    Args:
        schema_name: Schema name (uses last analyzed if not specified)
        graph_uri: Named graph URI (auto-generated if not specified)

    Returns:
        Status message with triple count
    """
    # It writes the connection's RDF store and workspace metadata, so it takes
    # the same locks as every other tool that does.
    async with _writer_lock(ctx):
        return await _h_rdf.store_ontology_in_rdf(
            ctx,
            schema_name,
            graph_uri,
            services=_services(),
        )


@mcp.tool(annotations=_READ_ONLY)
@_connection_aware()
async def query_sparql(
    ctx: Context,
    sparql_query: _QueryBody,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Execute a SPARQL query against the RDF ontology store. Use this to explore
    schema relationships, classes, properties, and semantic metadata loaded via
    generate_ontology or load_my_ontology. Requires an ontology to be loaded first.

    Supports SELECT, ASK, and CONSTRUCT query types (auto-detected from query string).
    Prefixes rdf, rdfs, owl, xsd and oba (https://ralforion.com/ns/oba#) are
    predeclared; a PREFIX in the query overrides them.

    Named graphs: each loaded schema lives in its own named graph, and the store
    is accumulative across schemas. Unwrapped patterns are matched against the
    union of every named graph, so a plain "?s ?p ?o" sees all loaded schemas.
    To scope results to one schema, either bind the graph:
        SELECT ?g (COUNT(*) AS ?n) WHERE { GRAPH ?g { ?s ?p ?o } } GROUP BY ?g
    or select the dataset explicitly, which suppresses the union and restricts
    the query to exactly the graphs it names:
        SELECT ?s FROM <http://example.com/schema/public> WHERE { ?s ?p ?o }

    Args:
        sparql_query: A complete SPARQL query string (SELECT, ASK, or CONSTRUCT).
            Example: "SELECT ?s ?p ?o WHERE { ?s ?p ?o } LIMIT 10"
        timeout_seconds: Best-effort SELECT timeout in seconds. Unblocks the
            caller after the timeout; the underlying query may keep running in
            the background (pyoxigraph has no native query cancellation).

    Returns:
        Query results (bindings for SELECT, boolean for ASK, Turtle string for CONSTRUCT)
    """
    return await _h_rdf.query_sparql(
        ctx,
        sparql_query,
        timeout_seconds,
        services=_services(),
    )


@mcp.tool(annotations=_WRITES)
@_connection_aware()
async def add_rdf_knowledge(
    ctx: Context,
    subject: _Uri,
    predicate: _Uri,
    object: Annotated[str, Field(max_length=8192)],
    metadata: dict[str, Any] | None = None,
) -> str | dict[str, Any]:
    """Add custom knowledge/metadata to the RDF store.

    Args:
        subject: Subject URI
        predicate: Predicate URI
        object: Object value (literal or URI)
        metadata: Optional metadata dict

    Returns:
        Confirmation message
    """
    return await _h_rdf.add_rdf_knowledge(
        ctx,
        subject,
        predicate,
        object,
        metadata,
        services=_services(),
    )


# --- Cleanup on shutdown ---


def cleanup_server() -> None:
    """Clean up server resources."""
    _server_state.cleanup()


def get_registered_tool_names() -> list[str]:
    """Return the sorted names of every tool registered on the MCP server.

    This is the single source of truth for tool counts in the startup banner
    and docs, so those numbers cannot drift from the actual registrations.
    """
    import asyncio

    tools = asyncio.run(mcp.list_tools())
    return sorted(tool.name for tool in tools)
