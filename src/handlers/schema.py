# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Schema analysis, table details, and cache management handler implementations."""

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from fastmcp import Context

from ..async_utils import run_db
from ..bridge_tables import find_bridges, listed_bridges
from ..graphrag.identity import qualified
from ..graphrag.near_copies import NEAR_COPIES_NOTE, CopyIndex, listed
from ..handler_context import HandlerContext
from ..lifecycle.artifacts import artifact_family_lock, prune_superseded_artifacts
from ..lifecycle.metadata import (
    get_active_version_number,
    open_schema_version,
    update_workspace_section,
)
from ..paths import OUTPUT_DIR, ensure_output_dir, get_connection_dir
from ..personal_data import tagged as tagged_personal_data
from ..r2rml_generator import R2RMLGenerator
from ..table_families import TABLE_FAMILIES_NOTE, find_families
from ..utils import notify_client, utc_now, write_json_file, write_text_file
from .connection_scope import (
    connection_changed_response,
    pin_connection,
    still_connected,
)
from .graphrag import _Pinned

logger = logging.getLogger(__name__)


async def _open_schema_version(
    session: Any, schema_name: str | None, tables: list[Any]
) -> int | None:
    """Record a new version for a schema that was just discovered.

    Never fatal: version history is bookkeeping alongside the discovery, and a
    metadata failure must not cost the caller the schema they asked for.

    Args:
        session: Session data holding the connection fingerprint.
        schema_name: Schema that was discovered.
        tables: The discovered table objects.

    Returns:
        The version number opened, or None if it could not be recorded. Pass it
        to the background producers so their output lands on the generation they
        were started for, not on whichever is active when they finish.
    """
    if not session.connection_id or not tables:
        return None
    try:
        version = await open_schema_version(
            connection_id=session.connection_id,
            output_dir=OUTPUT_DIR,
            schema_name=schema_name or "default",
            tables=tables,
        )
        logger.debug(
            f"Opened version {version} for schema '{schema_name or 'default'}'"
        )
        return version
    except Exception as e:
        logger.warning(f"Failed to record schema version: {e}")
        return None


async def _active_schema_version(session: Any, schema_name: str) -> int | None:
    """The schema's current version number, or None if it has no history.

    Args:
        session: Session data holding the connection fingerprint.
        schema_name: Schema to look up.

    Returns:
        The active version number, if any.
    """
    if not session.connection_id:
        return None
    try:
        return await get_active_version_number(
            session.connection_id, OUTPUT_DIR, schema_name
        )
    except Exception as e:
        logger.warning(f"Failed to read active schema version: {e}")
        return None


