# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Workspace restore, cleanup, and semantic model storage handler implementation."""

import asyncio
import logging
import shutil
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Any, NamedTuple

import mcp.types as mcp_types
from fastmcp import Context

from ..database_manager import TableInfo
from ..graphrag import GraphRAGManager
from ..handler_context import HandlerContext
from ..lifecycle.cleanup import DataCleanupManager
from ..lifecycle.metadata import VersionMetadataManager, mutate_workspace_metadata
from ..oxigraph_store import OXIGRAPH_AVAILABLE
from ..paths import (
    OUTPUT_DIR,
    ensure_output_dir,
    get_connection_dir,
    get_connection_store_dirs,
    get_models_dir,
    get_oxigraph_store_dir,
)
from ..session import ConnectionRuntime
from ..utils import (
    notify_client,
    read_json_file,
    read_text_file,
    utc_now,
    write_text_file,
)
from .confirmation import Confirmation, ask_to_confirm

logger = logging.getLogger(__name__)

# Directory removals in flight, kept alive past the request that started them:
# asyncio only holds tasks weakly, and a cancelled request must not let its
# removal be collected while its guard on the store directory is still needed.
_pending_removals: set["asyncio.Task[list[str]]"] = set()


async def _restore_workspace_core(
    ctx: Context,
    session: Any,
    connection_id: str,
    schema_name: str | None,
    services: "HandlerContext",
) -> dict[str, Any] | None:
    """Core workspace restore logic shared by connect_database and cleanup recovery.

    Loads schema cache, ontology, GraphRAG, and RDF store from disk into
    the session. When schema_name is None, restores ALL schemas in the
    workspace. Per-schema state (schema cache, ontology) is restored for
    each schema; connection-scoped state (GraphRAG, RDF store) is restored
    once.

    Args:
        ctx: FastMCP context
        session: SessionData instance (already resolved)
        connection_id: Database connection fingerprint
        schema_name: Schema to restore. If None, restores all schemas.
        get_oxigraph_store: Function to get/init Oxigraph store

    Returns:
        Dict with restore results, or None if workspace is empty/missing.
    """
    conn_dir = get_connection_dir(connection_id)

    # Load workspace metadata
    mgr = VersionMetadataManager(connection_id, OUTPUT_DIR)
    workspace = mgr.get_workspace()

    if not workspace:
        return None

    schemas = workspace.get("schemas", {})
    if not schemas:
        return None

    all_schemas = list(schemas.keys())

    # Determine which schemas to restore
    if schema_name:
        schemas_to_restore = [schema_name] if schema_name in schemas else []
    else:
        schemas_to_restore = all_schemas

    if not schemas_to_restore:
        return None

    restored: list[str] = []
    failed: list[str] = []
    any_ontology_enriched = False

    # --- Per-schema restore: schema cache + ontology ---
    for sname in schemas_to_restore:
        schema_data = schemas[sname]
        session.set_current_schema(sname)

        # 1. Restore schema cache
        schema_section = schema_data.get("schema", {})
        schema_file = schema_section.get("schema_file")
        if schema_file:
            schema_path = conn_dir / schema_file
            if schema_path.exists():
                try:
                    schema_json = await read_json_file(schema_path)

                    tables_raw = schema_json.get("tables", [])
                    tables_info = [TableInfo.from_dict(t) for t in tables_raw]

                    session.cache_schema_analysis(sname, tables_info)
                    session.schema_file = schema_file
                    restored.append(f"Schema '{sname}': {len(tables_info)} tables")
                except Exception as e:
                    logger.error(f"Failed to restore schema cache for '{sname}': {e}")
                    failed.append(f"Schema cache '{sname}': {e}")
            else:
                failed.append(f"Schema file missing for '{sname}': {schema_file}")

        # 2. Restore ontology (into this schema's state)
        ontology_section = schema_data.get("ontology", {})
        ontology_file = ontology_section.get("ontology_file")
        if ontology_file:
            ontology_path = conn_dir / ontology_file
            if ontology_path.exists():
                try:
                    session.ontology_file = ontology_file
                    is_enriched = ontology_section.get("enriched", False)
                    session.ontology_enriched = is_enriched
                    if is_enriched:
                        any_ontology_enriched = True
                    enriched_tag = " (enriched)" if is_enriched else ""
                    restored.append(f"Ontology '{sname}'{enriched_tag}")
                except Exception as e:
                    logger.error(f"Failed to restore ontology for '{sname}': {e}")
                    failed.append(f"Ontology '{sname}': {e}")
            else:
                failed.append(f"Ontology file missing for '{sname}': {ontology_file}")

        # Restore R2RML file reference
        r2rml_file = schema_section.get("r2rml_file")
        if r2rml_file and (conn_dir / r2rml_file).exists():
            session.r2rml_file = r2rml_file

    # --- Connection-scoped restore (once, not per-schema) ---

    # 3. Restore Oxigraph RDF store
    rdf_store = workspace.get("rdf_store", {})
    if rdf_store.get("initialized") and OXIGRAPH_AVAILABLE:
        try:
            store = services.get_oxigraph_store(ctx)
            if store:
                restored.append("RDF store (initialized)")
        except Exception as e:
            logger.error(f"Failed to restore RDF store: {e}")
            failed.append(f"RDF store: {e}")

    # 4. Restore GraphRAG (connection-scoped, accumulative)
    if not session.graphrag_initialized:
        # Find first schema with graphrag initialized to trigger load
        for sname in schemas_to_restore:
            graphrag_section = schemas[sname].get("graphrag", {})
            if graphrag_section.get("initialized"):
                try:
                    # In a worker, as loading is: opening ChromaDB and the
                    # embedding backend held the loop.
                    manager = await asyncio.to_thread(
                        GraphRAGManager,
                        embedding_dimension=384,
                        connection_id=connection_id,
                        schema_name=sname,
                    )
                    if await asyncio.to_thread(manager.load_state, ensure_output_dir()):
                        session.graphrag_manager = manager
                        session.graphrag_initialized = True
                        stats = manager.vector_store.get_statistics()
                        restored.append(
                            f"GraphRAG: {stats.get('total_elements', 0)} embeddings, "
                            f"{manager.graph_retriever.graph.number_of_nodes()} tables"
                        )
                    else:
                        failed.append("GraphRAG: load_state returned False")
                except Exception as e:
                    logger.error(f"Failed to restore GraphRAG: {e}")
                    failed.append(f"GraphRAG: {e}")
                break  # Connection-scoped — load once from combined state

    # Collect semantic models
    models = workspace.get("models", {})

    # Set current schema to the first restored schema
    session.set_current_schema(schemas_to_restore[0])

    return {
        "schema_name": schemas_to_restore[0],
        "all_schemas": all_schemas,
        "restored_schemas": schemas_to_restore,
        "restored": restored,
        "failed": failed,
        "ontology_enriched": any_ontology_enriched,
        "models": models,
    }


