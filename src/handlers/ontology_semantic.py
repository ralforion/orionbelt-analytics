# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Semantic-naming handlers: suggest and apply business-friendly names."""

import asyncio
import copy
import json
import logging
import re
import warnings
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any

import mcp.types as mcp_types
from fastmcp import Context
from mcp import MCPDeprecationWarning

from ..config import config_manager
from ..handler_context import HandlerContext
from ..lifecycle.artifacts import artifact_family_lock, prune_superseded_artifacts
from ..lifecycle.metadata import update_workspace_section
from ..ontology_generator import OntologyGenerator
from ..oxigraph_store import OXIGRAPH_AVAILABLE, schema_graph_uri
from ..paths import OUTPUT_DIR, ensure_output_dir, get_connection_dir
from ..utils import (
    is_client_disconnect,
    is_stateless_era,
    notify_client,
    utc_now,
    write_text_file,
)
from .connection_scope import (
    connection_changed_response,
    pin_connection,
    still_connected,
)
from .ontology_generation import _build_minimal_graph_summary

logger = logging.getLogger(__name__)


def semantic_context_entries(
    applied_names: list[Any] | None,
) -> list[tuple[str, str]]:
    """Flatten applied name suggestions into (target, context) pairs.

    The suggestions carry exactly what schema search lacks: the business word
    for an abbreviated identifier, and a sentence saying what it means. Applied
    to the ontology alone they never reach GraphRAG, whose vectors are built
    from raw schema metadata -- so a user asking in the enriched vocabulary
    still matches nothing.

    Takes what the generator *applied*, not what the caller requested. Those
    differ: apply_semantic_names skips any suggestion naming something the
    ontology does not contain, while the index accepts any target. Feeding it
    the request would let a typo -- ``table_name: "sale"`` for a column in
    ``sales`` -- create a searchable entry for a table that does not exist, and
    query generation would then be steered toward it.

    Targets are built from the raw SQL names the generator read back from the
    ontology, never from the suggestion's own identifiers. Suggestions are
    generated *from* the ontology, so they carry URI-safe names: a table called
    ``order-items`` appears as ``order_items``, which matches nothing in an
    index keyed by the real schema. An entry whose raw identity is unknown is
    skipped rather than guessed, for the same reason unmatched suggestions are.

    Args:
        applied_names: Output of
            :meth:`OntologyGenerator.applied_semantic_names` -- dicts with
            ``suggested_name``, ``description`` and the raw ``table_name``,
            ``column_name`` and ``related_table``. Loosely typed and
            defensively parsed: the values originate from an LLM payload, so a
            caller may hand over entries whose fields are not the strings the
            annotation promises.

    Returns:
        (target, context) pairs, where target is ``table``, ``table.column`` or
        ``from__to__to`` -- matching how GraphRAG identifies elements. Entries
        carrying no vocabulary, or no resolvable target, are skipped.
    """
    entries: list[tuple[str, str]] = []

    for suggestion in applied_names or []:
        if not isinstance(suggestion, dict):
            continue

        suggested = str(suggestion.get("suggested_name") or "").strip()
        description = str(suggestion.get("description") or "").strip()
        if not suggested and not description:
            continue

        table_name = str(suggestion.get("table_name") or "").strip()
        column_name = str(suggestion.get("column_name") or "").strip()
        related_table = str(suggestion.get("related_table") or "").strip()

        # Mirrors the element ids GraphRAG builds from the schema.
        if table_name and column_name:
            target = f"{table_name}.{column_name}"
        elif table_name and related_table:
            target = f"{table_name}__to__{related_table}"
        elif table_name:
            target = table_name
        else:
            # No annotation to anchor it to a real element -- inventing one is
            # exactly the failure this function exists to avoid.
            continue

        context = ". ".join(part for part in (suggested, description) if part)
        entries.append((target, context))

    return entries