async def reset_cache(
    ctx: Context,
    cache_type: str | None,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Reset cached schema and/or ontology data to force re-analysis.

    Args:
        ctx: FastMCP context
        cache_type: Type of cache to reset ("schema", "ontology", "all", or None)
        get_session_data: Function to get session data
    """
    session = services.get_session_data(ctx)
    cleared = []

    cache_type_lower = (cache_type or "all").lower()

    if cache_type_lower in ("schema", "all"):
        # Clear current schema's cache only
        current = session.current_schema
        session.clear_schema_cache(current)
        session.schema_file = None
        session.r2rml_file = None
        cleared.append("schema")

        # And the database metadata behind it. The manager holds table and view
        # lists for five minutes, so resetting only the session's copy left the
        # next discovery reading the same stale list this call exists to drop.
        if session.db_manager is not None:
            dropped = session.db_manager.clear_metadata_cache()
            if dropped:
                cleared.append(f"database metadata ({dropped} entries)")

    if cache_type_lower in ("ontology", "all"):
        session.ontology_file = None
        session.loaded_ontology = None
        session.ontology_graph_uri = None
        session.obqc_validator = None
        cleared.append("ontology")

    await notify_client(ctx, f"Cache cleared: {', '.join(cleared)}")

    return {
        "status": "success",
        "cleared_caches": cleared,
        "message": f"Cleared {', '.join(cleared)} cache(s). You can now re-run discover_schema and/or generate_ontology.",
        "next_steps": {
            "schema": "Call discover_schema() to re-analyze database schema",
            "ontology": "Call generate_ontology() to regenerate ontology",
        },
    }


def _column_entry(
    col: Any, personal: str | None = None, stored: bool = False
) -> dict[str, Any]:
    """A column as discover_schema and get_table_details report it.

    *personal* is the kind of personal data its name says it holds. *stored*
    for the schema file a workspace is restored from, which says whether
    SELECT * returns every column: restored without it, that is not known.
    """
    entry: dict[str, Any] = {
        "name": col.name,
        "data_type": col.data_type,
        "is_nullable": col.is_nullable,
        "is_primary_key": col.is_primary_key,
        "is_foreign_key": col.is_foreign_key,
        "foreign_key_table": col.foreign_key_table,
        "foreign_key_column": col.foreign_key_column,
        "comment": col.comment,
    }
    # How the column writes dates it stores as text or numbers, when sampling
    # found one: a query must compare against that form ("20150601").
    if getattr(col, "date_format", None):
        entry["date_format"] = col.date_format
    # Whether SELECT * returns it (MySQL's INVISIBLE and ClickHouse's
    # MATERIALIZED columns it does not); reported only where it does not, or
    # that is not known.
    in_star = getattr(col, "in_star", True)
    if stored or in_star is not True:
        entry["in_star"] = in_star
    if personal:
        entry["personal_data"] = personal
    return entry


def _personal_columns(table: Any) -> dict[str, str]:
    """*table*'s columns whose names say they hold personal data, by kind."""
    return tagged_personal_data(
        table.name, [(col.name, col.data_type) for col in table.columns]
    )


def _columns(table: Any, stored: bool = False) -> list[dict[str, Any]]:
    """*table*'s columns as discover_schema and get_table_details report them.

    *stored* for the schema file (:func:`_column_entry`).
    """
    personal = _personal_columns(table)
    return [_column_entry(col, personal.get(col.name), stored) for col in table.columns]


#: Tables whose personal data a discover_schema response lists; the rest are
#: counted.
MAX_LISTED_PERSONAL_TABLES = 25

PERSONAL_DATA_NOTE = (
    "Columns whose names say they hold personal data, by kind. Return them "
    "only when the question needs them: execute_sql_query warns when a "
    "result includes one, and COUNT(DISTINCT ...) counts people without "
    "returning their data."
)


def _personal_data_section(tables: list[Any]) -> dict[str, Any]:
    """The personal data among *tables*, for discover_schema; empty if none."""
    found = {}
    for table in tables:
        personal = _personal_columns(table)
        if personal:
            found[table.name] = personal
    if not found:
        return {}
    names = list(found)
    section: dict[str, Any] = {
        "personal_data": {
            name: found[name] for name in names[:MAX_LISTED_PERSONAL_TABLES]
        },
        "personal_data_note": PERSONAL_DATA_NOTE,
    }
    if len(names) > MAX_LISTED_PERSONAL_TABLES:
        section["more_personal_data_tables"] = len(names) - MAX_LISTED_PERSONAL_TABLES
    return section


async def _bridge_tables(tables: list[Any]) -> dict[str, Any]:
    """The bridge tables among *tables*, by declared keys; never fails discovery."""
    try:
        return await asyncio.to_thread(lambda: listed_bridges(find_bridges(tables)))
    except Exception as e:
        logger.warning(f"Bridge-table detection skipped: {e}")
        return {}


async def _personal_data(tables: list[Any]) -> dict[str, Any]:
    """:func:`_personal_data_section` in a worker; never fails discovery."""
    try:
        return await asyncio.to_thread(_personal_data_section, tables)
    except Exception as e:
        logger.warning(f"Personal-data tagging skipped: {e}")
        return {}


#: Set to false to skip sampling date-like columns during discovery.
INFER_DATE_FORMATS_VARIABLE = "OBA_INFER_DATE_FORMATS"


async def _infer_date_formats(
    db_manager: Any, tables: list[Any], schema_name: str | None
) -> None:
    """Record how date-like text and integer columns write their dates.

    One small sample per table that has such a column (see
    DatabaseManager.infer_date_formats). Never fails discovery.
    """
    if os.getenv(INFER_DATE_FORMATS_VARIABLE, "true").strip().lower() != "true":
        return
    try:
        found = await run_db(db_manager.infer_date_formats, tables, schema_name)
    except Exception as e:
        logger.warning(f"Date-format inference skipped: {e}")
        return
    if found:
        logger.info(f"Inferred the date format of {found} column(s)")


#: Near-copy pairs a discover_schema response lists at most.
MAX_NEAR_COPY_PAIRS = 25


def _catalog(session: Any, tables: list[Any]) -> dict[str, Any]:
    """Every table discovered on the connection, by identity, with *tables*.

    *tables* win over a cached table of the same identity: they are what the
    call at hand just read.
    """
    catalog = {qualified(t.schema, t.name): t for t in session.get_all_cached_tables()}
    catalog.update({qualified(t.schema, t.name): t for t in tables})
    return catalog


def _copy_index(catalog: dict[str, Any]) -> CopyIndex:
    return CopyIndex({k: [c.name for c in t.columns] for k, t in catalog.items()})


def _near_copy_pairs(catalog: dict[str, Any], tables: list[Any]) -> dict[str, Any]:
    """The near-copy pairs with a table in *tables*, for discover_schema.

    Compared with every table discovered on the connection, so a copy in
    another schema (staging beside production) is found too. Empty when
    there are none.
    """
    pairs = _copy_index(catalog).pairs(
        (qualified(t.schema, t.name) for t in tables), limit=MAX_NEAR_COPY_PAIRS
    )
    if not pairs.total:
        return {}
    entries = []
    for identity, copy in pairs.closest:
        entry: dict[str, Any] = {
            "tables": [identity, copy.table],
            "shared_columns": copy.shared,
            "own_columns": {
                identity: listed(copy.only_here),
                copy.table: listed(copy.only_there),
            },
        }
        counts = {
            name: catalog[name].row_count
            for name in (identity, copy.table)
            if catalog[name].row_count is not None
        }
        if counts:
            entry["row_counts"] = counts
        entries.append(entry)
    section: dict[str, Any] = {
        "near_copies": entries,
        "near_copies_note": NEAR_COPIES_NOTE,
    }
    if pairs.total > len(pairs.closest):
        section["near_copies_omitted"] = pairs.total - len(pairs.closest)
    return section


#: Families a discover_schema response lists per group; the rest are counted.
MAX_LISTED_FAMILIES = 10


def _family_groups(tables: list[Any]) -> dict[str, Any]:
    """The table families among *tables*, for discover_schema; empty if none.

    A multi-tenant schema is a family per tenant: the first few are listed,
    the rest counted.
    """
    groups = find_families(tables)
    if not groups:
        return {}
    entries = []
    for group in groups:
        families = list(group.families.items())
        entry: dict[str, Any] = {
            "schema": group.schema,
            "families": {
                prefix: listed(names)
                for prefix, names in families[:MAX_LISTED_FAMILIES]
            },
            "copied_tables": listed(group.copied),
        }
        if len(families) > MAX_LISTED_FAMILIES:
            entry["more_families"] = len(families) - MAX_LISTED_FAMILIES
        entries.append(entry)
    return {"table_families": entries, "table_families_note": TABLE_FAMILIES_NOTE}


async def _table_families(tables: list[Any]) -> dict[str, Any]:
    """:func:`_family_groups` in a worker; never fails discovery."""
    try:
        return await asyncio.to_thread(_family_groups, tables)
    except Exception as e:
        logger.warning(f"Table-family detection skipped: {e}")
        return {}


async def _near_copies(session: Any, tables: list[Any]) -> dict[str, Any]:
    """:func:`_near_copy_pairs` in a worker; never fails discovery."""
    try:
        return await asyncio.to_thread(
            _near_copy_pairs, _catalog(session, tables), tables
        )
    except Exception as e:
        logger.warning(f"Near-copy detection skipped: {e}")
        return {}


def _near_copies_of(catalog: dict[str, Any], table: Any) -> list[dict[str, Any]]:
    """*table*'s near-copies among the tables of *catalog*."""
    found = []
    for copy in _copy_index(catalog).of(qualified(table.schema, table.name)):
        entry: dict[str, Any] = {
            "table": copy.table,
            "shared_columns": copy.shared,
            "only_here": listed(copy.only_here),
            "only_there": listed(copy.only_there),
        }
        if catalog[copy.table].row_count is not None:
            entry["row_count"] = catalog[copy.table].row_count
        found.append(entry)
    return found


async def _with_near_copies(entry: dict[str, Any], session: Any, table: Any) -> None:
    """Add *table*'s near-copies, and what they are, to a table's details."""
    try:
        # The catalog is read here, the matching done in a worker: the cache is
        # shared with other sessions' discoveries.
        catalog = _catalog(session, [table])
        near = await asyncio.to_thread(_near_copies_of, catalog, table)
    except Exception as e:
        logger.warning(f"Near-copy lookup for {table.name} skipped: {e}")
        return
    if near:
        entry["near_copies"] = near
        entry["near_copies_note"] = NEAR_COPIES_NOTE


async def discover_schema(
    ctx: Context,
    schema_name: str | None,
    lightweight: bool,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Analyze database schema and return table metadata with relationships.

    Args:
        ctx: FastMCP context
        schema_name: Schema to analyze
        lightweight: If True, return minimal data
        get_session_data: Function to get session data
        get_session_db_manager: Function to get session db manager
        get_session_safe_filename: Function to generate safe filenames
        _auto_initialize_graphrag_background: Background init function
    """
    # Log function entry to verify code is being called
    logger.debug(
        f"discover_schema() called - schema: '{schema_name}', lightweight: {lightweight}"
    )

    session = services.get_session_data(ctx)
    if not schema_name:
        # The connection's working schema, under its real name: results are
        # qualified with it, which "default" or an empty name never allowed.
        working = getattr(session, "working_schema", None)
        if isinstance(working, str) and working:
            schema_name = working
    effective_schema = schema_name or ""

    # Set current schema so per-schema state (ontology, GraphRAG) is isolated
    session.set_current_schema(effective_schema or "default")

    # Every path below that finds tables for this schema -- freshly analysed or
    # already cached, by this session or another on the same database -- makes
    # it this session's default target. cache_schema_analysis does it for the
    # fresh path; the cached ones say so here, or a client would keep the
    # schema it discovered before this call.
    # Early exit: workspace already fully restored — nothing to do
    if session.ontology_enriched and session.get_cached_schema(effective_schema):
        session.mark_schema_analyzed(effective_schema or "")
        await notify_client(
            ctx, "Schema already discovered and ontology enriched — skipping."
        )
        return {
            "schema": effective_schema or "default",
            "status": "already_complete",
            "message": (
                "Schema is already discovered and the ontology is enriched. "
                "Nothing to do. Use execute_sql_query() to query data, "
                "query_sparql() for semantic queries, or graphrag_search() "
                "for schema navigation."
            ),
        }

    cached_tables = session.get_cached_schema(effective_schema)

    logger.debug(
        f"Cache check result - cached_tables: {bool(cached_tables)} (count: {len(cached_tables) if cached_tables else 0})"
    )

    if cached_tables:
        session.mark_schema_analyzed(effective_schema or "")
        ontology_also_cached = session.ontology_file is not None

        # Auto-initialize GraphRAG even for cached results (if not already initialized)
        auto_graphrag = os.getenv("AUTO_GRAPHRAG", "true").lower()

        # Debug logging to diagnose auto-init issues
        logger.debug("GraphRAG auto-init check (CACHED path):")
        logger.debug(f"  AUTO_GRAPHRAG env: '{auto_graphrag}'")
        logger.debug(
            f"  cached_tables exists: {bool(cached_tables)} (count: {len(cached_tables) if cached_tables else 0})"
        )
        logger.info(f"  session.graphrag_initialized: {session.graphrag_initialized}")
        logger.debug(
            f"  Will trigger: {auto_graphrag == 'true' and cached_tables and not session.graphrag_initialized}"
        )

        if (
            auto_graphrag == "true"
            and cached_tables
            and not session.graphrag_initialized
        ):
            logger.info(
                f"GraphRAG auto-init triggered for cached schema: {effective_schema or 'default'}"
            )
            # No new version: nothing was rediscovered. Bind to the generation
            # current *now* rather than letting the task resolve it on
            # completion, so a discover_schema that lands meanwhile does not
            # capture this task's output.
            cached_version = await _active_schema_version(
                session, effective_schema or "default"
            )
            task = asyncio.create_task(
                services.auto_initialize_graphrag_background(
                    schema_name=effective_schema or "default",
                    tables_info=cached_tables,
                    session=session,
                    ctx=ctx,
                    version=cached_version,
                    views_info=session.get_cached_views(effective_schema or ""),
                    pinned=_Pinned(session),
                )
            )
            session.graphrag.track_init_task(task)
            logger.info(
                "GraphRAG auto-initialization started in background (from cache)"
            )

        if ontology_also_cached:
            await notify_client(
                ctx,
                "Schema AND ontology already cached - proceed directly to suggest_semantic_names()",
            )
            result = {
                "schema": effective_schema or "default",
                "table_count": len(cached_tables),
                "cache_hit": True,
                "ontology_cached": True,
                "message": "STOP! Both schema AND ontology are already CACHED. For enrichment, call suggest_semantic_names() directly!",
                "schema_file": session.schema_file,
                "ontology_file": session.ontology_file,
                "next_step": "suggest_semantic_names",
                "instruction": "Call suggest_semantic_names() NOW - do NOT call any other tools first!",
            }
            if auto_graphrag == "true":
                result["graphrag_auto_init"] = "started in background (from cache)"
            return result
        else:
            await notify_client(
                ctx,
                f"Schema cached with {len(cached_tables)} tables - proceed to generate_ontology()",
            )
            result = {
                "schema": effective_schema or "default",
                "table_count": len(cached_tables),
                "cache_hit": True,
                "message": f"Schema already CACHED ({len(cached_tables)} tables). Call generate_ontology() next.",
                "schema_file": session.schema_file,
                "next_step": "generate_ontology",
                "instruction": "Call generate_ontology() NOW - do NOT call discover_schema again!",
            }
            if auto_graphrag == "true":
                result["graphrag_auto_init"] = "started in background (from cache)"
            return result

    db_manager = services.get_session_db_manager(ctx)
    # Everything below runs in workers, and a reconnect in between would make
    # these results describe a database the session has left.
    pinned = pin_connection(session)
    tables = await run_db(db_manager.get_tables, schema_name)

    # Views are discovered alongside tables but kept apart from them: they are
    # indexed into GraphRAG for search and never enter the ontology, so they
    # are cached separately rather than appended to the table list.
    try:
        views = await run_db(db_manager.get_views, schema_name)
        if views:
            logger.info(f"Discovered {len(views)} views in schema {schema_name}")
    except Exception as e:
        # A backend that cannot enumerate views must not fail discovery.
        logger.warning(f"Could not discover views for schema {schema_name}: {e}")
        views = []
    if not still_connected(session, pinned):
        return connection_changed_response(
            services,
            f"schema '{schema_name or 'default'}' was being analyzed",
            "discover_schema()",
        )
    session.cache_views(schema_name or "", views)

    # Prefetch PKs and FKs at schema level (Snowflake optimization)
    if schema_name:
        await run_db(db_manager.prefetch_schema_constraints, schema_name)

    # LIGHTWEIGHT MODE
    if lightweight:
        logger.info(f"Analyzing schema in LIGHTWEIGHT mode - {len(tables)} tables")

        table_info_objects = []
        relationships = {}
        fan_trap_warnings = []

        # One call for the whole schema, in a worker: reflecting table by
        # table held the event loop for every round trip of every table, and a
        # driver that can answer for a schema at once gets to.
        analyzed = await run_db(db_manager.analyze_tables, tables, schema_name)

        for table_name in tables:
            table_info = analyzed.get(table_name)
            if not table_info:
                continue
            table_info_objects.append(table_info)

            if table_info.foreign_keys:
                relationships[table_name] = table_info.foreign_keys

                if len(table_info.foreign_keys) > 1:
                    referenced_tables = [
                        fk["referenced_table"] for fk in table_info.foreign_keys
                    ]
                    fan_trap_warnings.append(
                        {
                            "table": table_name,
                            "warning": f"Table {table_name} connects to multiple tables - potential fan-trap risk",
                            "referenced_tables": referenced_tables,
                            "recommendation": "Use separate CTEs or UNION approach for multi-fact aggregations",
                        }
                    )

        await _infer_date_formats(db_manager, table_info_objects, schema_name)
        if not still_connected(session, pinned):
            return connection_changed_response(
                services,
                f"schema '{schema_name or 'default'}' was being analyzed",
                "discover_schema()",
            )
        session.cache_schema_analysis(schema_name or "", table_info_objects)
        logger.info(
            f"Cached {len(table_info_objects)} tables for generate_ontology() reuse"
        )

        # Open the version before GraphRAG is kicked off below: the background
        # task looks up the active version to snapshot its state under.
        schema_version = await _open_schema_version(
            session, schema_name, table_info_objects
        )

        lightweight_result = {
            "schema": schema_name or "default",
            "table_count": len(tables),
            "table_names": tables,
            "relationships": relationships,
            "mode": "lightweight",
            "next_step": "generate_ontology",
            "cache_hint": "Schema is now CACHED. Call generate_ontology() next - it will use cached data automatically. No need to call get_table_details — all column metadata is already cached server-side.",
        }

        if fan_trap_warnings:
            lightweight_result["fan_trap_warnings"] = fan_trap_warnings
        lightweight_result.update(await _near_copies(session, table_info_objects))
        lightweight_result.update(await _table_families(table_info_objects))
        lightweight_result.update(await _personal_data(table_info_objects))
        lightweight_result.update(await _bridge_tables(table_info_objects))

        # Auto-initialize GraphRAG in background
        auto_graphrag = os.getenv("AUTO_GRAPHRAG", "true").lower()

        # Debug logging to diagnose auto-init issues
        logger.debug("GraphRAG auto-init check (NON-CACHED path):")
        logger.debug(f"  AUTO_GRAPHRAG env: '{auto_graphrag}'")
        logger.debug(
            f"  table_info_objects exists: {bool(table_info_objects)} (count: {len(table_info_objects) if table_info_objects else 0})"
        )
        logger.debug(
            f"  Will trigger: {auto_graphrag == 'true' and bool(table_info_objects)}"
        )

        if auto_graphrag == "true" and table_info_objects:
            logger.info(
                f"GraphRAG auto-init triggered for schema: {schema_name or 'default'}"
            )
            task = asyncio.create_task(
                services.auto_initialize_graphrag_background(
                    schema_name=schema_name or "default",
                    tables_info=table_info_objects,
                    session=session,
                    ctx=ctx,
                    version=schema_version,
                    views_info=views,
                    pinned=_Pinned(session),
                )
            )
            session.graphrag.track_init_task(task)
            logger.info("GraphRAG auto-initialization started in background")
            lightweight_result["graphrag_auto_init"] = "started in background"

        await notify_client(
            ctx,
            f"Lightweight schema analysis: {len(tables)} tables cached, {len(relationships)} with FKs. Next: generate_ontology()",
        )
        return lightweight_result

    # FULL MODE
    all_table_info = []
    table_info_objects = []
    analyzed = await run_db(db_manager.analyze_tables, tables, schema_name)
    await _infer_date_formats(
        db_manager, [t for t in analyzed.values() if t], schema_name
    )
    for table_name in tables:
        table_info = analyzed.get(table_name)
        if table_info:
            table_info_objects.append(table_info)
            table_dict = {
                "name": table_info.name,
                "schema": table_info.schema,
                "columns": _columns(table_info, stored=True),
                "primary_keys": table_info.primary_keys,
                "foreign_keys": table_info.foreign_keys,
                "comment": table_info.comment,
                "row_count": table_info.row_count,
            }
            all_table_info.append(table_dict)

    # Full table details saved to file only — keep response compact
    full_schema_data = {
        "schema": schema_name or "default",
        "table_count": len(all_table_info),
        "tables": all_table_info,
    }

    session = services.get_session_data(ctx)
    if not still_connected(session, pinned):
        return connection_changed_response(
            services,
            f"schema '{schema_name or 'default'}' was being analyzed",
            "discover_schema()",
        )
    session.cache_schema_analysis(schema_name or "", table_info_objects)

    # Open the version before GraphRAG is kicked off further down: the
    # background task looks up the active version to snapshot its state under.
    schema_version = await _open_schema_version(
        session, schema_name, table_info_objects
    )

    # Both artifact families and the metadata naming them are produced under
    # one lock. Two overlapping discover_schema calls for the same schema
    # would otherwise each write files, and the loser's prune would delete the
    # winner's just-written artifact -- or worse, metadata would end up naming
    # a file the other request already pruned.
    schema_safe_family = (schema_name or "default").replace(" ", "_").replace(".", "_")
    family_dir = (
        get_connection_dir(session.connection_id)
        if session.connection_id
        else ensure_output_dir()
    )
    async with artifact_family_lock(
        family_dir, f"schema_{session.connection_id or 'default'}_{schema_safe_family}"
    ):
        # Save schema analysis to connection-scoped output folder.
        # Paths and the previously-referenced names are captured for the prune that
        # runs only after workspace metadata durably names the new files.
        schema_filename = None
        schema_file_path: Path | None = None
        r2rml_file_path: Path | None = None
        previous_schema_file: str | None = None
        previous_r2rml_file: str | None = None
        try:
            conn_dir = (
                get_connection_dir(session.connection_id)
                if session.connection_id
                else ensure_output_dir()
            )
            schema_safe = (schema_name or "default").replace(" ", "_").replace(".", "_")
            schema_filename = (
                services.get_session_safe_filename(ctx, "schema", schema_safe) + ".json"
            )
            schema_file_path = conn_dir / schema_filename

            await write_json_file(schema_file_path, full_schema_data)

            logger.info(f"Saved schema analysis to: {schema_file_path}")
            session_data = services.get_session_data(ctx)
            previous_schema_file = session_data.schema_file
            session_data.schema_file = schema_filename
        except Exception as e:
            logger.warning(f"Failed to save schema analysis to file: {e}")

        # Full mode: return complete column details so the LLM has all metadata
        relationships = {}
        fan_trap_warnings = []
        for t in table_info_objects:
            if t.foreign_keys:
                relationships[t.name] = t.foreign_keys
                if len(t.foreign_keys) > 1:
                    fan_trap_warnings.append(
                        {
                            "table": t.name,
                            "referenced_tables": [
                                fk["referenced_table"] for fk in t.foreign_keys
                            ],
                        }
                    )

        schema_result = {
            "schema": schema_name or "default",
            "table_count": len(all_table_info),
            "tables": all_table_info,
            "relationships": relationships,
        }
        if schema_filename:
            schema_result["schema_file"] = schema_filename
        if fan_trap_warnings:
            schema_result["fan_trap_warnings"] = fan_trap_warnings
        schema_result.update(await _near_copies(session, table_info_objects))
        schema_result.update(await _table_families(table_info_objects))
        schema_result.update(await _personal_data(table_info_objects))
        schema_result.update(await _bridge_tables(table_info_objects))

        # Generate R2RML mapping
        if table_info_objects:
            try:
                conn_dir = (
                    get_connection_dir(session.connection_id)
                    if session.connection_id
                    else ensure_output_dir()
                )
                from ..constants import DEFAULT_R2RML_BASE_IRI

                effective_schema = schema_name or "default"
                r2rml_base = os.getenv("R2RML_BASE_IRI", DEFAULT_R2RML_BASE_IRI)
                if not r2rml_base.endswith("/"):
                    r2rml_base += "/"
                base_iri = f"{r2rml_base}{effective_schema}/"

                database_name = db_manager.connection_info.get("database", "database")

                from ..config import config_manager

                # Classes and properties are named as in the ontology, so the
                # mapping and the ontology describe the same vocabulary.
                r2rml_generator = R2RMLGenerator(
                    base_iri=base_iri,
                    database_name=database_name,
                    vocabulary_iri=config_manager.get_server_config().ontology_base_uri,
                )
                r2rml_content = await asyncio.to_thread(
                    r2rml_generator.generate_from_schema,
                    table_info_objects,
                    schema_name=effective_schema,
                )

                schema_safe = effective_schema.replace(" ", "_").replace(".", "_")
                r2rml_filename = (
                    services.get_session_safe_filename(ctx, "r2rml", schema_safe)
                    + ".ttl"
                )
                r2rml_file_path = conn_dir / r2rml_filename

                await write_text_file(r2rml_file_path, r2rml_content)

                logger.info(f"Generated R2RML mapping: {r2rml_file_path}")
                r2rml_session = services.get_session_data(ctx)
                previous_r2rml_file = r2rml_session.r2rml_file
                r2rml_session.r2rml_file = r2rml_filename
                schema_result["r2rml_file"] = r2rml_filename
                schema_result["r2rml_base_iri"] = base_iri

                await notify_client(
                    ctx,
                    f"R2RML mapping generated with {len(table_info_objects)} tables",
                )
            except Exception as e:
                logger.warning(f"Failed to generate R2RML mapping: {e}")
                schema_result["r2rml_error"] = str(e)

        # Add workflow guidance
        if all_table_info:
            schema_result["next_steps"] = {
                "recommended": "generate_ontology",
                "reason": "Generate ontology with database schema linking for accurate SQL generation and fan-trap prevention",
                "workflow": [
                    "1. discover_schema (completed - schema is now CACHED)",
                    "2. generate_ontology (recommended next - will use cached schema automatically)",
                    "3. execute_sql_query (with ontology context)",
                ],
            }
            schema_result["schema_cached"] = True
            schema_result["cache_hint"] = (
                "IMPORTANT: Schema analysis is now CACHED for this session. "
                "Do NOT call discover_schema again - just call generate_ontology() directly. "
                "It will automatically use the cached schema data."
            )
            schema_result["analytical_guidance"] = (
                "Recommended next step: Run generate_ontology() - NO parameters needed!\n\n"
                "The schema is CACHED - generate_ontology will use it automatically.\n"
                "Do NOT call discover_schema again.\n\n"
                "This will create an ontology with:\n"
                "- Database schema linking (oba: namespace)\n"
                "- SQL column references for queries\n"
                "- JOIN conditions for relationships\n"
                "- Metadata for fan-trap prevention\n\n"
                "The ontology provides context for accurate SQL generation."
            )
            schema_result["next_tool"] = "generate_ontology"
            await notify_client(
                ctx,
                f"Schema CACHED with {len(all_table_info)} tables. Next: generate_ontology() - no need to pass schema data, it's cached!",
            )
        else:
            await notify_client(ctx, "Schema analysis found no tables")

        # Auto-initialize GraphRAG in background (FULL MODE path)
        auto_graphrag = os.getenv("AUTO_GRAPHRAG", "true").lower()

        # Debug logging to diagnose auto-init issues
        logger.debug("GraphRAG auto-init check (FULL MODE path):")
        logger.debug(f"  AUTO_GRAPHRAG env: '{auto_graphrag}'")
        logger.debug(
            f"  table_info_objects exists: {bool(table_info_objects)} (count: {len(table_info_objects) if table_info_objects else 0})"
        )
        logger.debug(
            f"  Will trigger: {auto_graphrag == 'true' and bool(table_info_objects)}"
        )

        if auto_graphrag == "true" and table_info_objects:
            logger.info(
                f"GraphRAG auto-init triggered for schema: {schema_name or 'default'}"
            )
            task = asyncio.create_task(
                services.auto_initialize_graphrag_background(
                    schema_name=schema_name or "default",
                    tables_info=table_info_objects,
                    session=services.get_session_data(ctx),
                    ctx=ctx,
                    version=schema_version,
                    views_info=views,
                    pinned=_Pinned(session),
                )
            )
            session = services.get_session_data(ctx)
            session.graphrag.track_init_task(task)
            logger.info(
                "GraphRAG auto-initialization started in background (full mode)"
            )
            schema_result["graphrag_auto_init"] = "started in background"

        # Write workspace metadata for schema section
        if session.connection_id and schema_filename:
            try:
                await update_workspace_section(
                    connection_id=session.connection_id,
                    output_dir=OUTPUT_DIR,
                    schema_name=schema_name or "default",
                    section="schema",
                    data={
                        "schema_file": schema_filename,
                        "r2rml_file": schema_result.get("r2rml_file"),
                        "table_count": len(table_info_objects),
                        "analyzed_at": utc_now().isoformat(),
                    },
                )
                # Prune only after metadata durably names the new files. Doing it
                # earlier means a crash in this gap leaves metadata pointing at an
                # artifact that has already been deleted.
                for written, previous in (
                    (schema_file_path, previous_schema_file),
                    (r2rml_file_path, previous_r2rml_file),
                ):
                    if written is not None:
                        await prune_superseded_artifacts(
                            written, protect=[previous] if previous else []
                        )
            except Exception as e:
                logger.warning(f"Failed to write workspace metadata: {e}")

    return schema_result


async def get_table_details(
    ctx: Context,
    table_name: str,
    schema_name: str | None,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Get detailed metadata for a single table.

    Args:
        ctx: FastMCP context
        table_name: Name of the table to analyze
        schema_name: Schema containing the table
        get_session_data: Function to get session data
        get_session_db_manager: Function to get session db manager
    """
    session = services.get_session_data(ctx)

    if not schema_name:
        schema_name = session.get_last_analyzed_schema()

    # Return from cache if schema was already discovered
    cached_tables = session.get_cached_schema(schema_name or "")
    if cached_tables:
        for t in cached_tables:
            if t.name.lower() == table_name.lower():
                await notify_client(
                    ctx,
                    f"Table '{table_name}' found in cache — no database call needed",
                )
                details: dict[str, Any] = {
                    "success": True,
                    "name": t.name,
                    "schema": t.schema,
                    "columns": _columns(t),
                    "primary_keys": t.primary_keys,
                    "foreign_keys": t.foreign_keys,
                    "comment": t.comment,
                    "row_count": t.row_count,
                    "cache_hit": True,
                }
                await _with_near_copies(details, session, t)
                return details

    db_manager = services.get_session_db_manager(ctx)

    try:
        table_info = await run_db(db_manager.analyze_table, table_name, schema_name)
        if table_info:
            await _infer_date_formats(db_manager, [table_info], schema_name)

        if not table_info:
            await notify_client(
                ctx,
                f"Table '{table_name}' not found in schema '{schema_name or 'default'}'",
                level="error",
            )
            return {
                "success": False,
                "error": f"Table '{table_name}' not found",
                "table_name": table_name,
                "schema_name": schema_name or "default",
            }

        table_dict = {
            "success": True,
            "name": table_info.name,
            "schema": table_info.schema,
            "columns": _columns(table_info),
            "primary_keys": table_info.primary_keys,
            "foreign_keys": table_info.foreign_keys,
            "comment": table_info.comment,
            "row_count": table_info.row_count,
        }
        await _with_near_copies(table_dict, session, table_info)

        await notify_client(
            ctx,
            f"Retrieved details for table '{table_name}': {len(table_info.columns)} columns",
        )
        return table_dict

    except Exception as e:
        logger.error(f"Failed to get table details for {table_name}: {e}")
        await notify_client(
            ctx, f"Failed to analyze table '{table_name}': {e!s}", level="error"
        )
        return {
            "success": False,
            "error": str(e),
            "table_name": table_name,
            "schema_name": schema_name or "default",
        }


async def sample_table_data(
    ctx: Context,
    table_name: str,
    schema_name: str | None,
    limit: int,
    services: "HandlerContext",
) -> list[dict[str, Any]]:
    """Sample data from a specific table for analysis.

    Args:
        ctx: FastMCP context
        table_name: Name of the table to sample
        schema_name: Schema containing the table
        limit: Maximum number of rows to return
        get_session_data: Function to get session data
        get_session_db_manager: Function to get session db manager
    """
    if not table_name:
        return [{"error": "Table name is required"}]

    if limit <= 0 or limit > 100:
        limit = 10

    if not schema_name:
        session = services.get_session_data(ctx)
        schema_name = session.get_last_analyzed_schema()

    db_manager = services.get_session_db_manager(ctx)
    sample_data: list[dict[str, Any]] = db_manager.sample_table_data(
        table_name, schema_name, limit
    )

    if sample_data and len(sample_data) > 0:
        await notify_client(
            ctx,
            f"Sample data retrieved with {len(sample_data)} rows; explore data or continue with other analysis",
        )
    else:
        await notify_client(ctx, "No sample data found for table")

    return sample_data
