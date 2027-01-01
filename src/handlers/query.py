# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""SQL validation and execution handler implementations."""

import logging
from typing import Any

import mcp.types as mcp_types
from fastmcp import Context

from ..async_utils import run_db
from ..exceptions import (
    ConnectionBusyError,
    ConnectionError,
    ParameterError,
    ValidationError,
)
from ..handler_context import HandlerContext
from ..utils import notify_client
from .confirmation import Confirmation, ask_to_confirm
from .connection_scope import (
    PinnedConnection,
    connection_changed_response,
    pin_connection,
    still_connected,
)

logger = logging.getLogger(__name__)


async def _obqc_validator(
    ctx: Context,
    services: "HandlerContext",
    db_manager: Any = None,
    pinned: PinnedConnection | None = None,
) -> Any:
    """The session's validator, built off the event loop when it has to be.

    Building one on a cache miss parses the ontology -- 709 ms at 300 tables --
    which the synchronous getter does on the loop. The asynchronous one does it
    in a worker; callers that only supply the synchronous one still work.

    On DuckDB the validator is first told which columns are 128-bit integers,
    once per connection: an ontology built before discovery kept their names
    calls them INTEGER, and a HUGEINT and a UHUGEINT compare as DOUBLE. The
    answer is kept only if the session is still on the connection it came
    from once the lookup returns. On every database it is told which one it
    is, since a name may state another's table.

    Args:
        ctx: FastMCP request context.
        services: Request-scoped services.
        db_manager: The session's database, to ask about its integers.
        pinned: The connection the call was made on.

    Returns:
        The validator, or None when the session has no ontology.
    """
    if services.provides("aget_session_obqc_validator"):
        validator = await services.aget_session_obqc_validator(ctx)
    else:
        validator = services.get_session_obqc_validator(ctx)
    db_type = (getattr(db_manager, "connection_info", None) or {}).get("type")
    connection = pinned.connection_id if pinned is not None else None
    if (
        validator is not None
        and db_type == "duckdb"
        and getattr(validator, "needs_wide_integers", lambda _c=None: False)(connection)
    ):
        columns = await run_db(db_manager.wide_integer_columns)
        # The lookup took a while: a session now on another connection would
        # take the last database's columns for its own.
        if pinned is None or still_connected(services.get_session_data(ctx), pinned):
            validator.note_wide_integers(columns, connection)
    if validator is not None and hasattr(validator, "note_catalog"):
        name = getattr(db_manager, "current_catalog", lambda: None)()
        validator.note_catalog(name if isinstance(name, str) else None)
    return validator