class NamingStrategy(StrEnum):
    """How suggest_semantic_names obtains rename suggestions.

    The seam between the tool and whatever produces the names, so the path can
    change with the protocol without touching the tool:

    - ``INPUT_REQUIRED``: ask the client's model through a multi round-trip
      request (MCP 2026-07-28, SEP-2322). The tool returns the request instead
      of a result; the client fulfils it and calls the tool again with the
      answer. Replaces ``ctx.sample``, which FastMCP 4 removed in every
      protocol era.
    - ``SESSION_SAMPLING``: ask the client's model over the connection the
      handshake era still has. ``ctx.sample`` is gone, but the session call
      beneath it, ``ServerSession.create_message``, is deprecated rather than
      removed. This is what keeps a client on 2025-11-25 -- OrionBelt Chat
      today -- getting the same pre-filled suggestions from a FastMCP 4
      server. It goes when Sampling leaves the specification, and the
      multi round-trip half is what remains.
    - ``REVIEW``: no server-side suggestions. The client model reads the
      cryptic names and calls ``apply_semantic_names`` itself. Works with
      every client in every era, and is the durable path: MCP deprecated
      Sampling itself, also when carried by a multi round-trip request.
    """

    INPUT_REQUIRED = "input_required"
    SESSION_SAMPLING = "session_sampling"
    REVIEW = "review"


# Key of the one request a round trip carries, and of its answer.
_RENAMES_KEY = "renames"

_RENAME_SYSTEM_PROMPT = (
    "You are an expert ontology and information-architecture designer. "
    "Produce concise, business-friendly OWL labels — not literal "
    "column names. Respond with one JSON object only."
)


def _client_can_sample(ctx: Context) -> bool:
    """Whether this client offers a model to ask, in either era.

    It has to be known before asking. A modern client without one fails
    *after* the first round, on its own side, where the server can no longer
    fall back to the review path; a handshake-era client without one refuses
    the request outright.
    """
    try:
        session = ctx.session
        # `is True`: a real bool from FastMCP, never a test double's yes.
        return (
            session.check_client_capability(
                mcp_types.ClientCapabilities(sampling=mcp_types.SamplingCapability())
            )
            is True
        )
    except Exception as e:
        logger.debug(f"Could not read the client's sampling capability: {e}")
        return False


def _select_naming_strategy(ctx: Context, mode: str) -> NamingStrategy:
    """Pick the strategy for this request from the configured mode.

    Args:
        ctx: FastMCP request context; inspected for what the client can do.
        mode: ``SEMANTIC_NAMING_MODE``: ``auto``, ``input_required`` or
            ``review``.

    Returns:
        The strategy to use. Never one this client cannot complete.
    """
    if mode == "review":
        return NamingStrategy.REVIEW
    if _client_can_sample(ctx):
        # How the client is asked follows from its era, not from the mode:
        # the multi round-trip result type does not exist before 2026-07-28,
        # and a modern session has no connection to ask over.
        if is_stateless_era(ctx):
            return NamingStrategy.INPUT_REQUIRED
        return NamingStrategy.SESSION_SAMPLING
    if mode == "input_required":
        logger.warning(
            "SEMANTIC_NAMING_MODE=input_required, but this client offers no "
            "model to ask; using the review path"
        )
    else:
        logger.info("Client offers no model to ask; using the review path")
    return NamingStrategy.REVIEW


def _rename_items(
    cryptic_classes: list,
    cryptic_props_by_table: dict[str, list],
    cryptic_relationships: list,
) -> list[str]:
    items: list[str] = [f"CLASS  {c}" for c in cryptic_classes]
    for table, cols in cryptic_props_by_table.items():
        items.extend(f"PROP   {table}.{col}" for col in cols)
    items.extend(f"REL    {r}" for r in cryptic_relationships)
    return items


def _ask_client_model(items: list[str]) -> mcp_types.InputRequiredResult:
    """First round: the request for the client's model, returned as the result."""
    logger.info("MCP sampling: requesting rename suggestions for %d items", len(items))
    request = mcp_types.CreateMessageRequest(
        params=mcp_types.CreateMessageRequestParams(
            messages=[
                mcp_types.SamplingMessage(
                    role="user",
                    content=mcp_types.TextContent(
                        type="text", text=_build_rename_prompt(items)
                    ),
                )
            ],
            system_prompt=_RENAME_SYSTEM_PROMPT,
            temperature=0.2,
            max_tokens=8000,
        )
    )
    return mcp_types.InputRequiredResult(input_requests={_RENAMES_KEY: request})


