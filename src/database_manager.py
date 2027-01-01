# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Database connection and schema analysis manager.

Orchestrates database operations by delegating to database-specific drivers
while managing cross-cutting concerns: caching, credentials, reconnection,
connection pooling configuration, and security validation.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DatabaseError, OperationalError

from .config import resolve_db_max_queued_calls, resolve_metadata_cache_ttl
from .constants import DB_SQLGLOT_DIALECTS, DEFAULT_SAMPLE_LIMIT, IDENTIFIER_PATTERN
from .result_limits import apply_row_limit, effective_row_limit
from .security import (
    SecureCredentialManager,
    SecurityLevel,
    analyze_sql_statement,
    audit_log_security_event,
    identifier_validator,
    sql_validator,
)

logger = logging.getLogger(__name__)

#: Rows read per table to infer how its date-like columns write dates.
DATE_FORMAT_SAMPLE_ROWS = 200


# ---------------------------------------------------------------------------
# Data classes (imported by many modules - must stay here)
# ---------------------------------------------------------------------------


@dataclass
class ColumnInfo:
    """Information about a database column."""

    name: str
    data_type: str
    is_nullable: bool
    is_primary_key: bool
    is_foreign_key: bool
    foreign_key_table: str | None = None
    foreign_key_column: str | None = None
    comment: str | None = None
    # How a text or integer column writes the dates it holds, as a strftime
    # format ("%Y%m%d"), when sampling showed one; None when it holds no
    # dates, or they could not be read unambiguously. See date_formats.py.
    date_format: str | None = None
    # Whether SELECT * returns it: ClickHouse leaves out MATERIALIZED, ALIAS
    # and EPHEMERAL columns, MySQL and MariaDB INVISIBLE ones. None when that
    # is not known, which leaves where a star puts each of its table's
    # columns unknown (oba:columnOrdinal, oba:starColumnCount).
    in_star: bool | None = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ColumnInfo":
        """Deserialize a ColumnInfo from a dict (e.g. saved schema JSON).

        Keys it has no field for are dropped: the saved schema also reports
        what a column's name says (personal_data). A dict that does not say
        whether SELECT * returns the column was saved before that was
        recorded, so it is not known.

        Args:
            data: Dict with keys matching ColumnInfo fields.

        Returns:
            ColumnInfo instance
        """
        known = {f.name for f in fields(cls)}
        return cls(**{"in_star": None, **{k: v for k, v in data.items() if k in known}})


@dataclass
class ViewInfo:
    """A database view and the SQL that defines it.

    Deliberately not a :class:`TableInfo`. Views are excluded from the
    ontology -- a view pre-joins its sources, so an OWL class for it would
    restate concepts the base tables already model and leave the FK/fan-trap
    reasoning an isolated node. They are indexed into GraphRAG instead, where
    the definition is the point: it is analyst-authored SQL carrying business
    vocabulary the raw column names never do (``v_revenue_by_client`` explains
    what ``amount`` means) alongside join conditions someone already validated.
    """

    name: str
    schema: str
    definition: str | None = None
    comment: str | None = None
    # Columns as the catalog reports them. Authoritative where a parsed
    # definition is not: information_schema knows the output of "SELECT *"
    # and of an explicit "CREATE VIEW v (a, b)" header, both of which reading
    # the SQL gets wrong or gives up on.
    columns: list[ColumnInfo] = field(default_factory=list)
    # Base tables the view reads. Empty when lineage could not be established
    # with certainty -- a guess here would be consumed as fact by anything
    # reasoning over provenance.
    source_tables: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ViewInfo":
        """Deserialize a ViewInfo from a dict (e.g. saved schema JSON).

        Args:
            data: Dict with keys matching ViewInfo fields.
                  Columns may be dicts or ColumnInfo instances.

        Returns:
            ViewInfo instance
        """
        columns = []
        for col in data.get("columns", []):
            if isinstance(col, ColumnInfo):
                columns.append(col)
            elif isinstance(col, dict):
                columns.append(ColumnInfo.from_dict(col))

        return cls(
            name=data["name"],
            schema=data.get("schema", ""),
            definition=data.get("definition"),
            comment=data.get("comment"),
            columns=columns,
            source_tables=data.get("source_tables", []),
        )


@dataclass
class TableInfo:
    """Information about a database table."""

    name: str
    schema: str
    columns: list[ColumnInfo]
    primary_keys: list[str]
    foreign_keys: list[dict[str, str]]
    comment: str | None = None
    row_count: int | None = None
    sample_data: list[dict[str, Any]] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TableInfo":
        """Deserialize a TableInfo from a dict (e.g. saved schema JSON).

        Args:
            data: Dict with keys matching TableInfo fields.
                  Columns may be dicts or ColumnInfo instances.

        Returns:
            TableInfo instance
        """
        columns = []
        for col in data.get("columns", []):
            if isinstance(col, ColumnInfo):
                columns.append(col)
            elif isinstance(col, dict):
                columns.append(ColumnInfo.from_dict(col))

        return cls(
            name=data["name"],
            schema=data.get("schema", ""),
            columns=columns,
            primary_keys=data.get("primary_keys", []),
            foreign_keys=data.get("foreign_keys", []),
            comment=data.get("comment"),
            row_count=data.get("row_count"),
            sample_data=data.get("sample_data"),
        )


# ---------------------------------------------------------------------------
# DatabaseManager - orchestrator
# ---------------------------------------------------------------------------


# How each engine names the schema an unqualified table resolves in.
_CURRENT_SCHEMA_SQL = {
    "postgresql": "SELECT current_schema()",
    "duckdb": "SELECT current_schema()",
    "mysql": "SELECT DATABASE()",
    "snowflake": "SELECT CURRENT_SCHEMA()",
    "databricks": "SELECT current_schema()",
    "clickhouse": "SELECT currentDatabase()",
}


def _bigquery_principal(
    credentials_path: str | None, credentials_json: str | None
) -> str | None:
    """The service account a BigQuery connection signs in as.

    Args:
        credentials_path: Path to a key file, if one is configured.
        credentials_json: The key itself, if given inline.

    The key the driver signs in with, in the driver's order: a key file when a
    path is set, the inline key only otherwise. Reading them in another order
    let an inline key shared by every profile stand in for each profile's own
    file, and two different service accounts came out as one.

    Returns:
        ``user:<client_email>``, a digest of the key if it names no account,
        or None for application default credentials -- one identity for the
        whole process, so nothing to tell apart.
    """
    if credentials_path:
        try:
            with open(credentials_path, encoding="utf-8") as handle:
                raw = handle.read()
        except OSError:
            return "credential-file:" + credentials_path
    elif credentials_json:
        raw = credentials_json
    else:
        return None
    if not raw.strip():
        # An empty key file still distinguishes one profile from another.
        return "credential-file:" + (credentials_path or "")
    try:
        email = json.loads(raw).get("client_email")
    except (ValueError, AttributeError):
        email = None
    if email:
        return f"user:{email}"
    return "credential:" + hashlib.sha256(raw.encode()).hexdigest()