async def validate_sql_syntax(
    ctx: Context,
    sql_query: str,
    services: "HandlerContext",
) -> dict[str, Any]:
    """Validate SQL syntax, security, and fan-trap risks before execution.

    Args:
        ctx: FastMCP context
        sql_query: SQL SELECT statement to validate
        get_session_db_manager: Function to get session db manager
        get_session_obqc_validator: Function to get OBQC validator
    """
    try:
        # The database checks the syntax and the ontology judges the meaning;
        # both must be the same connection's. Pinned before either is read.
        pinned = pin_connection(services.get_session_data(ctx))
        db_manager = services.get_session_db_manager(ctx)

        if not db_manager.has_engine():
            return {
                "is_valid": False,
                "error": "No database connection established. Cannot perform full validation without schema information.",
                "error_type": "connection_error",
                "suggestions": [
                    "Use connect_database tool first to enable comprehensive validation",
                    "Basic syntax validation can still be performed, but schema validation requires a connection",
                ],
                "warnings": [
                    "Schema-level validation disabled without database connection"
                ],
                "database_dialect": "unknown",
            }

        if not sql_query or not sql_query.strip():
            return {
                "is_valid": False,
                "error": "SQL query cannot be empty.",
                "error_type": "parameter_error",
                "suggestions": [
                    "Provide a valid SELECT statement or schema introspection query"
                ],
                "database_dialect": "unknown",
            }

        validation_result: dict[str, Any] = await run_db(
            db_manager.validate_sql_syntax, sql_query.strip()
        )

        if "warnings" not in validation_result:
            validation_result["warnings"] = []
        if "suggestions" not in validation_result:
            validation_result["suggestions"] = []

        # OBQC validation
        obqc_validator = await _obqc_validator(ctx, services, db_manager, pinned)
        if not still_connected(services.get_session_data(ctx), pinned):
            return {
                "is_valid": False,
                **connection_changed_response(
                    services, "the query was being validated", "validate_sql_syntax()"
                ),
            }
        if obqc_validator:
            db_type = db_manager.connection_info.get("type", "postgresql")
            obqc_result = obqc_validator.validate(sql_query.strip(), dialect=db_type)

            validation_result.update(obqc_result.to_dict())

            if not obqc_result.is_valid:
                validation_result["is_valid"] = False
                if not validation_result.get("error"):
                    validation_result["error"] = (
                        "OBQC validation failed - see obqc_issues for details"
                    )
                validation_result["error_type"] = (
                    validation_result.get("error_type") or "obqc_error"
                )

            for issue in obqc_result.issues:
                if issue.severity.value == "warning":
                    msg = f"[OBQC] {issue.message}"
                    if issue.suggestion:
                        msg += f" - {issue.suggestion}"
                    validation_result["warnings"].append(msg)
                elif issue.severity.value == "error" and issue.suggestion:
                    validation_result["suggestions"].append(
                        f"[OBQC] {issue.suggestion}"
                    )

            if obqc_result.fan_trap_risk:
                validation_result["warnings"].append(
                    "[OBQC] FAN-TRAP RISK: Query aggregates across multiple 1:many relationships"
                )
                validation_result["suggestions"].append(
                    "Consider UNION ALL pattern: aggregate each fact table separately, then combine"
                )

            logger.debug(
                f"OBQC validation: valid={obqc_result.is_valid}, issues={len(obqc_result.issues)}"
            )
        else:
            validation_result["obqc_valid"] = None
            validation_result["obqc_issues"] = []
            validation_result["warnings"].append(
                "OBQC validation skipped - no ontology loaded. "
                "Use generate_ontology or load_my_ontology for semantic validation."
            )

        if validation_result.get("is_valid"):
            logger.info(
                f"SQL validation successful: {sql_query[:100]}{'...' if len(sql_query) > 100 else ''}"
            )
            validation_result["next_tool"] = "execute_sql_query"
            await notify_client(
                ctx, "SQL validation passed; next call should be execute_sql_query"
            )
        else:
            logger.info(
                f"SQL validation failed: {validation_result.get('error', 'Unknown validation error')}"
            )
            await notify_client(
                ctx,
                "SQL validation failed; fix the query and try validate_sql_syntax again",
            )

        return validation_result

    except ConnectionBusyError as e:
        logger.info(f"Refused a validation on a busy connection: {e}")
        return {"is_valid": False, **e.to_response()}

    except Exception as e:
        logger.error(f"SQL validation error: {e}")
        return {
            "is_valid": False,
            "error": f"Validation system error: {e!s}",
            "error_type": "internal_error",
            "suggestions": [
                "Check if the database connection is stable",
                "Verify the SQL query contains valid UTF-8 characters",
                "Try breaking down complex queries into smaller parts",
            ],
            "database_dialect": "unknown",
        }


def _fan_out_question(obqc_result: Any) -> str:
    """The question put to the user when the model overrides a fan-trap block."""
    findings = [
        issue.message
        for issue in obqc_result.issues
        if getattr(issue.issue_type, "name", "") == "FAN_TRAP_DETECTED"
    ]
    detail = " ".join(findings) if findings else "See obqc_fan_trap for the tables."
    return (
        "This query aggregates across a one-to-many join, so its totals will be "
        "inflated: rows are counted once per matching row on the many side. "
        f"{detail} The assistant asked to run it anyway. Run it and accept "
        "inflated totals?"
    )