async def _ask_over_the_session(ctx: Context, items: list[str]) -> Any | None:
    """Ask the client's model over a handshake-era connection.

    ``ctx.sample`` is gone from FastMCP 4, but the session call it wrapped is
    only deprecated. The warning it raises names a decision taken two layers
    down that an operator cannot act on, and this server already reports which
    path a request took, so it is filtered here and only here.

    Returns:
        The client's answer, or ``None`` if it could not be obtained.
    """
    logger.info("MCP sampling: requesting rename suggestions for %d items", len(items))
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r"The sampling capability is deprecated",
                category=MCPDeprecationWarning,
            )
            return await ctx.session.create_message(
                messages=[
                    mcp_types.SamplingMessage(
                        role="user",
                        content=mcp_types.TextContent(
                            type="text", text=_build_rename_prompt(items)
                        ),
                    )
                ],
                system_prompt=_RENAME_SYSTEM_PROMPT,
                temperature=0.2,
                max_tokens=8000,
            )
    except Exception as e:
        logger.warning(
            f"Sampling over the session failed ({type(e).__name__}: {e}); "
            "using the review path"
        )
        return None


def _client_model_answer(ctx: Context) -> Any | None:
    """Second round: the answer to :func:`_ask_client_model`, if this is it."""
    responses = getattr(ctx, "input_responses", None)
    if not isinstance(responses, dict):
        return None
    return responses.get(_RENAMES_KEY)


def _suggestions_from_answer(answer: Any) -> dict[str, Any] | None:
    """Parse the client model's answer into ``apply_semantic_names`` format.

    Returns the structured payload that ``apply_semantic_names`` consumes
    natively::

        {
          "classes":       [{"original_name", "suggested_name", "description"}],
          "properties":    [{"original_name", "suggested_name", "description",
                             "table_name"}],
          "relationships": [{"original_name", "suggested_name", "description"}],
        }

    Returns ``None`` if nothing usable came back -- the caller falls back to
    the review payload.
    """
    content = getattr(answer, "content", None)
    blocks = content if isinstance(content, list) else [content]
    raw_text = "".join(getattr(block, "text", None) or "" for block in blocks)
    suggestions = _normalize_structured_suggestions(_parse_rename_json(raw_text))
    counts = {
        kind: len(suggestions.get(kind) or [])
        for kind in ("classes", "properties", "relationships")
    }
    if not any(counts.values()):
        logger.info(
            "MCP sampling returned no usable suggestions (%d chars text)",
            len(raw_text),
        )
        return None
    logger.info(
        "MCP sampling: received %d suggestions (%d classes, %d properties, "
        "%d relationships) (model=%s)",
        sum(counts.values()),
        counts["classes"],
        counts["properties"],
        counts["relationships"],
        getattr(answer, "model", "unknown"),
    )
    return suggestions