class DatabaseManager:
    """Manages database connections and schema analysis with enhanced reliability and security.

    Delegates database-specific work to driver instances while handling:
    - Metadata caching with TTL
    - Credential encryption
    - Automatic reconnection
    - Security validation (identifiers, SQL injection)
    - Connection health checks
    """

    def __init__(self) -> None:
        # Driver holds the active database-specific implementation
        self._driver: Any | None = None  # DatabaseDriver from .drivers.base

        # Legacy attributes kept for backward compatibility with get_connection()
        self.engine: Engine | None = None
        self.metadata = None
        self.connection_info: dict[str, Any] = {}
        # What DuckDB calls the connected database. See current_catalog().
        self._duckdb_catalog: str | None = None
        self._connection_pool_size = 5
        self._max_overflow = 10
        self._dremio_rest_connection: dict[str, Any] | None = None
        self._last_connection_params: dict[str, Any] | None = None
        # Who the connection acts as, for drivers that sign in with a token or
        # key rather than a username. Two credentials for the same target see
        # what each is allowed to, so they must not share a connection, its
        # schema cache or its workspace. Kept off connection_info, which is
        # shown and written to disk; only a digest reaches the fingerprint.
        self.auth_identity: str | None = None
        # The signed-in user's warehouse sign-in, for a connection that logs
        # in as the user (DB_<NAME>_AUTH=user); renewed before every call.
        self.user_login: Any = None

        # Security and performance
        self._credential_manager = SecureCredentialManager()
        self._metadata_cache: dict[str, Any] = {}
        # Read per manager, so a reconnect picks up a changed setting without
        # a restart. How fast this database's schema changes is its own
        # question, unrelated to how long a client stays idle.
        self._cache_ttl = resolve_metadata_cache_ttl()
        self._connection_id: str | None = None

        # Held by async callers (see async_utils.run_db) around a blocking call
        # they run in a worker. Every driver takes a fresh pooled connection per
        # call, but an in-memory DuckDB engine uses StaticPool -- one connection
        # shared by every thread -- so two workers must not be inside the
        # database at once. It also keeps what a blocked event loop used to
        # guarantee: the calls on one connection stay in order.
        self.query_lock = asyncio.Lock()
        # How many callers are waiting for that lock, and how many may. Counted
        # on the event loop only, so it needs no lock of its own.
        self.query_waiters = 0
        self.max_queued_calls = resolve_db_max_queued_calls()

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------

    def clear_metadata_cache(self) -> int:
        """Drop every cached metadata answer, so the next one hits the database.

        The table and view lists, and Snowflake's prefetched constraints, are
        held for five minutes. A user who resets the cache to pick up a schema
        change was still served that stale list, which is exactly the thing
        they asked to get rid of.

        All of it, not one schema's worth: the keys carry the schema name as
        each caller spelled it -- upper-cased on Snowflake, ``default`` or
        ``None`` when unqualified -- so a targeted sweep would quietly miss
        entries. The cost of clearing too much is one extra reflection.

        Returns:
            How many entries were dropped.
        """
        dropped = len(self._metadata_cache)
        self._metadata_cache.clear()
        logger.debug(f"Metadata cache cleared: {dropped} entries")
        return dropped

    def _get_cache_key(self, operation: str, *args: Any) -> str:
        """Generate cache key for metadata operations."""
        return f"{operation}:{':'.join(str(arg) for arg in args)}"

    def _is_cache_valid(self, cache_entry: dict[str, Any]) -> bool:
        """Check if cache entry is still valid.

        A TTL of zero means never reuse: the operator has said this database's
        metadata changes faster than any window worth keeping.
        """
        if self._cache_ttl <= 0:
            return False
        return bool(time.time() - cache_entry.get("timestamp", 0) < self._cache_ttl)

    def _get_from_cache(self, cache_key: str) -> Any | None:
        """Get value from cache if valid."""
        if cache_key in self._metadata_cache:
            entry = self._metadata_cache[cache_key]
            if self._is_cache_valid(entry):
                logger.debug(f"Cache hit for {cache_key}")
                return entry["data"]
            else:
                del self._metadata_cache[cache_key]
        return None

    def _store_in_cache(self, cache_key: str, data: Any) -> None:
        """Store data in cache with timestamp."""
        self._metadata_cache[cache_key] = {"data": data, "timestamp": time.time()}
        logger.debug(f"Cached data for {cache_key}")

    def _activate_driver(self, driver: Any) -> None:
        """Make *driver* the active one, invalidating cached metadata.

        Every connect_* success path swaps the driver, and cache keys are
        built from the operation and schema name only -- nothing in them
        identifies the connection. So without this, connecting to a second
        database answers get_tables("public") and get_views("public") from the
        first one for the whole TTL, and the caller has no way to tell.

        Driver assignment goes through here rather than each connect_* path
        clearing the cache itself, so a new backend cannot be added with the
        invalidation left out.

        Args:
            driver: The newly connected driver to activate.
        """
        self._driver = driver
        # Whatever the previous connection signed in as no longer applies;
        # the connect method that called this records the new identity.
        self.auth_identity = None
        self.user_login = None
        self._metadata_cache.clear()
        logger.debug("Activated new driver; metadata cache invalidated")

    # ------------------------------------------------------------------
    # SQL / identifier helpers
    # ------------------------------------------------------------------

    def _log_sql_query(self, query: str, params: dict[str, Any] | None = None) -> None:
        """Log SQL query with parameters for debugging."""
        db_type = self.connection_info.get("type", "unknown")
        if params:
            safe_params = {
                k: "***" if "password" in k.lower() or "secret" in k.lower() else v
                for k, v in params.items()
            }
            logger.info(
                f"\U0001f50d {db_type.upper()} SQL QUERY: {query} | PARAMS: {safe_params}"
            )
        else:
            logger.info(f"\U0001f50d {db_type.upper()} SQL QUERY: {query}")

    def _validate_identifier_secure(self, identifier: str) -> bool:
        """Securely validate database identifier to prevent injection."""
        if not identifier_validator.validate_identifier(identifier):
            audit_log_security_event(
                "invalid_identifier_attempt",
                {"identifier": identifier[:50]},
                SecurityLevel.MEDIUM,
            )
            return False
        return True

    def _validate_identifier(self, identifier: str) -> bool:
        """Validate database identifier to prevent injection attacks."""
        if not identifier or len(identifier) > 63:
            return False
        return bool(re.match(IDENTIFIER_PATTERN, identifier))

    def _strip_leading_sql_comments(self, sql_query: str) -> str:
        """Strip leading SQL comments to find the actual SQL statement.

        Handles both -- (line comments) and /* */ (block comments) at the
        beginning of queries.
        """
        lines = sql_query.split("\n")
        result_lines = []
        in_block_comment = False

        for idx, original_line in enumerate(lines):
            line = original_line.strip()

            if in_block_comment:
                if "*/" in line:
                    after_comment = line.split("*/", 1)[1].strip()
                    in_block_comment = False
                    if after_comment:
                        result_lines.append(after_comment)
                continue

            if not line:
                continue

            if line.startswith("--"):
                continue

            if line.startswith("/*"):
                if "*/" in line:
                    after_comment = line.split("*/", 1)[1].strip()
                    if after_comment:
                        result_lines.append(after_comment)
                        break
                else:
                    in_block_comment = True
                continue

            result_lines.append(original_line)
            remaining_index = idx + 1
            if remaining_index < len(lines):
                result_lines.extend(lines[remaining_index:])
            break

        return "\n".join(result_lines).strip()

    def _sync_engine_from_driver(self) -> None:
        """Keep legacy ``self.engine`` attribute in sync with the active driver."""
        if self._driver and hasattr(self._driver, "engine"):
            self.engine = self._driver.engine
            self.metadata = getattr(self._driver, "metadata", None)
        else:
            self.engine = None
            self.metadata = None

    def _test_connection(self) -> bool:
        """Test if the current connection is healthy."""
        if self._driver:
            return bool(self._driver.test_connection())
        if not self.engine:
            return False
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                return True
        except Exception as e:
            logger.warning(f"Connection health check failed: {e}")
            return False

    def _test_dremio_connection(self) -> bool:
        """Test if the current Dremio REST connection is healthy."""
        if self._driver and self._driver.db_type == "dremio":
            return bool(self._driver.test_connection())
        return False

    def _ensure_connection(self) -> None:
        """Ensure we have a healthy database connection, reconnecting if necessary."""
        if self._dremio_rest_connection:
            logger.debug("_ensure_connection: Dremio REST connection info available")
            return

        logger.debug(f"_ensure_connection: engine exists: {self.engine is not None}")
        logger.debug(
            f"_ensure_connection: last_params available: {self._last_connection_params is not None}"
        )

        if not self.engine:
            if self._last_connection_params:
                logger.info(
                    "No engine found, reconnecting to database using stored parameters"
                )
                self._reconnect()
            else:
                raise RuntimeError(
                    "No database connection established and no connection parameters available"
                )
        elif not self._test_connection():
            if self._last_connection_params:
                logger.info("Connection health check failed, reconnecting to database")
                self._reconnect()
            else:
                logger.error(
                    "Connection unhealthy but no reconnection parameters available"
                )
                raise RuntimeError(
                    "Database connection is unhealthy and cannot be restored"
                )

        logger.debug(
            f"_ensure_connection: final engine state: {self.engine is not None}"
        )

    def _reconnect(self) -> None:
        """Reconnect to the database using stored parameters."""
        if not self._last_connection_params:
            raise RuntimeError("No connection parameters stored for reconnection")

        params = self._last_connection_params
        if params["type"] == "postgresql":
            success = self.connect_postgresql(
                params["host"],
                params["port"],
                params["database"],
                params["username"],
                params["password"],
            )
        elif params["type"] == "snowflake":
            success = self.connect_snowflake(
                params["account"],
                params["username"],
                params["password"],
                params["warehouse"],
                params["database"],
                params.get("schema", "PUBLIC"),
                params.get("role"),
                # A user login reconnects with its own renewed token.
                **(
                    {"user_login": params["user_login"]}
                    if params.get("user_login") is not None
                    else {}
                ),
            )
        elif params["type"] == "clickhouse":
            success = self.connect_clickhouse(
                params["host"],
                params["port"],
                params["database"],
                params.get("username", "default"),
                params.get("password", ""),
                params.get("protocol", "http"),
                params.get("secure", False),
            )
        elif params["type"] == "dremio":
            if params.get("uri") and params.get("pat"):
                success = self.connect_dremio(uri=params["uri"], pat=params["pat"])
            else:
                success = self.connect_dremio(
                    params.get("host"),
                    params.get("port"),
                    params.get("username"),
                    params.get("password"),
                    params.get("ssl", True),
                )
        elif params["type"] == "bigquery":
            success = self.connect_bigquery(
                params["project_id"],
                params.get("dataset", ""),
                params.get("credentials_path"),
                params.get("credentials_json"),
                # A user login reconnects with its own renewed token.
                **(
                    {"user_login": params["user_login"]}
                    if params.get("user_login") is not None
                    else {}
                ),
            )
        elif params["type"] == "duckdb":
            success = self.connect_duckdb(
                params.get("database_path", ":memory:"),
                params.get("motherduck_token"),
                params.get("read_only", False),
                params.get("allowed_directories"),
            )
        elif params["type"] == "databricks":
            success = self.connect_databricks(
                params["server_hostname"],
                params["http_path"],
                params["access_token"],
                params.get("catalog", "hive_metastore"),
                params.get("schema", "default"),
                # A user login reconnects with its own renewed token.
                **(
                    {"user_login": params["user_login"]}
                    if params.get("user_login") is not None
                    else {}
                ),
            )
        elif params["type"] == "mysql":
            success = self.connect_mysql(
                params["host"],
                params["port"],
                params["database"],
                params["username"],
                params["password"],
                params.get("charset", "utf8mb4"),
            )
        else:
            raise RuntimeError(
                f"Unsupported database type for reconnection: {params['type']}"
            )

        if not success:
            raise RuntimeError(f"Failed to reconnect to {params['type']} database")

        logger.info(f"Successfully reconnected to {params['type']} database")

    @contextmanager
    def get_connection(self) -> Iterator[Connection]:
        """Context manager for database connections with auto-reconnection."""
        if not self.engine:
            raise RuntimeError("No database connection established")

        max_retries = 2
        last_exception = None

        for attempt in range(max_retries):
            try:
                conn = self.engine.connect()
                try:
                    yield conn
                finally:
                    conn.close()
                return
            except (OperationalError, DatabaseError) as e:
                last_exception = e
                logger.warning(f"Connection attempt {attempt + 1} failed: {e}")
                if attempt < max_retries - 1:
                    if self._last_connection_params:
                        logger.info("Attempting reconnection...")
                        try:
                            self._reconnect()
                        except Exception as reconnect_error:
                            logger.error(f"Reconnection failed: {reconnect_error}")
                    else:
                        logger.error(
                            "No connection parameters available for reconnection"
                        )
                        break

        logger.error(f"All connection attempts failed. Last error: {last_exception}")
        raise RuntimeError(
            f"Database connection failed after {max_retries} attempts: {last_exception}"
        )

    # ------------------------------------------------------------------
    # connect_* methods - instantiate the appropriate driver
    # ------------------------------------------------------------------

    def _credential_digest(self, credential: str) -> str:
        """An identity for a credential with no principal to look up.

        Args:
            credential: The token or key.

        Returns:
            A one-way digest; the credential cannot be recovered from it.
        """
        return "credential:" + hashlib.sha256(credential.encode()).hexdigest()

    def _scalar(self, sql: str) -> Any | None:
        """The single value a fixed server-side statement returns.

        Run on the driver's engine directly: it is the server's own statement,
        not a user's, and the validator for user SQL is not meant for it.

        Args:
            sql: A one-row, one-column query.

        Returns:
            The value, or None if the database would not answer.
        """
        engine = getattr(self._driver, "engine", None)
        if engine is None:
            return None
        try:
            with engine.connect() as conn:
                return conn.execute(text(sql)).scalar()
        except Exception as e:
            logger.debug(f"Could not run {sql!r}: {e}")
            return None

    def _query_principal(self, sql: str) -> str | None:
        """The principal a connection runs as, by asking the database.

        Args:
            sql: A one-row, one-column query naming the current user.

        Returns:
            The principal, or None if the database would not say.
        """
        value = self._scalar(sql)
        return f"user:{value}" if value else None

    def resolve_working_schema(self) -> str | None:
        """The schema unqualified names resolve in, as the database reports it.

        BigQuery has no session schema; its dataset is the configured one.
        Dremio has none to ask for.

        Returns:
            The schema name, or None if the database has none to report.
        """
        db_type = (self.connection_info or {}).get("type", "")
        if db_type == "bigquery":
            dataset = (self.connection_info or {}).get("dataset")
            return str(dataset) if dataset else None
        sql = _CURRENT_SCHEMA_SQL.get(db_type)
        value = self._scalar(sql) if sql else None
        return str(value) if value else None

    def connect_postgresql(
        self, host: str, port: int, database: str, username: str, password: str
    ) -> bool:
        """Connect to PostgreSQL database with enhanced security and reliability."""
        from .drivers.postgresql import PostgreSQLDriver

        driver = PostgreSQLDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        success = driver.connect(
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "postgresql",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
            }
            self._connection_id = hashlib.sha256(
                f"{host}:{port}:{database}:{username}".encode()
            ).hexdigest()[:16]

            self._last_connection_params = {
                "type": "postgresql",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "password": password,
            }
        return success

    def connect_snowflake(
        self,
        account: str,
        username: str | None,
        password: str | None,
        warehouse: str,
        database: str,
        schema: str = "PUBLIC",
        role: str | None = None,
        user_login: Any = None,
    ) -> bool:
        """Connect to Snowflake database with enhanced security and reliability.

        With *user_login* (a :class:`~src.warehouse_login.UserLogin`), as the
        signed-in user, by External OAuth: no user or password, the user's
        current token on every connection, and the connection theirs alone.
        """
        from .drivers.snowflake import SnowflakeDriver

        driver = SnowflakeDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        if user_login is not None:
            username = password = None
        success = driver.connect(
            account=account,
            username=username,
            password=password,
            token_provider=user_login.token if user_login is not None else None,
            warehouse=warehouse,
            database=database,
            schema=schema,
            role=role,
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "snowflake",
                "account": account,
                "username": username,
                "warehouse": warehouse,
                "database": database,
                "schema": schema,
                "role": role,
            }
            self._last_connection_params = {
                "type": "snowflake",
                "account": account,
                "username": username,
                "password": password,
                "warehouse": warehouse,
                "database": database,
                "schema": schema,
                "role": role,
                "user_login": user_login,
            }
            if user_login is not None:
                # The signed-in user and how the connection signs in, as for
                # Databricks: never the token.
                self.user_login = user_login
                self.auth_identity = user_login.identity
        return success

    def connect_clickhouse(
        self,
        host: str,
        port: int = 8123,
        database: str = "default",
        username: str = "default",
        password: str = "",
        protocol: str = "http",
        secure: bool = False,
    ) -> bool:
        """Connect to ClickHouse database via SQLAlchemy."""
        from .drivers.clickhouse import ClickHouseDriver

        driver = ClickHouseDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        success = driver.connect(
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
            protocol=protocol,
            secure=secure,
        )
        if success:
            self._activate_driver(driver)
            # Store database name on driver for get_tables fallback.
            # Set dynamically (read via getattr in the driver); not a declared
            # attribute, so silence the attr-defined check here.
            driver._database_name = database  # type: ignore[attr-defined]
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "clickhouse",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "protocol": protocol,
                "secure": secure,
            }
            self._last_connection_params = {
                "type": "clickhouse",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "password": password,
                "protocol": protocol,
                "secure": secure,
            }
        return success

    def connect_dremio(
        self,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        ssl: bool = False,
        uri: str | None = None,
        pat: str | None = None,
    ) -> bool:
        """Connect to Dremio using REST API instead of PostgreSQL protocol."""
        from .drivers.dremio import DremioDriver

        # Dispose existing SQLAlchemy engine if any
        if self.engine:
            self.engine.dispose()
            self.engine = None
            self.metadata = None

        driver = DremioDriver()
        success = driver.connect(
            host=host,
            port=port,
            username=username,
            password=password,
            ssl=ssl,
            uri=uri,
            pat=pat,
        )
        if success:
            self._activate_driver(driver)
            self.engine = None
            self.metadata = None

            api_port = 9047
            if uri and pat:
                self._dremio_rest_connection = {"uri": uri, "pat": pat}
                self.connection_info = {
                    "type": "dremio",
                    "uri": uri,
                    "auth_method": "PAT",
                    "api": "REST",
                }
                self._last_connection_params = {
                    "type": "dremio",
                    "uri": uri,
                    "pat": pat,
                }
                self.auth_identity = self._credential_digest(pat)
            else:
                self._dremio_rest_connection = {
                    "host": host,
                    "port": api_port,
                    "username": username,
                    "password": password,
                    "ssl": ssl,
                }
                self.connection_info = {
                    "type": "dremio",
                    "host": host,
                    "port": api_port,
                    "username": username,
                    "ssl": ssl,
                    "auth_method": "username_password",
                    "api": "REST",
                }
                self._last_connection_params = {
                    "type": "dremio",
                    "host": host,
                    "port": port,
                    "username": username,
                    "password": password,
                    "ssl": ssl,
                }
        return success

    def connect_bigquery(
        self,
        project_id: str,
        dataset: str = "",
        credentials_path: str | None = None,
        credentials_json: str | None = None,
        user_login: Any = None,
    ) -> bool:
        """Connect to Google BigQuery.

        With *user_login* (a :class:`~src.warehouse_login.UserLogin`), as the
        signed-in user, by workforce identity federation: their current Google
        token on every connection, no key, and the connection theirs alone.
        """
        from .drivers.bigquery import BigQueryDriver

        driver = BigQueryDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        if user_login is not None:
            credentials_path = credentials_json = None
        success = driver.connect(
            project_id=project_id,
            dataset=dataset,
            credentials_path=credentials_path,
            credentials_json=credentials_json,
            token_provider=user_login.token if user_login is not None else None,
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "bigquery",
                "project_id": project_id,
                "dataset": dataset,
            }
            self._connection_id = hashlib.sha256(
                f"{project_id}:{dataset}".encode()
            ).hexdigest()[:16]

            self._last_connection_params = {
                "type": "bigquery",
                "project_id": project_id,
                "dataset": dataset,
                "credentials_path": credentials_path,
                "credentials_json": credentials_json,
                "user_login": user_login,
            }
            if user_login is not None:
                # The signed-in user, never a principal the key names.
                self.user_login = user_login
                self.auth_identity = user_login.identity
            else:
                self.auth_identity = _bigquery_principal(
                    credentials_path, credentials_json
                )
        return success

    def connect_duckdb(
        self,
        database_path: str = ":memory:",
        motherduck_token: str | None = None,
        read_only: bool = False,
        allowed_directories: list[str] | None = None,
    ) -> bool:
        """Connect to DuckDB or MotherDuck.

        A local database may read files only inside *allowed_directories*;
        DuckDB refuses every other file and network access.
        """
        from .drivers.duckdb import DuckDBDriver, normalize_allowed_directories

        driver = DuckDBDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        success = driver.connect(
            database_path=database_path,
            motherduck_token=motherduck_token,
            read_only=read_only,
            allowed_directories=allowed_directories or [],
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self._duckdb_catalog = self._reported_catalog()
            is_motherduck = database_path.startswith("md:")
            self.connection_info = {
                "type": "duckdb",
                "database_path": database_path,
                "is_motherduck": is_motherduck,
                "read_only": read_only,
            }
            # Part of the connection's identity, so sessions configured with
            # different file-access policies never share one manager. Only
            # when set: a connection without one keeps the identity -- and the
            # workspace -- it had before allowed directories existed.
            policy = (
                []
                if is_motherduck
                else normalize_allowed_directories(allowed_directories)
            )
            if policy:
                self.connection_info["allowed_directories"] = policy
            self._connection_id = hashlib.sha256(
                f"duckdb:{database_path}".encode()
            ).hexdigest()[:16]

            self._last_connection_params = {
                "type": "duckdb",
                "database_path": database_path,
                "motherduck_token": motherduck_token,
                "read_only": read_only,
                "allowed_directories": list(allowed_directories or []),
            }
            self.auth_identity = (
                self._credential_digest(motherduck_token)
                if is_motherduck and motherduck_token
                else None
            )
        return success

    def connect_databricks(
        self,
        server_hostname: str,
        http_path: str,
        access_token: str | None,
        catalog: str = "hive_metastore",
        schema: str = "default",
        user_login: Any = None,
    ) -> bool:
        """Connect to Databricks SQL.

        With *user_login* (a :class:`~src.warehouse_login.UserLogin`), as the
        signed-in user: every connection opens with that user's current
        warehouse token, and the connection is theirs -- its identity is the
        user, so no other user shares its runtime, schema cache or workspace.
        """
        from .drivers.databricks import DatabricksDriver

        driver = DatabricksDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        success = driver.connect(
            server_hostname=server_hostname,
            http_path=http_path,
            access_token=None if user_login is not None else access_token,
            token_provider=user_login.token if user_login is not None else None,
            catalog=catalog,
            schema=schema,
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "databricks",
                "server_hostname": server_hostname,
                "http_path": http_path,
                "catalog": catalog,
                "schema": schema,
            }
            self._connection_id = hashlib.sha256(
                f"{server_hostname}:{catalog}:{schema}".encode()
            ).hexdigest()[:16]

            self._last_connection_params = {
                "type": "databricks",
                "server_hostname": server_hostname,
                "http_path": http_path,
                # A user login keeps no token here: it renews its own.
                "access_token": None if user_login is not None else access_token,
                "catalog": catalog,
                "schema": schema,
                "user_login": user_login,
            }
            if user_login is not None:
                # The signed-in user (issuer and subject) and how the
                # connection signs in -- never the warehouse token, which
                # changes every hour and would rename the workspace, and never
                # a name the warehouse reports.
                self.user_login = user_login
                self.auth_identity = user_login.identity
            else:
                # The user behind the token, so a rotated token keeps its
                # workspace; the token itself when the warehouse will not say.
                self.auth_identity = self._query_principal(
                    "SELECT current_user() AS principal"
                ) or self._credential_digest(str(access_token))
        return success

    def connect_mysql(
        self,
        host: str,
        port: int,
        database: str,
        username: str,
        password: str,
        charset: str = "utf8mb4",
    ) -> bool:
        """Connect to MySQL 8.0+ or MariaDB 10.5+ database.

        Args:
            host: MySQL server hostname or IP
            port: MySQL server port (default: 3306)
            database: Database name
            username: MySQL username
            password: MySQL password
            charset: Character set (default: utf8mb4 for full Unicode support)

        Returns:
            True if connection successful, False otherwise

        Note:
            MySQL 5.7 reached EOL in October 2023 and is not supported.
            Requires MySQL 8.0+ or MariaDB 10.5+.
        """
        from .drivers.mysql import MySQLDriver

        driver = MySQLDriver(
            pool_size=self._connection_pool_size,
            max_overflow=self._max_overflow,
        )
        success = driver.connect(
            host=host,
            port=port,
            database=database,
            username=username,
            password=password,
            charset=charset,
        )
        if success:
            self._activate_driver(driver)
            self._dremio_rest_connection = None
            self._sync_engine_from_driver()

            self.connection_info = {
                "type": "mysql",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "charset": charset,
            }
            self._connection_id = hashlib.sha256(
                f"{host}:{port}:{database}:{username}".encode()
            ).hexdigest()[:16]

            self._last_connection_params = {
                "type": "mysql",
                "host": host,
                "port": port,
                "database": database,
                "username": username,
                "password": password,
                "charset": charset,
            }
        return success

    # ------------------------------------------------------------------
    # Schema introspection (delegated to driver)
    # ------------------------------------------------------------------

    def _reported_catalog(self) -> str | None:
        """The name DuckDB gives the database just connected to.

        Asked, not derived from the file's: ``temp.duckdb`` is ``temp_db``,
        ``temp`` being the catalog of temporary tables. None if it cannot say.
        """
        if self.engine is None:
            return None
        try:
            with self.engine.connect() as connection:
                name = connection.execute(text("SELECT current_database()")).scalar()
        except Exception as e:
            logger.warning(f"DuckDB did not name its database: {type(e).__name__}")
            return None
        return name if isinstance(name, str) and name else None

    def current_catalog(self) -> str | None:
        """The database, catalog or project connected to, as SQL names it.

        None where a table's name states none, or it is not known. DuckDB's
        is what it said on connecting.
        """
        info = self.connection_info or {}
        kind = info.get("type")
        if kind == "duckdb":
            return self._duckdb_catalog
        key = {
            "postgresql": "database",
            "snowflake": "database",
            "databricks": "catalog",
            "bigquery": "project_id",
        }.get(str(kind))
        name = info.get(key) if key else None
        return str(name) if name else None

    def wide_integer_columns(self) -> dict[tuple[str, str, str], str] | None:
        """The connected database's integer columns wider than INTEGER.

        Of those its reflection calls INTEGER, or once did, as an ontology
        from then may still. Only DuckDB reports them (see
        ``DuckDBDriver.wide_integer_columns``). None when the driver cannot say.
        """
        reader = getattr(self._driver, "wide_integer_columns", None)
        if reader is None:
            return None
        result: dict[tuple[str, str, str], str] | None = reader()
        return result

    def get_schemas(self) -> list[str]:
        """Get list of available schemas."""
        if self._driver:
            return cast(list[str], self._driver.get_schemas())

        # Fallback: should not happen if connected through connect_* methods
        if not self.engine and not self._dremio_rest_connection:
            raise RuntimeError("No database connection established")
        raise RuntimeError("No driver available - use connect_* methods first")

    def get_tables(self, schema_name: str | None = None) -> list[str]:
        """Get list of tables in a schema with caching for performance."""
        logger.debug(
            f"get_tables: Starting, has_engine: {self.has_engine()}, "
            f"dremio_rest: {bool(self._dremio_rest_connection)}"
        )

        cache_key = self._get_cache_key("get_tables", schema_name or "default")
        cached_result = self._get_from_cache(cache_key)
        if cached_result is not None:
            return cast(list[str], cached_result)

        # Ensure connection
        if not self._dremio_rest_connection:
            try:
                self._ensure_connection()
            except RuntimeError as e:
                logger.error(f"get_tables: Connection check failed: {e}")
                raise

        logger.debug(
            f"get_tables: After ensure_connection, engine exists: {self.has_engine()}"
        )

        if self._driver:
            tables: list[str] = self._driver.get_tables(schema_name)
            self._store_in_cache(cache_key, tables)
            return tables

        raise RuntimeError("No driver available")

    def get_views(self, schema_name: str | None = None) -> list[ViewInfo]:
        """Get views in a schema, with their SQL definitions.

        Mirrors :meth:`get_tables` (same caching, same connection handling).
        A driver that cannot enumerate views inherits the empty base default,
        so this returns an empty list rather than raising.

        Args:
            schema_name: Schema to inspect, or None for the default schema.

        Returns:
            List of ViewInfo, sorted by the driver's own ordering.
        """
        cache_key = self._get_cache_key("get_views", schema_name or "default")
        cached_result = self._get_from_cache(cache_key)
        if cached_result is not None:
            return cast(list[ViewInfo], cached_result)

        if not self._dremio_rest_connection:
            try:
                self._ensure_connection()
            except RuntimeError as e:
                logger.error(f"get_views: Connection check failed: {e}")
                raise

        if not self._driver:
            raise RuntimeError("No driver available")

        raw: dict[str, str | None] = self._driver.get_views(schema_name)
        views = [
            ViewInfo(name=name, schema=schema_name or "", definition=definition)
            for name, definition in raw.items()
        ]

        # Columns come from the catalog, never from reading the definition.
        # information_schema knows the output of "SELECT *" and of an explicit
        # "CREATE VIEW v (a, b)" header; parsing the SQL gets the second wrong
        # and gives up on the first. A view whose columns cannot be read is
        # still returned -- it stays searchable, and its columns stay
        # unchecked rather than guessed.
        for view in views:
            try:
                info = self._driver.analyze_table(view.name, schema_name)
                if info and info.columns:
                    view.columns = info.columns
            except Exception as e:
                logger.debug(
                    f"Could not read columns of view '{view.name}' ({e}); "
                    "its columns stay unchecked."
                )

        self._store_in_cache(cache_key, views)
        return views

    def prefetch_schema_constraints(self, schema_name: str) -> None:
        """Prefetch all PKs and FKs for a schema at once (Snowflake optimization).

        This avoids repeated SHOW PRIMARY KEYS/IMPORTED KEYS queries for each table.
        Results are cached and used by analyze_table.
        """
        db_type = self.connection_info.get("type", "")
        if db_type != "snowflake":
            return

        from .drivers.snowflake import SnowflakeDriver

        if isinstance(self._driver, SnowflakeDriver):
            self._driver.prefetch_schema_constraints(
                schema_name=schema_name,
                connection_info=self.connection_info,
                cache_get=self._get_from_cache,
                cache_store=self._store_in_cache,
                log_sql=self._log_sql_query,
            )

    def analyze_table(
        self, table_name: str, schema_name: str | None = None
    ) -> TableInfo | None:
        """Analyze a specific table and return detailed information."""
        logger.debug(
            f"analyze_table: Starting analysis of {table_name}, "
            f"has_engine: {self.has_engine()}, "
            f"dremio_rest: {bool(self._dremio_rest_connection)}"
        )

        if not self._dremio_rest_connection:
            try:
                self._ensure_connection()
            except RuntimeError as e:
                logger.error(f"analyze_table: Connection check failed: {e}")
                raise

        logger.debug(
            f"analyze_table: After ensure_connection, engine exists: {self.has_engine()}"
        )

        if not self._driver:
            raise RuntimeError("No driver available")

        # Snowflake driver accepts extra cache_get / log_sql kwargs
        from .drivers.snowflake import SnowflakeDriver

        if isinstance(self._driver, SnowflakeDriver):
            return self._driver.analyze_table(
                table_name,
                schema_name,
                cache_get=self._get_from_cache,
                log_sql=self._log_sql_query,
            )
        return cast(
            TableInfo | None,
            self._driver.analyze_table(table_name, schema_name),
        )

    def analyze_tables(
        self, table_names: list[str], schema_name: str | None = None
    ) -> dict[str, "TableInfo"]:
        """Analyze several tables in one call.

        Discovery reflected table by table, each call checking the connection
        and asking the driver separately. Asking once lets a driver answer for
        the whole schema, and lets the caller move the batch off the event loop
        in one go rather than a hundred times.

        Args:
            table_names: Tables to analyze.
            schema_name: Schema they live in, or None for the default.

        Returns:
            The metadata by table name, without the tables that could not be
            read.
        """
        if not self._dremio_rest_connection:
            self._ensure_connection()

        if not self._driver:
            raise RuntimeError("No driver available")

        from .drivers.snowflake import SnowflakeDriver

        if isinstance(self._driver, SnowflakeDriver):
            # Snowflake reads its prefetched constraint cache through these
            # extra arguments, which the driver-level batch cannot pass. Same
            # error isolation as the default: a table that cannot be read is
            # left out, it does not cost the schema its discovery.
            analyzed: dict[str, TableInfo] = {}
            for name in table_names:
                try:
                    info = self._driver.analyze_table(
                        name,
                        schema_name,
                        cache_get=self._get_from_cache,
                        log_sql=self._log_sql_query,
                    )
                except Exception as e:
                    logger.warning(f"Failed to analyze table {name}: {e}")
                    continue
                if info is not None:
                    analyzed[name] = info
            return analyzed

        return cast(
            dict[str, "TableInfo"],
            self._driver.analyze_tables(table_names, schema_name),
        )

    # ------------------------------------------------------------------
    # Sample & query (delegated to driver with validation layer)
    # ------------------------------------------------------------------

    def infer_date_formats(
        self, tables: list["TableInfo"], schema_name: str | None = None
    ) -> int:
        """Sample date-like columns and record the format their dates are in.

        Only text and integer columns with a date-like name are sampled, one
        query per table that has any, reading at most
        :data:`DATE_FORMAT_SAMPLE_ROWS` rows of just those columns. A format is
        recorded on the column only when every distinct sampled value reads
        in it, and reads the same way in every other format that also fits
        (see :func:`src.date_formats.infer_date_format`). A table that cannot
        be sampled is skipped; discovery goes on.

        Args:
            tables: Analyzed tables; their columns are updated in place.
            schema_name: The tables' schema.

        Returns:
            How many columns got a format.
        """
        from .date_formats import infer_date_format, is_candidate
        from .sql_build import select_columns

        db_type = (self.connection_info or {}).get("type", "")
        dialect = DB_SQLGLOT_DIALECTS.get(db_type, "postgres")
        found = 0
        for table in tables:
            candidates = [
                column
                for column in table.columns
                if is_candidate(column.name, column.data_type)
            ]
            if not candidates:
                continue
            schema = (
                table.schema
                if table.schema and table.schema != "default"
                else schema_name
            )
            path = [schema, table.name]
            if db_type == "dremio":
                # A Dremio path is dotted: space.folder.table, each part
                # quoted on its own, as the Dremio driver samples it.
                path = [p for part in path for p in str(part or "").split(".")]
            sql = select_columns(
                dialect,
                DATE_FORMAT_SAMPLE_ROWS,
                [column.name for column in candidates],
                *path,
            )
            try:
                result = self.execute_sql_query(sql, DATE_FORMAT_SAMPLE_ROWS)
            except Exception as e:
                logger.debug(f"Date-format sample of {table.name} failed: {e}")
                continue
            if not result.get("success"):
                logger.debug(
                    f"Date-format sample of {table.name} failed: {result.get('error')}"
                )
                continue
            rows = result.get("data") or []
            for position, column in enumerate(candidates):
                values = [
                    (list(row.values()) if isinstance(row, dict) else list(row))[
                        position
                    ]
                    for row in rows
                ]
                fmt = infer_date_format(values)
                if fmt:
                    column.date_format = fmt
                    found += 1
        return found

    def sample_table_data(
        self,
        table_name: str,
        schema_name: str | None = None,
        limit: int = DEFAULT_SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        """Sample data from a table for analysis with enhanced validation."""
        # Dremio REST bypasses engine check
        if not self._dremio_rest_connection:
            if not self.engine:
                raise RuntimeError("No database connection established")
            if not self._validate_identifier_secure(table_name):
                logger.error(f"Invalid table name format: {table_name}")
                raise ValueError(f"Invalid table name format: {table_name}")
            if schema_name and not self._validate_identifier_secure(schema_name):
                logger.error(f"Invalid schema name format: {schema_name}")
                raise ValueError(f"Invalid schema name format: {schema_name}")

        if not self._driver:
            raise RuntimeError("No driver available")

        return cast(
            list[dict[str, Any]],
            self._driver.sample_table_data(table_name, schema_name, limit),
        )

    def validate_sql_syntax(self, sql_query: str) -> dict[str, Any]:
        """Validate SQL query syntax with enhanced security checks.

        Uses both security validation and database-level validation to provide
        comprehensive protection against SQL injection and syntax errors.
        """
        if not self.engine and not self._dremio_rest_connection:
            raise RuntimeError("No database connection established")

        # Security validation
        security_validation = sql_validator.validate_query(sql_query)

        validation_result = {
            "is_valid": False,
            "error": None,
            "error_type": None,
            "database_error": None,
            "query_type": None,
            "affected_tables": [],
            "warnings": [],
            "suggestions": [],
            "security_issues": security_validation.get("issues", []),
            "risk_level": security_validation.get("risk_level", "low"),
        }

        if not security_validation.get("is_safe", False):
            validation_result["error"] = (
                f"Security validation failed: {'; '.join(security_validation['issues'])}"
            )
            validation_result["error_type"] = "security_error"
            audit_log_security_event(
                "sql_injection_attempt",
                {
                    "query_preview": sql_query[:100],
                    "issues": security_validation["issues"],
                    "risk_level": security_validation["risk_level"],
                },
                (
                    SecurityLevel.CRITICAL
                    if security_validation["risk_level"] == "critical"
                    else SecurityLevel.HIGH
                ),
            )
            return validation_result

        try:
            query_stripped = sql_query.strip()
            if not query_stripped:
                validation_result["error"] = "Empty query"
                validation_result["error_type"] = "empty_query"
                return validation_result

            # --- Primary safety gate: dialect-aware parsed validation ---
            # sqlglot parsing is authoritative for multi-statement detection and
            # read-only enforcement: it catches DML hidden after a CTE
            # (WITH x AS (...) INSERT ...) and ignores semicolons inside string
            # literals. A statement it cannot parse is refused: the checks that
            # make a SELECT safe -- functions, row locks, file references --
            # all read the parsed tree, so text it cannot parse is text nothing
            # has checked. OBQC refuses such a query for the same reason.
            db_type = (self.connection_info or {}).get("type", "")
            dialect = DB_SQLGLOT_DIALECTS.get(db_type, "postgres")
            parsed = analyze_sql_statement(query_stripped, dialect=dialect)

            if parsed["parsed"]:
                if not parsed["single_statement"]:
                    validation_result["error"] = (
                        "Multiple SQL statements not allowed for security"
                    )
                    validation_result["error_type"] = "security_error"
                    validation_result["suggestions"].append(
                        "Split multiple statements into separate requests"
                    )
                    return validation_result
                if parsed["query_type"] == "WRITE":
                    validation_result["error"] = (
                        f"Destructive operations not allowed: {', '.join(parsed['write_operations'])}"
                    )
                    validation_result["error_type"] = "forbidden_operation"
                    validation_result["suggestions"].append(
                        "Use SELECT queries for data retrieval only"
                    )
                    return validation_result
                if parsed["query_type"] == "UNSAFE":
                    validation_result["error"] = parsed["error"]
                    validation_result["error_type"] = "forbidden_operation"
                    validation_result["suggestions"].append(
                        "Query the database's own tables and views with a plain "
                        "SELECT; functions that change state, wait, or read "
                        "files or other systems are not allowed"
                    )
                    audit_log_security_event(
                        "unsafe_sql_blocked",
                        {
                            "query_preview": sql_query[:100],
                            "operations": parsed["unsafe_operations"],
                        },
                        SecurityLevel.HIGH,
                    )
                    return validation_result
                if parsed["query_type"] == "UNKNOWN":
                    validation_result["error"] = (
                        "Only SELECT, CTE, and metadata queries are allowed"
                    )
                    validation_result["error_type"] = "query_type_error"
                    validation_result["suggestions"].append(
                        "Start your query with SELECT, WITH, EXPLAIN, or SHOW"
                    )
                    return validation_result
                validation_result["query_type"] = parsed["query_type"]
            else:
                validation_result["error"] = (
                    "The query could not be parsed, so it cannot be checked as "
                    f"read-only: {parsed['error']}"
                )
                validation_result["error_type"] = "syntax_error"
                validation_result["suggestions"].append(
                    "Rewrite the query in more standard SQL for this database"
                )
                return validation_result

            # Database-level syntax validation - delegate to driver
            if not self._driver:
                raise RuntimeError("No driver available")

            validation_result = self._driver.validate_sql_syntax(
                query_stripped, validation_result
            )

            # Extract table references if validation succeeded
            if validation_result["is_valid"]:
                table_patterns = [
                    r'\bFROM\s+(?:[\w"\'`\[\]]+\.)*(["\w`\[\]]+)',
                    r'\bJOIN\s+(?:[\w"\'`\[\]]+\.)*(["\w`\[\]]+)',
                    r'\bUPDATE\s+(?:[\w"\'`\[\]]+\.)*(["\w`\[\]]+)',
                    r'\bINTO\s+(?:[\w"\'`\[\]]+\.)*(["\w`\[\]]+)',
                ]
                tables: set[str] = set()
                for pattern in table_patterns:
                    matches = re.findall(pattern, query_stripped, re.IGNORECASE)
                    tables.update(match.strip("\"'`[]") for match in matches)

                validation_result["affected_tables"] = list(tables)

                if len(tables) > 5:
                    validation_result["warnings"].append(
                        f"Query involves {len(tables)} tables - consider query complexity"
                    )

        except Exception as e:
            validation_result["error"] = f"Validation system error: {e!s}"
            validation_result["error_type"] = "internal_error"
            logger.error(f"SQL validation error: {e}")

        return validation_result

    def execute_sql_query(self, sql_query: str, limit: int = 1000) -> dict[str, Any]:
        """Execute a validated SQL query and return results safely."""
        if not self._driver:
            if self._dremio_rest_connection or self.engine:
                raise RuntimeError("No driver available - use connect_* methods")
            raise RuntimeError("No database connection established")

        limit = effective_row_limit(limit)

        # Mandatory validation
        validation = self.validate_sql_syntax(sql_query)
        if not validation["is_valid"]:
            result_data = {
                "success": False,
                "data": [],
                "columns": [],
                "row_count": 0,
                "execution_time_ms": None,
                "error": validation["error"],
                "error_type": validation["error_type"],
                "database_error": validation.get("database_error"),
                "warnings": [],
                "query_plan": None,
                "limit_applied": False,
            }
            return result_data

        # Bound the result. The statement is limited from its parsed form, not
        # by looking for the word LIMIT in its text: a string literal, a comment
        # or a column name containing it used to suppress the cap entirely, and
        # an explicit larger limit was taken at face value. The driver bounds
        # the fetch as well, so a statement that cannot carry a LIMIT still
        # cannot materialize an unbounded result.
        query_to_execute = sql_query.strip().rstrip(";")
        warnings = list(validation.get("warnings", []))
        db_type = (self.connection_info or {}).get("type")
        query_to_execute, limit_applied = apply_row_limit(
            query_to_execute, limit, db_type
        )
        if limit_applied:
            warnings.append(
                f"Safety LIMIT {limit} applied to prevent large result sets"
            )

        # Delegate execution to driver
        result_data = self._driver.execute_sql_query(query_to_execute, limit)

        # Merge warnings
        result_data.setdefault("warnings", [])
        result_data["warnings"] = warnings + result_data["warnings"]
        # Two ways the caller can be missing rows. The driver reports reading
        # past the limit, which happens when the statement could not carry a
        # LIMIT and only the fetch bound stopped it -- that is certain. When the
        # database did the limiting, a result exactly `limit` rows long is the
        # only clue left, and it is a strong one.
        certainly_truncated = bool(result_data.pop("truncated", False))
        if limit_applied:
            result_data["limit_applied"] = True
        if certainly_truncated or (
            limit_applied and result_data.get("row_count", 0) == limit
        ):
            result_data["limit_applied"] = True
            result_data["warnings"].append(
                f"Result set limited to {limit} rows and there may be more; "
                "raise the limit argument or narrow the query"
            )

        return cast(dict[str, Any], result_data)

    # ------------------------------------------------------------------
    # Connection status & lifecycle
    # ------------------------------------------------------------------

    def has_engine(self) -> bool:
        """Check if database connection exists (engine for SQL databases, REST for Dremio)."""
        if self._dremio_rest_connection:
            return True
        return self.engine is not None

    def is_connected(self) -> bool:
        """Check if database is currently connected and healthy."""
        if self._dremio_rest_connection:
            return self._test_dremio_connection()
        return self.has_engine() and self._test_connection()

    def disconnect(self) -> None:
        """Close the database connection and clear stored parameters."""
        # Clear metadata cache
        if hasattr(self, "_metadata_cache"):
            self._metadata_cache.clear()

        # Disconnect driver
        if self._driver:
            self._driver.disconnect()
            self._driver = None

        # Clear legacy state
        if self.engine:
            self.engine.dispose()
        self.engine = None
        self.metadata = None
        self.connection_info = {}
        self._last_connection_params = None
        self._dremio_rest_connection = None
        self.auth_identity = None
        self.user_login = None
        logger.info("Database connection closed and parameters cleared")