async def execute_sql_query(
    ctx: Context,
    sql_query: str,
    limit: int,
    checklist_completed: bool | str,
    query_intent: str | None,
    services: "HandlerContext",
    allow_fan_out: bool | str = False,
) -> dict[str, Any] | mcp_types.InputRequiredResult:
    """Execute SQL query with built-in validation and fan-trap protection.

    Args:
        ctx: FastMCP context
        sql_query: SQL SELECT statement
        limit: Maximum rows to return
        checklist_completed: Pre-execution checklist confirmation
        query_intent: Natural language query description
        allow_fan_out: Run the query even if OBQC finds a fan-trap. The finding
            is still reported, as a warning rather than a blocking error.
        get_session_data: Function to get session data
        get_session_db_manager: Function to get session db manager
        get_session_obqc_validator: Function to get OBQC validator
        create_error_response: Error response helper
    """
    try:
        if isinstance(checklist_completed, str):
            checklist_completed = checklist_completed.lower() in ("true", "1", "yes")
        if isinstance(allow_fan_out, str):
            allow_fan_out = allow_fan_out.lower() in ("true", "1", "yes")

        # Structured fan-trap verdict, carried onto every response this tool
        # returns, so a caller reading fields never needs a special case for
        # the paths that bail out early. "evaluated" separates "checked and
        # clean" from "never checked" -- without it, a query run with no
        # ontology loaded reported detected=false and read as a clean bill of
        # health.
        fan_trap_report: dict[str, Any] = {
            "evaluated": False,
            "detected": False,
            # Nothing was checked, so nothing blocked on this account.
            "blocking": False,
            "findings": [],
        }

        def _with_verdict(response: dict[str, Any]) -> dict[str, Any]:
            response["obqc_fan_trap"] = fan_trap_report
            return response

        # The query runs on this manager and is judged by the session's
        # ontology, and those two must belong to the same connection. Building
        # the validator can await; a reconnect meanwhile would pair the old
        # database with the new session's ontology -- or with none, which skips
        # OBQC and lets a fan trap that should block run. Pinned before either
        # is read, and checked once the validator is in hand.
        pinned = pin_connection(services.get_session_data(ctx))
        db_manager = services.get_session_db_manager(ctx)

        if not db_manager.has_engine():
            return _with_verdict(
                ConnectionError(
                    "No database connection established. Please use connect_database tool first to establish a connection to PostgreSQL, Snowflake, or Dremio.",
                    details="Available connection methods: connect_database('postgresql'), connect_database('snowflake'), connect_database('dremio')",
                ).to_response()
            )

        if limit <= 0 or limit > 5000:
            return _with_verdict(
                ParameterError(
                    f"Invalid limit value '{limit}'. Must be between 1 and 5000.",
                    details="Use a reasonable limit to prevent memory exhaustion while allowing comprehensive analysis.",
                ).to_response()
            )

        if not sql_query or not sql_query.strip():
            return _with_verdict(
                ParameterError(
                    "SQL query cannot be empty.",
                    details="Provide a valid SELECT statement or schema introspection query.",
                ).to_response()
            )

        if not checklist_completed:
            return _with_verdict(
                ValidationError(
                    "ERROR: PRE-EXECUTION CHECKLIST NOT COMPLETED.\nSee tool description for required steps.",
                    details="You must complete the pre-execution checklist before executing SQL queries. Review the tool documentation for required steps.",
                ).to_response()
            )

        # OBQC validation (fan-trap detection, ontology-aware checks)
        obqc_warnings = []
        session = services.get_session_data(ctx)
        obqc_validator = await _obqc_validator(ctx, services, db_manager, pinned)
        if not still_connected(session, pinned):
            # Refused, not run: neither pairing is safe. The old manager with
            # the new ontology checks the wrong schema, and with no ontology it
            # checks nothing at all.
            return _with_verdict(
                connection_changed_response(
                    services, "the query was being checked", "execute_sql_query()"
                )
            )
        if obqc_validator:
            db_type = db_manager.connection_info.get("type", "postgresql")
            obqc_result = obqc_validator.validate(
                sql_query.strip(), dialect=db_type, allow_fan_out=allow_fan_out
            )

            # allow_fan_out is the *model's* override of a finding that would
            # have blocked. Whether inflated totals are acceptable is for the
            # person reading them to say, so they are asked where they can be.
            # The validation itself stays what it is: deterministic, and
            # unchanged by the answer. A "no" simply withdraws the override.
            fan_out_accepted_by_user = False
            fan_out_declined_by_user = False
            if obqc_result.fan_trap_overridden:
                # getattr: the session here may be a stand-in without one.
                asked_about = getattr(session, "connection_id", None)
                outcome = await ask_to_confirm(
                    ctx,
                    key="execute_sql_query.allow_fan_out",
                    message=_fan_out_question(obqc_result),
                    field_title="Yes, run it and accept inflated totals",
                    scope=asked_about,
                )
                if isinstance(outcome, mcp_types.InputRequiredResult):
                    return outcome
                # The question was asked about one database. Accepting inflated
                # totals there says nothing about another one, whose tables and
                # cardinalities are different.
                if getattr(session, "connection_id", None) != asked_about:
                    logger.warning(
                        "Session changed connection while the fan-trap question "
                        "was pending; not accepting the override"
                    )
                    outcome = Confirmation.STALE
                fan_out_accepted_by_user = outcome is Confirmation.CONFIRMED
                if outcome in (Confirmation.DECLINED, Confirmation.STALE):
                    fan_out_declined_by_user = True
                    obqc_result = obqc_validator.validate(
                        sql_query.strip(), dialect=db_type, allow_fan_out=False
                    )

            fan_trap_report = obqc_result.to_dict()["obqc_fan_trap"]

            if not obqc_result.is_valid:
                error_details = []
                if fan_out_declined_by_user:
                    error_details.append(
                        "The user was asked and declined to run this with "
                        "allow_fan_out. Do not retry the override -- restructure "
                        "the query so each measure is aggregated before the join "
                        "(see skill://fan-trap-prevention/SKILL.md)."
                    )
                for issue in obqc_result.issues:
                    detail = issue.message
                    if issue.suggestion:
                        detail += f" — {issue.suggestion}"
                    error_details.append(detail)
                return {
                    "success": False,
                    "data": [],
                    "columns": [],
                    "row_count": 0,
                    "execution_time_ms": None,
                    "error": "OBQC validation failed",
                    "error_type": "obqc_error",
                    "obqc_issues": error_details,
                    "fan_trap_risk": obqc_result.fan_trap_risk,
                    "obqc_fan_trap": fan_trap_report,
                    "warnings": [],
                    "query_plan": None,
                    "limit_applied": False,
                }

            for issue in obqc_result.issues:
                if issue.severity.value == "warning":
                    msg = f"[OBQC] {issue.message}"
                    if issue.suggestion:
                        msg += f" — {issue.suggestion}"
                    obqc_warnings.append(msg)

            if obqc_result.fan_trap_overridden:
                # Only when allow_fan_out actually downgraded a blocking
                # finding. Keyed off fan_trap_risk, this also fired for
                # findings that never block, telling a caller who passed
                # nothing that they had accepted a risk.
                accepted_by = (
                    "accepted by the user"
                    if fan_out_accepted_by_user
                    else "accepted via allow_fan_out"
                )
                obqc_warnings.append(
                    f"[OBQC] FAN-TRAP RISK {accepted_by}: aggregates "
                    "read across a 1:many join and are inflated. See "
                    "obqc_fan_trap for the tables involved."
                )

            logger.debug(
                f"OBQC validation: valid={obqc_result.is_valid}, "
                f"issues={len(obqc_result.issues)}"
            )

        # No GraphRAG retrieval here. Executing a statement used to embed an
        # intent and search the vector store first, then use the result for one
        # log line and discard it: nothing read it, not the executor and not
        # OBQC. Retrieval belongs to graphrag_query_context, where it informs
        # writing a query rather than running one.

        result: dict[str, Any] = await run_db(
            db_manager.execute_sql_query, sql_query.strip(), limit
        )

        # Merge OBQC warnings into result
        if obqc_warnings:
            existing_warnings = result.get("warnings", [])
            result["warnings"] = existing_warnings + obqc_warnings

        # Always present, so "no fan-trap" is an answer the caller can read
        # rather than the absence of a sentence in warnings.
        result["obqc_fan_trap"] = fan_trap_report

        if result.get("success"):
            logger.info(
                f"SQL query executed successfully: {result.get('row_count', 0)} rows returned in {result.get('execution_time_ms', 0)}ms"
            )
            row_count = result.get("row_count", 0)
            rows = result.get("data")
            # Kept for generate_chart(result_id=...), which then reads the rows
            # here instead of having the model copy them back. getattr: the
            # session may be a stand-in without a cache.
            results_cache = getattr(session, "query_results", None)
            if rows and results_cache is not None:
                result["result_id"] = results_cache.put(
                    rows, list(result.get("columns") or [])
                )
            if row_count > 0:
                await notify_client(
                    ctx, f"SQL query executed successfully with {row_count} rows"
                )
            else:
                await notify_client(
                    ctx, "SQL query executed successfully but returned no rows"
                )
        else:
            logger.warning(
                f"SQL query execution failed: {result.get('error', 'Unknown error')}"
            )
            await notify_client(
                ctx, "SQL query execution failed; review error and try again"
            )

        return result

    except ConnectionBusyError as e:
        # Not a system failure: the connection is working, and busy. Say so,
        # with what to do, rather than as an internal error.
        logger.info(f"Refused a query on a busy connection: {e}")
        busy: dict[str, Any] = e.to_response()
        busy["obqc_fan_trap"] = {
            "evaluated": False,
            "detected": False,
            "blocking": False,
            "findings": [],
        }
        return busy

    except Exception as e:
        logger.error(f"Critical error in SQL execution: {e}")
        err: dict[str, Any] = services.create_error_response(
            f"Internal server error during SQL execution: {e!s}",
            "internal_error",
            "This may indicate a system-level issue. Please check server logs and try again.",
        )
        # The failure may have happened before, during or after validation, so
        # the honest verdict here is "not evaluated".
        err["obqc_fan_trap"] = {
            "evaluated": False,
            "detected": False,
            "blocking": False,
            "findings": [],
        }
        return err