def _build_rename_prompt(items: list[str]) -> str:
    """Compose the sampling prompt with concrete naming rules and a worked example."""
    return (
        "You are renaming cryptic identifiers in a SQL-derived OWL ontology so "
        "the resulting labels read like domain language, not table columns.\n\n"
        "Each PROP item is qualified as `table.column`. The table is the OWL "
        "class the property belongs to — its name is implicit context, so "
        "REMOVE redundant prefixes from the property name.\n\n"
        "Naming rules (apply strictly):\n"
        "1. CLASSES → singular PascalCase. Example: `clientcomplaints` → "
        "`ClientComplaint`.\n"
        "2. PROPERTIES → camelCase, no underscores, no table prefix. "
        "Examples: `purchases.purchaseamount` → `amount`; "
        "`sales.salesdate` → `date` (or `placedOn`); "
        "`clients.clientname` → `name`.\n"
        "3. FOREIGN-KEY columns become object-property names that READ LIKE THE "
        "RELATED ENTITY — drop the trailing `Id` and the source-table prefix. "
        "Examples: `sales.salesclient` → `client`; "
        "`purchases.purchaseproduct` → `product`; "
        "`purchases.purchasechanid` → `channel`.\n"
        "4. PRIMARY-KEY identifiers stay short: `clients.clientid` → `id`.\n"
        "5. Acronyms remain uppercase: `iban` → `IBAN`, `url` → `URL`, "
        "`vat` → `VAT`. Trailing identifier suffix is `Id` (camelCase), not `ID`.\n"
        "6. Date/time columns prefer verb-form participles when context suggests "
        "an event: `purchasedate` → `placedOn`; `returndate` → `returnedOn`; "
        "`shipmentdate` → `shippedOn`. Plain time fields stay as-is: "
        "`createdat` → `createdAt`.\n"
        "7. Add a one-sentence rdfs:comment-style `description` for every item — "
        "what the concept means in business terms.\n"
        "8. If you are not confident about an item, OMIT it (do not invent).\n\n"
        "Output format — a single JSON object, no prose, no code fences, no "
        "wrapping. Keys are exactly `classes`, `properties`, `relationships`.\n"
        "- `classes[i]`        : {original_name, suggested_name, description}\n"
        "- `properties[i]`     : {original_name, suggested_name, description, "
        "table_name}\n"
        "- `relationships[i]`  : {original_name, suggested_name, description}\n"
        "  `original_name` is the bare identifier (part after the table dot for "
        "PROP items).\n"
        "  `table_name` is the table for PROP items — REQUIRED to disambiguate "
        "columns that share a name across tables.\n\n"
        "Worked example. Input:\n"
        "  CLASS  clientcomplaints\n"
        "  PROP   purchases.purchaseamount\n"
        "  PROP   purchases.purchasechanid\n"
        "  PROP   sales.salesclient\n"
        "  PROP   acctbal.iban\n"
        "Output:\n"
        '{"classes":[{"original_name":"clientcomplaints",'
        '"suggested_name":"ClientComplaint",'
        '"description":"A complaint filed by a client."}],'
        '"properties":['
        '{"original_name":"purchaseamount","suggested_name":"amount",'
        '"description":"Total monetary amount of the purchase.",'
        '"table_name":"purchases"},'
        '{"original_name":"purchasechanid","suggested_name":"channel",'
        '"description":"Sales channel through which the purchase was placed.",'
        '"table_name":"purchases"},'
        '{"original_name":"salesclient","suggested_name":"client",'
        '"description":"The client who placed the sale.",'
        '"table_name":"sales"},'
        '{"original_name":"iban","suggested_name":"IBAN",'
        '"description":"International Bank Account Number for the account.",'
        '"table_name":"acctbal"}],'
        '"relationships":[]}\n\n'
        "Now produce suggestions for the items below. Items:\n" + "\n".join(items)
    )


def _normalize_structured_suggestions(parsed: dict[str, Any] | None) -> dict[str, list]:
    """Validate and clean a structured suggestions payload.

    Drops items missing required fields, strips suggestions that match the
    original verbatim, and guarantees the three top-level keys exist.
    """
    out: dict[str, list] = {"classes": [], "properties": [], "relationships": []}
    if not isinstance(parsed, dict):
        return out

    def _clean_item(item: Any, *, require_table: bool) -> dict[str, str] | None:
        if not isinstance(item, dict):
            return None
        original = str(item.get("original_name") or "").strip()
        suggested = str(item.get("suggested_name") or "").strip()
        if not original or not suggested or original == suggested:
            return None
        cleaned: dict[str, str] = {
            "original_name": original,
            "suggested_name": suggested,
        }
        description = item.get("description")
        if description:
            cleaned["description"] = str(description).strip()
        table_name = item.get("table_name")
        if table_name:
            cleaned["table_name"] = str(table_name).strip()
        elif require_table:
            return None
        return cleaned

    for item in parsed.get("classes") or []:
        c = _clean_item(item, require_table=False)
        if c:
            out["classes"].append(c)
    for item in parsed.get("properties") or []:
        p = _clean_item(item, require_table=True)
        if p:
            out["properties"].append(p)
    for item in parsed.get("relationships") or []:
        r = _clean_item(item, require_table=False)
        if r:
            out["relationships"].append(r)

    return out


def _parse_rename_json(text: str) -> dict[str, Any] | None:
    """Best-effort JSON extraction from a sampling text response.

    Handles three common shapes: a bare JSON object, a JSON object inside
    ```json fences, and a JSON object embedded in surrounding prose. Returns
    the parsed dict or None if nothing parses.
    """
    if not text:
        return None

    candidates: list[str] = []

    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)

    fence_match = re.search(
        r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE
    )
    if fence_match:
        candidates.append(fence_match.group(1))

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed:
            return parsed

    return None