def _format_restore_summary(result: dict[str, Any]) -> str:
    """Format a restore result dict into a user-facing markdown summary.

    Args:
        result: Dict from _restore_workspace_core()

    Returns:
        Formatted markdown string
    """
    restored = result["restored"]
    failed = result["failed"]
    ontology_enriched = result.get("ontology_enriched", False)
    models = result.get("models", {})
    restored_schemas = result.get("restored_schemas", [result["schema_name"]])

    restored_str = str(restored)

    lines = ["# Workspace Auto-Restored", ""]
    if len(restored_schemas) == 1:
        lines.append(f"Schema: {restored_schemas[0]}")
    else:
        lines.append(f"Schemas: {', '.join(restored_schemas)}")
    lines.append("")

    if restored:
        lines.append("## Restored")
        lines.extend(f"- {item}" for item in restored)

    if failed:
        lines.append("")
        lines.append("## Not Restored")
        lines.extend(f"- {item}" for item in failed)
        lines.append("")
        lines.append("Use the relevant tools to regenerate missing components.")

    if not restored and not failed:
        lines.append("No artifacts found to restore.")

    # Build "do not call" list
    skip_tools = []
    if "Schema '" in restored_str or "Ontology '" in restored_str:
        skip_tools.append("discover_schema()")
    if "Ontology '" in restored_str:
        skip_tools.append("generate_ontology()")
        if ontology_enriched:
            skip_tools.append("suggest_semantic_names()")
            skip_tools.append("apply_semantic_names()")
    if skip_tools:
        lines.append("")
        lines.append("## DO NOT CALL (already restored)")
        lines.extend(f"- {tool}" for tool in skip_tools)

    lines.append("")
    lines.append("## Ready to Use")
    if "Schema '" in restored_str:
        if not ontology_enriched and "Ontology '" not in restored_str:
            lines.append("- generate_ontology() to create ontology from cached schema")
        if not ontology_enriched and "Ontology '" in restored_str:
            lines.append("- suggest_semantic_names() to enrich the ontology")
    if "Ontology '" in restored_str:
        lines.append("- query_sparql() for semantic queries")
        lines.append(
            "- execute_sql_query() for data queries (includes OBQC validation)"
        )
    if "GraphRAG" in restored_str:
        lines.append("- graphrag_search() for semantic schema search")

    if models:
        lines.append("")
        lines.append("## Semantic Models Available")
        for model_name, model_info in models.items():
            saved_at = model_info.get("saved_at", "unknown")
            model_schema = model_info.get("schema_name", "")
            lines.append(
                f"- **{model_name}** (schema: {model_schema}, saved: {saved_at})"
            )
        lines.append("")
        lines.append("Use get_semantic_model(model_name) to retrieve model YAML.")

    return "\n".join(lines)


