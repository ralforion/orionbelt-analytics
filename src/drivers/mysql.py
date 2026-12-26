# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""MySQL database driver.

Supports MySQL 8.0+ and MariaDB 10.5+.
MySQL 5.7 reached EOL in October 2023 and is not supported.
"""

import logging
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote_plus

from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError, OperationalError, SQLAlchemyError
from sqlalchemy.pool import QueuePool

from ..client_name import CLIENT_NAME
from ..constants import (
    CONNECTION_TIMEOUT,
    DEFAULT_SAMPLE_LIMIT,
    MAX_SAMPLE_LIMIT,
    MIN_SAMPLE_LIMIT,
    MYSQL_SYSTEM_SCHEMAS,
)
from ..database_manager import ColumnInfo, TableInfo
from ..result_limits import fetch_bounded
from ..security import (
    SecureCredentialManager,
    SecurityLevel,
    audit_log_security_event,
    identifier_validator,
)
from ..serialization import serialize_rows
from ..sql_build import names_except, plain, sample_rows, table_path
from .base import DatabaseDriver
from .reflection import column_fk_entries, reflect_tables

logger = logging.getLogger(__name__)


class MySQLDriver(DatabaseDriver):
    """MySQL-specific database operations."""

    db_type = "mysql"

    def __init__(self, pool_size: int = 5, max_overflow: int = 10):
        self.engine: Engine | None = None
        self.metadata: MetaData | None = None
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self._credential_manager = SecureCredentialManager()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connect(self, **params: Any) -> bool:
        """Connect to MySQL 8.0+ or MariaDB 10.5+.

        Expected params: host, port, database, username, password, charset (optional).

        Note: MySQL 5.7 reached EOL in October 2023 and is not supported.
        """
        host = params["host"]
        port = params["port"]
        database = params["database"]
        username = params["username"]
        password = params["password"]
        charset = params.get("charset", "utf8mb4")

        try:
            if not all([host, port, database, username]):
                logger.error("Missing required MySQL connection parameters")
                return False

            if not identifier_validator.validate_identifier(database):
                audit_log_security_event(
                    "invalid_identifier_attempt",
                    {"identifier": database[:50]},
                    SecurityLevel.MEDIUM,
                )
                logger.error(f"Invalid database name: {database}")
                return False

            safe_username = quote_plus(username)
            safe_password = quote_plus(password)
            connection_string = f"mysql+pymysql://{safe_username}:{safe_password}@{host}:{port}/{database}?charset={charset}"

            self.engine = create_engine(
                connection_string,
                poolclass=QueuePool,
                pool_size=self._pool_size,
                max_overflow=self._max_overflow,
                pool_timeout=CONNECTION_TIMEOUT,
                pool_pre_ping=True,
                pool_recycle=3600,
                echo=False,
                connect_args={
                    "connect_timeout": CONNECTION_TIMEOUT,
                    # A connection attribute, shown in
                    # performance_schema.session_connect_attrs.
                    "program_name": CLIENT_NAME,
                },
            )
            self.metadata = MetaData()

            # Initialize encryption
            try:
                if not self._credential_manager._cipher:
                    key_material = f"{host}:{database}:{username}"
                    self._credential_manager._initialize_encryption(key_material)
                logger.info(
                    f"MySQL connection established successfully to {host}:{port}/{database}"
                )
            except Exception as e:
                logger.warning(f"Could not initialize credential encryption: {e}")

            # Test connection
            with self.engine.connect() as conn:
                result = conn.execute(text("SELECT 1"))
                result.fetchone()

            logger.info(f"Connected to MySQL database: {database} at {host}:{port}")
            return True

        except (SQLAlchemyError, OperationalError, DatabaseError) as e:
            logger.error(
                f"Failed to connect to MySQL {host}:{port}/{database}: "
                f"{type(e).__name__}: {e}"
            )
            self.engine = None
            return False
        except Exception as e:
            logger.error(
                f"Unexpected error connecting to MySQL: {type(e).__name__}: {e}"
            )
            self.engine = None
            return False

    # ------------------------------------------------------------------
    # Schema introspection
    # ------------------------------------------------------------------

    def get_schemas(self) -> list[str]:
        query = text(
            names_except(
                "mysql",
                "SCHEMA_NAME",
                table_path(plain("information_schema"), plain("SCHEMATA")),
                MYSQL_SYSTEM_SCHEMAS,
            )
        )
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                result = conn.execute(query)
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get schemas: {e}")
            return []

    def get_tables(self, schema_name: str | None = None) -> list[str]:
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                if schema_name:
                    query = text("""
                        SELECT TABLE_NAME
                        FROM information_schema.TABLES
                        WHERE TABLE_SCHEMA = :schema_name
                        AND TABLE_TYPE = 'BASE TABLE'
                        ORDER BY TABLE_NAME
                    """)
                    result = conn.execute(query, {"schema_name": schema_name})
                else:
                    query = text("""
                        SELECT TABLE_NAME
                        FROM information_schema.TABLES
                        WHERE TABLE_TYPE = 'BASE TABLE'
                        ORDER BY TABLE_NAME
                    """)
                    result = conn.execute(query)
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get tables: {e}")
            return []

    def get_views(self, schema_name: str | None = None) -> dict[str, str | None]:
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                if schema_name:
                    query = text("""
                        SELECT TABLE_NAME, VIEW_DEFINITION
                        FROM information_schema.VIEWS
                        WHERE TABLE_SCHEMA = :schema_name
                        ORDER BY TABLE_NAME
                    """)
                    result = conn.execute(query, {"schema_name": schema_name})
                else:
                    query = text("""
                        SELECT TABLE_NAME, VIEW_DEFINITION
                        FROM information_schema.VIEWS
                        WHERE TABLE_SCHEMA NOT IN
                              ('mysql', 'sys', 'performance_schema', 'information_schema')
                        ORDER BY TABLE_NAME
                    """)
                    result = conn.execute(query)
                return {row[0]: row[1] for row in result.fetchall()}
        except SQLAlchemyError as e:
            logger.error(f"Failed to get views: {e}")
            return {}

    def analyze_tables(
        self, table_names: list[str], schema_name: str | None = None
    ) -> dict[str, TableInfo]:
        """Reflect the whole batch in one pass, falling back to one at a time.

        Args:
            table_names: Tables to analyze.
            schema_name: Schema they live in, or None for the default.

        Returns:
            The metadata by table name, without the tables that could not be
            read.
        """
        if not table_names or self.engine is None:
            return super().analyze_tables(table_names, schema_name)
        try:
            analyzed = reflect_tables(
                self.engine, table_names, schema_name, schema_name or ""
            )
        except Exception as e:
            logger.warning(
                f"Schema-wide reflection failed ({e}); reflecting one table at a time"
            )
            return super().analyze_tables(table_names, schema_name)
        self._mark_star_columns(analyzed.values(), schema_name)
        return analyzed

    def _mark_star_columns(
        self,
        tables: Iterable[TableInfo],
        schema_name: str | None,
        table_name: str | None = None,
    ) -> None:
        """Record of each column of *tables* whether ``SELECT *`` returns it.

        MySQL 8.0.23 and MariaDB 10.3 leave an INVISIBLE column out of
        ``*``, which the inspector does not tell apart. Not known (None) of a
        column the catalog does not list, and of all when it cannot be read.

        Args:
            tables: The tables, as reflected.
            schema_name: Their schema, or None for the connection's database.
            table_name: The one table asked about, or None for the schema.
        """
        shown: dict[tuple[str, str], bool] | None = None
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                rows = conn.execute(
                    text("""
                        SELECT TABLE_NAME, COLUMN_NAME, EXTRA
                        FROM information_schema.COLUMNS
                        WHERE TABLE_SCHEMA = COALESCE(:schema_name, DATABASE())
                          AND (:table_name IS NULL OR TABLE_NAME = :table_name)
                    """),
                    {"schema_name": schema_name, "table_name": table_name},
                ).fetchall()
            shown = {
                (str(table), str(column).lower()): "INVISIBLE"
                not in str(extra or "").upper()
                for table, column, extra in rows
            }
        except Exception as e:
            # A table must not be lost over what * returns.
            logger.warning(f"Could not tell which columns * returns: {e}")
        for table in tables:
            for column in table.columns:
                column.in_star = (
                    None
                    if shown is None
                    else shown.get((table.name, column.name.lower()))
                )

    def analyze_table(
        self, table_name: str, schema_name: str | None = None
    ) -> TableInfo | None:
        try:
            assert self.engine is not None
            with self.engine.connect():
                inspector = inspect(self.engine)

                if schema_name:
                    if not inspector.has_table(table_name, schema=schema_name):
                        logger.error(f"Table {schema_name}.{table_name} not found")
                        return None
                    table_columns = inspector.get_columns(
                        table_name, schema=schema_name
                    )
                    table_pk = inspector.get_pk_constraint(
                        table_name, schema=schema_name
                    )
                    table_fks = inspector.get_foreign_keys(
                        table_name, schema=schema_name
                    )
                else:
                    if not inspector.has_table(table_name):
                        logger.error(f"Table {table_name} not found")
                        return None
                    table_columns = inspector.get_columns(table_name)
                    table_pk = inspector.get_pk_constraint(table_name)
                    table_fks = inspector.get_foreign_keys(table_name)

                primary_keys = (
                    table_pk.get("constrained_columns", []) if table_pk else []
                )
                primary_keys_upper = [pk.upper() for pk in primary_keys]

                logger.info(
                    f"Table {schema_name}.{table_name}: PKs={primary_keys}, "
                    f"FKs={len(table_fks)} constraints"
                )
                if table_fks:
                    for fk in table_fks:
                        logger.info(f"  FK: {fk}")

                columns = []
                foreign_keys: list[dict[str, Any]] = []
                for col_info in table_columns:
                    column_name = col_info["name"]
                    is_pk = column_name.upper() in primary_keys_upper

                    fk_entries = column_fk_entries(column_name, table_fks)
                    foreign_keys.extend(fk_entries)
                    # A column in several keys names the first on the column itself.
                    is_fk = bool(fk_entries)
                    fk_table = fk_entries[0]["referenced_table"] if fk_entries else None
                    fk_column = (
                        fk_entries[0]["referenced_column"] if fk_entries else None
                    )

                    columns.append(
                        ColumnInfo(
                            name=column_name,
                            data_type=str(col_info["type"]),
                            is_nullable=col_info["nullable"],
                            is_primary_key=is_pk,
                            is_foreign_key=is_fk,
                            foreign_key_table=fk_table,
                            foreign_key_column=fk_column,
                            comment=col_info.get("comment"),
                        )
                    )

                table = TableInfo(
                    name=table_name,
                    schema=schema_name or "",
                    columns=columns,
                    primary_keys=primary_keys,
                    foreign_keys=foreign_keys,
                    comment=None,
                    row_count=None,
                    sample_data=None,
                )
                self._mark_star_columns([table], schema_name, table_name)
                return table

        except SQLAlchemyError as e:
            logger.error(f"Failed to analyze table {table_name}: {e}")
            return None

    # ------------------------------------------------------------------
    # Query validation & execution
    # ------------------------------------------------------------------

    def validate_sql_syntax(
        self, sql_query: str, validation_result: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                # Use EXPLAIN for MySQL syntax validation
                explain_sql = f"EXPLAIN {sql_query}"
                try:
                    conn.execute(text(explain_sql))
                    validation_result["is_valid"] = True
                except Exception as explain_error:
                    error_msg = str(explain_error)
                    validation_result["database_error"] = error_msg
                    validation_result["error"] = f"MySQL syntax error: {error_msg}"
                    validation_result["error_type"] = "syntax_error"

                    if (
                        "table" in error_msg.lower()
                        and "doesn't exist" in error_msg.lower()
                    ):
                        validation_result["suggestions"].append(
                            "Check table/column names - they may not exist or may need proper schema qualification"
                        )
                    elif "syntax" in error_msg.lower() or "error" in error_msg.lower():
                        validation_result["suggestions"].append(
                            "Review SQL syntax - check for missing commas, parentheses, or keywords"
                        )
                    elif "access denied" in error_msg.lower():
                        validation_result["suggestions"].append(
                            "Insufficient permissions to access the specified tables"
                        )
        except Exception as conn_error:
            validation_result["error"] = (
                f"Database connection error during validation: {conn_error}"
            )
            validation_result["error_type"] = "connection_error"

        return validation_result

    def execute_sql_query(self, sql_query: str, limit: int = 1000) -> dict[str, Any]:
        """Execute query - delegated from DatabaseManager which handles validation."""
        import time as time_mod

        result_data: dict[str, Any] = {
            "success": False,
            "data": [],
            "columns": [],
            "row_count": 0,
            "execution_time_ms": None,
            "error": None,
            "error_type": None,
            "warnings": [],
            "query_plan": None,
            "limit_applied": False,
        }

        try:
            start_time = time_mod.time()
            db_type = self.db_type.upper()

            assert self.engine is not None
            with self.engine.connect() as conn:
                logger.info(f"🐬 {db_type} SQL QUERY: {sql_query}")
                # The query runs in a read-only transaction, so whatever the
                # parsed gate cannot see -- a stored function that writes,
                # say -- MySQL refuses itself. START TRANSACTION rather than
                # SET TRANSACTION: it is valid whether or not the driver has
                # already opened a transaction, and the connection rolls back
                # on close either way.
                conn.execute(text("START TRANSACTION READ ONLY"))
                result = conn.execute(text(sql_query))

                try:
                    if result.returns_rows:
                        result_data["columns"] = list(result.keys())
                        try:
                            raw_rows, truncated = fetch_bounded(result, limit)
                            result_data["truncated"] = truncated
                        except Exception as fetch_error:
                            logger.error(f"Error fetching results: {fetch_error}")
                            try:
                                result.close()
                            except Exception as close_error:
                                # Swallowed on purpose: a cursor-close failure must never
                                # mask the real error being raised. Logged so it stays
                                # diagnosable instead of vanishing.
                                logger.debug(
                                    f"Ignoring cursor close failure: {close_error}"
                                )
                            raise

                        result_data["data"] = serialize_rows(
                            raw_rows, result_data["columns"]
                        )
                        result_data["row_count"] = len(result_data["data"])
                    else:
                        result_data["row_count"] = getattr(result, "rowcount", 0)
                finally:
                    try:
                        result.close()
                    except Exception as close_error:
                        # Swallowed on purpose: a cursor-close failure must never
                        # mask the real error being raised. Logged so it stays
                        # diagnosable instead of vanishing.
                        logger.debug(f"Ignoring cursor close failure: {close_error}")

                end_time = time_mod.time()
                result_data["execution_time_ms"] = round(
                    (end_time - start_time) * 1000, 2
                )
                result_data["success"] = True
                logger.info(
                    f"SQL query executed: {result_data['row_count']} rows "
                    f"in {result_data['execution_time_ms']}ms"
                )

        except SQLAlchemyError as e:
            result_data["error"] = str(e)
            result_data["error_type"] = "execution_error"
            logger.error(f"SQL execution failed: {e}")
        except Exception as e:
            result_data["error"] = f"Unexpected execution error: {e!s}"
            result_data["error_type"] = "internal_error"
            logger.error(f"Unexpected SQL execution error: {e}")

        return result_data

    def sample_table_data(
        self,
        table_name: str,
        schema_name: str | None = None,
        limit: int = DEFAULT_SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or limit < MIN_SAMPLE_LIMIT:
            limit = DEFAULT_SAMPLE_LIMIT
        elif limit > MAX_SAMPLE_LIMIT:
            limit = MAX_SAMPLE_LIMIT
            logger.warning(f"Sample limit capped at {MAX_SAMPLE_LIMIT}")

        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                query_str = sample_rows("mysql", limit, schema_name, table_name)
                logger.info(f"🐬 {self.db_type.upper()} SQL QUERY: {query_str} ")
                result = conn.execute(text(query_str))
                columns = list(result.keys())
                return serialize_rows(result.fetchall(), columns)

        except (SQLAlchemyError, ValueError) as e:
            logger.error(
                f"Failed to sample data from {table_name}: {type(e).__name__}: {e}"
            )
            return []
        except Exception as e:
            logger.error(
                f"Unexpected error sampling {table_name}: {type(e).__name__}: {e}"
            )
            return []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def test_connection(self) -> bool:
        if not self.engine:
            return False
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                return True
        except Exception as e:
            logger.warning(f"Connection health check failed: {e}")
            return False

    def disconnect(self) -> None:
        if self.engine:
            self.engine.dispose()
            self.engine = None
            self.metadata = None
            logger.info("MySQL connection closed")