async def _names_for_review(
    ctx: Context,
    ontology_path: Path,
    services: "HandlerContext",
) -> dict[str, Any]:
    """The review extraction for an ontology file, parsing it at most once.

    Parsing dominates: 1.7s of the 1.9s a 400-table ontology costs. The same
    file is read again by the second round of a 2026-07-28 request -- the tool
    body runs once per round -- and by every repeat call, so the result is kept
    on the connection whose workspace holds the file, keyed by the file's path,
    mtime and size. A rewritten file therefore misses, and a copy is handed out
    so no caller can edit what the next one reads (13ms against 1854ms).

    Args:
        ctx: FastMCP request context.
        ontology_path: The file to read.
        services: Request-scoped services.

    Returns:
        What ``OntologyGenerator.extract_names_for_review`` produced.
    """
    stat = await asyncio.to_thread(ontology_path.stat)
    key = (str(ontology_path), stat.st_mtime_ns, stat.st_size)
    runtime = getattr(services.get_session_data(ctx), "runtime", None)
    cached = getattr(runtime, "ontology_review", None)
    if cached is not None and cached[0] == key:
        logger.debug(f"Reusing the parsed review of {ontology_path.name}")
        return copy.deepcopy(cached[1])

    generator = OntologyGenerator()
    await asyncio.to_thread(generator.load_from_file, str(ontology_path))
    extraction = await asyncio.to_thread(
        partial(generator.extract_names_for_review, compact=True)
    )
    if runtime is not None and isinstance(
        getattr(runtime, "ontology_review", "unset"), (tuple, type(None))
    ):
        runtime.ontology_review = (key, extraction)
    return copy.deepcopy(extraction)


async def suggest_semantic_names(
    ctx: Context,
    ontology_file: str | None,
    services: "HandlerContext",
) -> dict[str, Any] | mcp_types.InputRequiredResult:
    """Extract and analyze names from a generated ontology."""
    try:
        try:
            if ontology_file:
                session = services.get_session_data(ctx)
                file_dir = (
                    get_connection_dir(session.connection_id)
                    if session.connection_id
                    else ensure_output_dir()
                )
                ontology_path = file_dir / ontology_file
                if not ontology_path.exists():
                    return {
                        "error": f"Ontology file not found: {ontology_file}",
                        "error_type": "file_not_found",
                        "hint": "Check the filename from generate_ontology response",
                    }
                source_filename = ontology_file
                logger.info(f"Reading ontology from provided file: {ontology_file}")
            else:
                ontology_path, source_filename = services.resolve_ontology_path(ctx)
        except ValueError as e:
            return {
                "error": str(e),
                "error_type": "session_error",
                "hint": "Pass ontology_file parameter from generate_ontology response",
            }

        extraction_result = await _names_for_review(ctx, ontology_path, services)

        # Build compact review lists — only cryptic items, grouped to save tokens
        cryptic_classes = [
            c["local_name"]
            for c in extraction_result["classes"]
            if c.get("needs_review", {}).get("is_cryptic")
        ]

        # Group cryptic properties by table for compact output
        cryptic_props_by_table: dict[str, list] = {}
        for p in extraction_result["properties"]:
            if p.get("needs_review", {}).get("is_cryptic"):
                table = p.get("table_name") or "unknown"
                cryptic_props_by_table.setdefault(table, []).append(
                    p.get("column_name") or p["local_name"]
                )

        cryptic_relationships = [
            r["local_name"]
            for r in extraction_result["relationships"]
            if r.get("needs_review", {}).get("is_cryptic")
        ]

        total_cryptic = (
            len(cryptic_classes)
            + sum(len(v) for v in cryptic_props_by_table.values())
            + len(cryptic_relationships)
        )
        summary = extraction_result["summary"]

        # The client's model proposes the names when it can be asked. On a
        # 2026-07-28 request that takes two rounds of this same call: the first
        # returns the request, the second arrives with the answer and runs the
        # whole body again. Everything above it reads one ontology file, and
        # _names_for_review parses that file only once, so the second round is
        # the cheap one.
        sampled_suggestions = None
        mode = config_manager.get_server_config().semantic_naming_mode
        strategy = _select_naming_strategy(ctx, mode)
        if strategy is NamingStrategy.INPUT_REQUIRED:
            answer = _client_model_answer(ctx)
            if answer is not None:
                sampled_suggestions = _suggestions_from_answer(answer)
            elif total_cryptic:
                # Returning the request ends this call; the client answers it
                # and calls the tool again. Read-only work either way, and the
                # parse is cached, so the retry costs little.
                return _ask_client_model(
                    _rename_items(
                        cryptic_classes, cryptic_props_by_table, cryptic_relationships
                    )
                )
        elif strategy is NamingStrategy.SESSION_SAMPLING and total_cryptic:
            answer = await _ask_over_the_session(
                ctx,
                _rename_items(
                    cryptic_classes, cryptic_props_by_table, cryptic_relationships
                ),
            )
            if answer is not None:
                sampled_suggestions = _suggestions_from_answer(answer)

        if sampled_suggestions and any(
            sampled_suggestions.get(k)
            for k in ("classes", "properties", "relationships")
        ):
            sampled_total = sum(
                len(sampled_suggestions.get(k) or [])
                for k in ("classes", "properties", "relationships")
            )
            await notify_client(
                ctx,
                f"Found {total_cryptic} cryptic names; "
                f"server pre-filled {sampled_total} suggestions via MCP sampling — "
                f"review and call apply_semantic_names",
            )
            return {
                "ontology_file": source_filename,
                "summary": summary,
                "cryptic_classes": cryptic_classes,
                "cryptic_properties_by_table": cryptic_props_by_table,
                "cryptic_relationships": cryptic_relationships,
                "suggestions": sampled_suggestions,
                "suggestions_source": "mcp_sampling",
                "next_step": (
                    "Suggestions are in apply_semantic_names native format "
                    "({classes, properties, relationships} arrays). Pass the "
                    "`suggestions` value through to apply_semantic_names "
                    "verbatim, or edit individual entries first."
                ),
                "next_tool": "apply_semantic_names",
            }

        await notify_client(
            ctx,
            f"Found {total_cryptic} cryptic names to review; "
            f"next call should be apply_semantic_names with your suggestions",
        )

        return {
            "ontology_file": source_filename,
            "summary": summary,
            "cryptic_classes": cryptic_classes,
            "cryptic_properties_by_table": cryptic_props_by_table,
            "cryptic_relationships": cryptic_relationships,
            "next_step": "Review the cryptic names and call apply_semantic_names with your suggestions",
            "next_tool": "apply_semantic_names",
        }

    except Exception as e:
        if is_client_disconnect(e):
            logger.warning(
                "MCP client closed the session during suggest_semantic_names; "
                "skipping error response (transport already closed)"
            )
            raise
        logger.error(f"Error extracting names for review: {e}")
        return {
            "error": f"Failed to extract names: {e!s}",
            "error_type": "internal_error",
        }