CLEANUP_CONNECTION_CHANGED = (
    "Workspace cleanup cancelled. The connection changed while the "
    "confirmation was pending, and the approval was for the previous one, so "
    "nothing was deleted. Call cleanup_workspace again to delete the current "
    "connection's workspace."
)


class CleanupApproval(NamedTuple):
    """The outcome of asking, and what the answer was about.

    Attributes:
        response: What the tool must return instead of cleaning up -- the
            question itself on the first round of a 2026-07-28 request, or the
            message that nothing was deleted. ``None`` means go ahead.
        connection_id: The connection this call is for. Handed to
            ``cleanup_workspace`` so the wait for the writer lock cannot move
            the target, and so an approval cannot be spent on another database.
    """

    response: "str | mcp_types.InputRequiredResult | None"
    connection_id: str | None


async def confirm_cleanup(
    ctx: Context,
    services: "HandlerContext",
) -> CleanupApproval:
    """Ask before ``cleanup_workspace`` deletes everything, where that is possible.

    Runs *before* the connection's writer lock is taken: in the handshake era
    the question blocks until a person answers, and nobody else's
    ``discover_schema`` should wait on that. The lock is therefore still to be
    waited for after this returns, which is why the connection comes back too.

    Returns:
        A :class:`CleanupApproval`.
    """
    session = services.get_session_data(ctx)
    asked_about = session.connection_id
    if not asked_about:
        # Nothing to delete; cleanup_workspace reports that itself.
        return CleanupApproval(None, None)

    outcome = await ask_to_confirm(
        ctx,
        key="cleanup_workspace",
        message=(
            "This permanently deletes the whole workspace of connection "
            f"{asked_about[:8]}...: schema files, every ontology "
            "version, R2RML mappings, GraphRAG data, the RDF store and saved "
            "semantic models, for everyone using this database. The database "
            "itself is not touched."
        ),
        field_title="Yes, delete the workspace",
        scope=asked_about,
    )
    if isinstance(outcome, mcp_types.InputRequiredResult):
        return CleanupApproval(outcome, asked_about)

    # The question named one connection; only that one may be deleted. On a
    # 2026-07-28 request ask_to_confirm has already compared what the answer
    # was about, because its two rounds are separate requests. Here the session
    # can also have connected elsewhere *while* the question was on screen,
    # which is a whole call long when the client answers in-band.
    if session.connection_id != asked_about:
        logger.warning(
            f"Session moved from connection {asked_about[:8]}... to "
            f"{str(session.connection_id)[:8]}... while cleanup was being "
            "confirmed; nothing deleted"
        )
        outcome = Confirmation.STALE

    if outcome is Confirmation.STALE:
        await notify_client(ctx, "Workspace cleanup cancelled: the connection changed")
        return CleanupApproval(CLEANUP_CONNECTION_CHANGED, asked_about)
    if outcome is Confirmation.DECLINED:
        await notify_client(ctx, "Workspace cleanup cancelled")
        return CleanupApproval(
            "Workspace cleanup cancelled. Nothing was deleted.", asked_about
        )
    return CleanupApproval(None, asked_about)