async def apply_semantic_names(
    ctx: Context,
    suggestions: str | dict[str, Any],
    ontology_file: str | None,
    save_to_file: bool,
    services: "HandlerContext",
) -> str | dict[str, Any]:
    """Apply LLM-suggested semantic names to an existing ontology."""
    try:
        session = services.get_session_data(ctx)
        # Loading, renaming and writing all await; a reconnect in between
        # must not receive this database's renamed ontology.
        pinned = pin_connection(session)
        try:
            if ontology_file:
                conn_dir = (
                    get_connection_dir(pinned.connection_id)
                    if pinned.connection_id
                    else ensure_output_dir()
                )
                ontology_path = conn_dir / ontology_file
                if not ontology_path.exists():
                    err: dict[str, Any] = services.create_error_response(
                        f"Ontology file not found: {ontology_file}", "file_not_found"
                    )
                    return err
                generator = OntologyGenerator()
                await asyncio.to_thread(generator.load_from_file, str(ontology_path))
                logger.info(f"Loaded ontology from provided file: {ontology_file}")
            else:
                generator, _ = services.load_ontology_from_session(ctx)
        except ValueError as e:
            err = services.create_error_response(
                f"{e!s} - pass ontology_file parameter from generate_ontology response",
                "session_error",
            )
            return err

        try:
            if isinstance(suggestions, str):
                name_suggestions = json.loads(suggestions)
            else:
                name_suggestions = suggestions
        except json.JSONDecodeError as e:
            err = services.create_error_response(
                f"Invalid JSON in suggestions parameter: {e!s}",
                "parameter_error",
                "Ensure suggestions is valid JSON with classes, properties, and relationships arrays",
            )
            return err

        if not isinstance(name_suggestions, dict):
            err = services.create_error_response(
                "Suggestions must be a JSON object with 'classes', 'properties', and/or 'relationships' arrays",
                "parameter_error",
            )
            return err

        updated_ontology = await asyncio.to_thread(
            generator.apply_semantic_names, name_suggestions
        )

        new_ontology_filename = None
        if save_to_file:
            try:
                conn_dir = (
                    get_connection_dir(pinned.connection_id)
                    if pinned.connection_id
                    else ensure_output_dir()
                )
                # Scope the artifact family to the schema. Every other writer
                # embeds schema_safe in the filename; this one used a bare
                # "semantic" slot, so family_key() collapsed EVERY schema's
                # enriched ontology into one connection-wide family and pruning
                # deleted other schemas' files while metadata still named them.
                enriched_schema = (
                    session.current_schema
                    or session.get_last_analyzed_schema()
                    or "default"
                )
                enriched_schema_safe = enriched_schema.replace(" ", "_").replace(
                    ".", "_"
                )

                # Serialize produce -> record -> prune for this family so an
                # overlapping request cannot have its just-written ontology
                # pruned as stale.
                async with artifact_family_lock(
                    conn_dir,
                    f"ontology_{pinned.connection_id or 'default'}"
                    f"_{enriched_schema_safe}_semantic",
                ):
                    new_ontology_filename = (
                        services.get_session_safe_filename(
                            ctx, "ontology", f"{enriched_schema_safe}_semantic"
                        )
                        + ".ttl"
                    )
                    ontology_file_path = conn_dir / new_ontology_filename

                    await write_text_file(ontology_file_path, updated_ontology)

                    logger.info(f"Saved semantic ontology to: {ontology_file_path}")
                    # The session adopts the renamed ontology only if it is still
                    # on the database it was renamed for; the file itself is in
                    # that database's workspace either way.
                    if not still_connected(session, pinned):
                        return connection_changed_response(
                            services,
                            "semantic names were being applied",
                            "apply_semantic_names()",
                        )
                    previous_ontology_file = session.ontology_file
                    session.ontology_file = new_ontology_filename
                    session.ontology_enriched = True
                    session.obqc_validator = None
                    # This is now the active ontology; one loaded earlier would
                    # otherwise keep winning over it.
                    session.loaded_ontology = None
                    session.loaded_ontology_path = None

                    # Prepare OBQC's view from the enriched graph in hand, so
                    # the next query does not parse the file back.
                    if services.provides("remember_prepared_ontology"):
                        await asyncio.to_thread(
                            partial(
                                services.remember_prepared_ontology,
                                session,
                                generator.graph,
                                str(generator.base_uri),
                                path=ontology_file_path,
                            )
                        )

                    # Update workspace: mark ontology as enriched
                    if pinned.connection_id:
                        try:
                            # Same schema the artifact family is scoped to --
                            # these previously disagreed (current_schema here vs
                            # get_last_analyzed_schema below).
                            schema_name = enriched_schema
                            await update_workspace_section(
                                connection_id=pinned.connection_id,
                                output_dir=OUTPUT_DIR,
                                schema_name=schema_name,
                                section="ontology",
                                data={
                                    "ontology_file": new_ontology_filename,
                                    "enriched": True,
                                    "persisted_to_rdf": False,
                                    "generated_at": utc_now().isoformat(),
                                },
                            )
                        except Exception as e:
                            logger.warning(f"Failed to write workspace metadata: {e}")

                    # Prune only after metadata names the new file, protecting the
                    # one it referenced until now.
                    await prune_superseded_artifacts(
                        ontology_file_path,
                        protect=(
                            [previous_ontology_file] if previous_ontology_file else []
                        ),
                    )
            except Exception as e:
                logger.warning(f"Failed to save ontology to file: {e}")

        classes_updated = len(name_suggestions.get("classes", []))
        properties_updated = len(name_suggestions.get("properties", []))
        relationships_updated = len(name_suggestions.get("relationships", []))
        total_updated = classes_updated + properties_updated + relationships_updated

        await notify_client(
            ctx, f"Applied {total_updated} semantic name changes to ontology"
        )

        # Mirror the new vocabulary into GraphRAG. Without this the enrichment
        # is invisible to search: those vectors come from raw schema metadata,
        # so a user asking in the business terms just applied still matches
        # nothing. Failures here must not fail the tool -- the ontology write
        # already succeeded, and search quality is the lesser concern.
        indexed_count = 0
        index_error: str | None = None
        if session.graphrag_initialized and session.graphrag_manager is not None:
            # Only what the generator matched -- see semantic_context_entries.
            applied_names = generator.applied_semantic_names()
            try:
                manager = session.graphrag_manager
                await manager.settled()
                # Into the index of the database the names were applied to,
                # only. The awaits since the ontology was written -- the wait
                # above among them -- may have seen a connect_database, and
                # the newly connected database's index is shared by its
                # sessions.
                if not still_connected(session, pinned) or (
                    session.graphrag_manager is not manager
                ):
                    raise RuntimeError(
                        "the connection changed before the names were indexed, "
                        "so none went into the database now connected"
                    )
                for target, context_text in semantic_context_entries(applied_names):
                    manager.add_semantic_context(
                        target=target, context=context_text, source="ontology"
                    )
                    indexed_count += 1
            except Exception as e:
                index_error = str(e)
                logger.warning(f"Indexing semantic names into GraphRAG failed: {e}")

        result = "# Semantic Names Applied Successfully\n\n"
        result += f"- Classes updated: {classes_updated}\n"
        result += f"- Properties updated: {properties_updated}\n"
        result += f"- Relationships updated: {relationships_updated}\n"
        # Reviewed elements keep the names a person checked (review_ontology).
        skipped_reviewed = generator.skipped_reviewed_names()
        if skipped_reviewed:
            result += (
                f"- Left as reviewed: {', '.join(skipped_reviewed[:20])}"
                f"{' ...' if len(skipped_reviewed) > 20 else ''} (marked reviewed "
                "with review_ontology; set them to draft first to rename)\n"
            )
        # Reported independently: an error after some successes is a *partial*
        # index, and collapsing that into the count alone would present a
        # half-finished job as a finished one.
        if indexed_count:
            result += (
                f"- Indexed into GraphRAG: {indexed_count} "
                "(searchable via graphrag_search)\n"
            )
        if index_error:
            result += (
                f"- GraphRAG indexing failed after {indexed_count} "
                f"entr{'y' if indexed_count == 1 else 'ies'}: {index_error} "
                "(ontology was updated successfully; re-run to index the rest)\n"
            )
        if new_ontology_filename:
            result += f"\n## ontology_file: {new_ontology_filename}\n"
            result += f"\nThe ontology file '{new_ontology_filename}' has been saved and is now the active ontology in session context.\n"

        # Auto-persist to Oxigraph to avoid returning the full TTL
        persisted = False
        if OXIGRAPH_AVAILABLE and services.get_oxigraph_store is not None:
            try:
                store = services.get_oxigraph_store(ctx)
                if store:
                    session = services.get_session_data(ctx)
                    schema_name = (
                        session.current_schema
                        or session.get_last_analyzed_schema()
                        or "default"
                    )
                    # The graph the active ontology was loaded into, which a
                    # generate_ontology(graph_uri=...) may have chosen.
                    graph_uri = session.ontology_graph_uri or schema_graph_uri(
                        schema_name
                    )
                    triple_count = store.load_ontology(
                        updated_ontology, graph_uri, schema_name
                    )
                    session.ontology_graph_uri = graph_uri
                    result += f"\nPersisted to Oxigraph: {triple_count:,} triples in <{graph_uri}>"
                    result += f"\nToken savings: ~{len(updated_ontology) // 4} tokens saved by auto-persisting to RDF store!"
                    result += '\nUse query_sparql() to explore or download_artifact(artifact_type="ontology") to get the TTL file.'
                    persisted = True
            except Exception as e:
                logger.warning(
                    f"Auto-persist semantic ontology to Oxigraph failed: {e}"
                )

        if not persisted:
            # Without Oxigraph, return a minimal graph summary instead of full TTL
            result += await asyncio.to_thread(
                _build_minimal_graph_summary, updated_ontology
            )

        return result

    except Exception as e:
        logger.error(f"Error applying semantic names: {e}")
        err = services.create_error_response(
            f"Failed to apply semantic names: {e!s}", "internal_error"
        )
        return err