async def approval_still_valid(
    ctx: Context,
    services: "HandlerContext",
    approved_connection_id: str | None,
) -> str | None:
    """Re-check a cleanup approval once the writer lock is held.

    The question is asked before the lock is taken, so a person thinking about
    it cannot block everyone else on that database. The wait for the lock is a
    second window, as long as whatever writer holds it, and a
    ``connect_database`` landing in it would otherwise spend the approval on
    the database the session moved to.

    Args:
        ctx: FastMCP context.
        services: Request-scoped services.
        approved_connection_id: The connection the user confirmed, if asked.

    Returns:
        What the tool must return instead of deleting, or ``None`` to proceed.
    """
    if approved_connection_id is None:
        return None
    session = services.get_session_data(ctx)
    if session.connection_id == approved_connection_id:
        return None
    logger.warning(
        f"Session moved from connection {approved_connection_id[:8]}... to "
        f"{str(session.connection_id)[:8]}... while cleanup waited for the "
        "writer lock; nothing deleted"
    )
    await notify_client(ctx, "Workspace cleanup cancelled: the connection changed")
    return CLEANUP_CONNECTION_CHANGED


async def cleanup_workspace(
    ctx: Context,
    services: "HandlerContext",
    approved_connection_id: str | None = None,
) -> str | dict[str, Any]:
    """Delete all workspace files for the current connection and clear session state.

    Removes schema JSON, ontology TTL, R2RML mappings, GraphRAG data,
    ChromaDB vectors, Oxigraph RDF store, semantic models, and metadata.
    The database connection itself remains active.

    Args:
        ctx: FastMCP context
        services: Request-scoped services.
        approved_connection_id: The connection the user confirmed deleting, if
            they were asked. Checked again here, because the wait for the
            connection's writer lock sits between the approval and this call
            and a ``connect_database`` can land in it.

    Returns:
        Summary of what was removed
    """
    session = services.get_session_data(ctx)

    if not session.connection_id:
        err: dict[str, Any] = services.create_error_response(
            "No database connection. Call connect_database first.",
            "connection_error",
        )
        return err

    if approved_connection_id is not None and (
        session.connection_id != approved_connection_id
    ):
        logger.warning(
            f"Session moved from connection {approved_connection_id[:8]}... to "
            f"{session.connection_id[:8]}... while cleanup waited for the writer "
            "lock; nothing deleted"
        )
        await notify_client(ctx, "Workspace cleanup cancelled: the connection changed")
        return CLEANUP_CONNECTION_CHANGED

    # Pinned, so nothing below re-reads a session that may move again.
    connection_id = approved_connection_id or session.connection_id
    # The runtime whose files are about to go. Deleting them takes a while, and
    # a connect_database landing in that window moves the session to another
    # database -- whose shared cache and index must not be the ones cleared.
    cleaned_runtime = session.runtime

    # 1. Close live resources before deleting their files. The Oxigraph store
    # is shared by every session on this connection, so it must not be closed
    # here: the other sessions would keep pointing at a closed manager. The
    # removal task below discards it through the registry, which detaches
    # every session and refuses to reopen the directory until the deletion has
    # finished. Only without a registry is this session's handle its own.
    store_path = get_oxigraph_store_dir(connection_id)
    if services.server_state is not None:
        removing_store = services.server_state.removing_oxigraph_store(store_path)
    else:
        removing_store = nullcontext()
        if session.oxigraph_store is not None:
            try:
                session.oxigraph_store.close()
            except Exception as e:
                logger.debug(f"Oxigraph close during cleanup: {e}")

    # Drop GraphRAG reference (connection-scoped, releases ChromaDB handle)
    session.graphrag_manager = None

    # 2. Delete the workspace and the satellite stores keyed to this connection.
    # The store paths come from get_connection_store_dirs() so this list cannot
    # drift from the one the startup cleanup uses.
    labels = {"chromadb": "ChromaDB vector store", "oxigraph": "Oxigraph RDF store"}
    dirs_to_remove: list[tuple[Path, str]] = [(OUTPUT_DIR / connection_id, "workspace")]
    dirs_to_remove += [
        (store_dir, labels.get(store_dir.parent.name, store_dir.parent.name))
        for store_dir in get_connection_store_dirs(connection_id)
    ]

    async def _remove_directories() -> list[str]:
        removed: list[str] = []
        with removing_store:
            for dir_path, label in dirs_to_remove:
                if not dir_path.exists():
                    continue
                await asyncio.to_thread(shutil.rmtree, dir_path, ignore_errors=True)
                # rmtree(ignore_errors=True) never raises, so success cannot be
                # inferred from "it didn't throw" -- a locked or read-only tree
                # silently survives. Check, so the response does not claim a
                # deletion that did not happen.
                if dir_path.exists():
                    logger.warning(
                        f"Failed to remove {label}: {dir_path} still present"
                    )
                else:
                    removed.append(label)
                    logger.info(f"Cleaned up {label}: {dir_path}")
        return removed

    # Cancelling the request cannot stop an rmtree already running in its
    # thread. The removal therefore runs as its own task, which owns the guard
    # on the store directory and drops it only after the last worker has
    # finished; shield() keeps a cancellation from reaching that task.
    removal = asyncio.create_task(_remove_directories())
    _pending_removals.add(removal)
    removal.add_done_callback(_pending_removals.discard)
    removed = await asyncio.shield(removal)

    # 3. Clear the in-memory state that described the files just deleted
    # (keeping the connection itself alive).
    if session.connection_id == connection_id:
        session.clear_schema_cache()
        session.clear_all_schema_states()
        session.graphrag_manager = None
        session.graphrag_initialized = False
        session.oxigraph_store = None
        session.oxigraph_initialized = False
    else:
        # The session connected elsewhere while the files were being deleted.
        # Its own state now describes that other database and is none of our
        # business; what must still be cleared is the state the *deleted*
        # connection shares, which its remaining sessions are holding and
        # which now describes nothing.
        logger.warning(
            f"Session moved to connection {str(session.connection_id)[:8]}... "
            f"while the workspace of {connection_id[:8]}... was deleted; "
            "clearing the deleted connection's shared state, not the new one's"
        )
        if isinstance(cleaned_runtime, ConnectionRuntime):
            cleaned_runtime.schema_cache.clear()
            cleaned_runtime.graphrag.graphrag_manager = None
            cleaned_runtime.graphrag.graphrag_initialized = False

    await notify_client(ctx, f"Workspace cleaned for connection {connection_id[:8]}...")

    # 4. Build response
    result = "# Workspace Cleaned\n\n"
    result += f"Connection: {connection_id[:8]}... (still active)\n\n"

    if removed:
        result += "## Removed\n"
        for item in removed:
            result += f"- {item}\n"
    else:
        result += "No workspace files found to remove.\n"

    result += "\n## Session State Cleared\n"
    result += "- Schema cache, ontology, GraphRAG, RDF store\n\n"
    result += "Call discover_schema() to start building a new workspace.\n"

    return result


async def cleanup_old_versions(
    ctx: Context,
    schema_name: str | None,
    dry_run: bool,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Apply the per-version retention policy to a schema's history.

    Unlike ``cleanup_workspace``, which removes everything for the connection,
    this deletes only the artifacts of *archived* versions that have aged past
    the retention policy, leaving the current generation and recent history
    intact.

    Args:
        ctx: FastMCP context
        schema_name: Schema whose history to prune; the last analyzed one if omitted
        dry_run: Report what would be deleted without deleting it
        services: Handler service bundle

    Returns:
        Per-schema report of the versions removed or eligible for removal
    """
    session = services.get_session_data(ctx)

    if not session.connection_id:
        err: dict[str, Any] = services.create_error_response(
            "No database connection. Call connect_database first.",
            "connection_error",
        )
        return err

    target = schema_name or session.get_last_analyzed_schema() or "default"

    manager = DataCleanupManager(session.connection_id, OUTPUT_DIR)
    policy = manager.metadata_mgr.get_retention_policy()

    graphrag_report = await manager.cleanup_graphrag(target, dry_run=dry_run)
    ontology_report = await manager.cleanup_ontology(
        target,
        dry_run=dry_run,
        oxigraph_store=session.oxigraph_store,
    )

    # Read history *after* cleanup so the listing reflects the result the caller
    # is being told about, not the state before it.
    history = [
        {
            "version": v.version,
            "created_at": v.created_at,
            "status": v.status,
            "table_count": v.table_count,
            "column_count": v.column_count,
            "ontology_file": v.ontology_ttl_file,
            "ontology_triples": v.ontology_triple_count,
            "graphrag_vectors": v.graphrag_vector_count,
        }
        for v in manager.metadata_mgr.get_versions(target)
    ]

    deleted_count = len(graphrag_report.get("deleted", [])) + len(
        ontology_report.get("deleted", [])
    )
    verb = "would be removed" if dry_run else "removed"
    await notify_client(
        ctx,
        f"Retention for schema '{target}': {deleted_count} version artifact "
        f"group(s) {verb}",
    )

    return {
        "success": True,
        "schema": target,
        "dry_run": dry_run,
        "retention_policy": asdict(policy),
        "graphrag": graphrag_report,
        "ontology": ontology_report,
        "versions": history,
    }


async def save_semantic_model(
    ctx: Context,
    model_yaml: str,
    model_name: str,
    schema_name: str | None,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Save a semantic model YAML to the workspace for reuse across sessions.

    Args:
        ctx: FastMCP context
        model_yaml: The model definition in YAML format (e.g., OBML)
        model_name: Name to identify this model
        schema_name: Database schema this model is based on
        get_session_data: Function to get session data
        create_error_response: Function to create error response

    Returns:
        Save status with file path
    """
    session = services.get_session_data(ctx)

    if not session.connection_id:
        err: dict[str, Any] = services.create_error_response(
            "No database connection. Call connect_database first.",
            "connection_error",
        )
        return err

    connection_id = session.connection_id
    effective_schema = schema_name or session.get_last_analyzed_schema() or "default"

    # Save model file. Reduce model_name to a bare filename component so it can
    # never escape models_dir (defense-in-depth; the tool boundary also rejects
    # names containing path separators).
    models_dir = get_models_dir(connection_id)
    safe_name = Path(model_name.replace(" ", "_")).name
    if not safe_name or safe_name in {".", ".."}:
        err = services.create_error_response(
            f"Invalid model_name: {model_name!r}", "validation_error"
        )
        return err
    model_filename = f"{safe_name}.yaml"
    model_path = models_dir / model_filename

    try:
        await write_text_file(model_path, model_yaml)
        logger.info(f"Saved semantic model '{model_name}' to: {model_path}")
    except Exception as e:
        logger.error(f"Failed to save semantic model: {e}")
        err = services.create_error_response(
            f"Failed to save model: {e}",
            "file_error",
        )
        return err

    # Update workspace metadata through the shared locked helper. Doing this
    # read-modify-write outside the per-connection lock races every other
    # workspace writer -- reproducibly dropping sections and tearing the file.
    def _record_model(mgr: VersionMetadataManager) -> None:
        workspace = mgr.metadata.setdefault(
            "workspace",
            {
                "updated_at": utc_now().isoformat(),
                "schemas": {},
            },
        )
        models = workspace.setdefault("models", {})
        models[model_name] = {
            "file": model_filename,
            "schema_name": effective_schema,
            "saved_at": utc_now().isoformat(),
        }
        workspace["updated_at"] = utc_now().isoformat()
        mgr._save_metadata()

    try:
        await mutate_workspace_metadata(connection_id, OUTPUT_DIR, _record_model)
    except Exception as e:
        logger.warning(f"Failed to update workspace metadata for model: {e}")

    await notify_client(
        ctx, f"Saved semantic model '{model_name}' for schema '{effective_schema}'"
    )

    return {
        "success": True,
        "model_name": model_name,
        "schema_name": effective_schema,
        "file": model_filename,
        "message": f"Model '{model_name}' saved. Use get_semantic_model('{model_name}') to retrieve it in future sessions.",
    }


async def get_semantic_model(
    ctx: Context,
    model_name: str,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Retrieve a stored semantic model YAML by name.

    Args:
        ctx: FastMCP context
        model_name: Name of the model to retrieve
        get_session_data: Function to get session data
        create_error_response: Function to create error response

    Returns:
        Model YAML content and metadata
    """
    session = services.get_session_data(ctx)

    if not session.connection_id:
        err: dict[str, Any] = services.create_error_response(
            "No database connection. Call connect_database first.",
            "connection_error",
        )
        return err

    connection_id = session.connection_id

    # Look up model in workspace metadata
    mgr = VersionMetadataManager(connection_id, OUTPUT_DIR)
    workspace = mgr.get_workspace()

    if not workspace:
        err = services.create_error_response(
            "No workspace found for this connection.",
            "workspace_not_found",
        )
        return err

    models = workspace.get("models", {})
    model_info = models.get(model_name)

    if not model_info:
        available = list(models.keys())
        err = services.create_error_response(
            f"Model '{model_name}' not found. Available models: {available or 'none'}",
            "model_not_found",
        )
        return err

    # Read model file
    model_filename = model_info["file"]
    models_dir = get_models_dir(connection_id)
    model_path = models_dir / model_filename

    if not model_path.exists():
        err = services.create_error_response(
            f"Model file missing: {model_filename}",
            "file_not_found",
        )
        return err

    try:
        model_yaml = await read_text_file(model_path)
    except Exception as e:
        err = services.create_error_response(
            f"Failed to read model file: {e}",
            "file_error",
        )
        return err

    await notify_client(ctx, f"Retrieved semantic model '{model_name}'")

    return {
        "success": True,
        "model_name": model_name,
        "schema_name": model_info.get("schema_name", ""),
        "saved_at": model_info.get("saved_at", ""),
        "model_yaml": model_yaml,
    }


async def list_semantic_models(
    ctx: Context,
    services: "HandlerContext",
) -> dict[str, Any]:
    """List all stored semantic models for the current connection.

    Args:
        ctx: FastMCP context
        get_session_data: Function to get session data
        create_error_response: Function to create error response

    Returns:
        List of available models with metadata
    """
    session = services.get_session_data(ctx)

    if not session.connection_id:
        err: dict[str, Any] = services.create_error_response(
            "No database connection. Call connect_database first.",
            "connection_error",
        )
        return err

    mgr = VersionMetadataManager(session.connection_id, OUTPUT_DIR)
    workspace = mgr.get_workspace()

    if not workspace:
        return {"models": [], "count": 0}

    models = workspace.get("models", {})
    model_list = [
        {
            "model_name": name,
            "schema_name": info.get("schema_name", ""),
            "saved_at": info.get("saved_at", ""),
        }
        for name, info in models.items()
    ]

    return {"models": model_list, "count": len(model_list)}
