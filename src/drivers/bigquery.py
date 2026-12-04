# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Google BigQuery database driver."""

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError, OperationalError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from ..client_name import CLIENT_NAME
from ..constants import (
    BIGQUERY_SYSTEM_SCHEMAS,
    DEFAULT_SAMPLE_LIMIT,
    MAX_SAMPLE_LIMIT,
    MIN_SAMPLE_LIMIT,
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
from ..sql_build import (
    names_except,
    plain,
    quoted,
    sample_rows,
    select_where,
    table_path,
)
from .base import DatabaseDriver

logger = logging.getLogger(__name__)


def _name_client(
    dialect: Any, conn_rec: Any, cargs: Any, cparams: dict[str, Any]
) -> None:
    """Put CLIENT_NAME at the start of the User-Agent of a connection's client.

    BigQuery shows it in Cloud Audit Logs as ``callerSuppliedUserAgent``.
    sqlalchemy-bigquery builds the client itself and takes no client info, so
    the name goes on the client it hands each connection, through the
    ``user_agent`` setter of the client's (private) ``_connection``; the
    tests read the header it sends. Setting it again changes nothing.
    """
    client = cparams.get("client")
    if client is not None:
        client._connection.user_agent = CLIENT_NAME


def _user_client(
    project_id: str, dataset: str, token: Callable[[], str]
) -> Callable[..., None]:
    """A ``do_connect`` listener giving each connection a client as the user.

    In a worker thread, with the token renewed before the call; it never
    exchanges. The credentials carry no refresh token: the next connection
    gets the next one.

    The client carries the connection's dataset as its queries' default, as
    the one the dialect builds for a service login does: with
    ``user_supplied_client`` the dialect leaves that to whoever makes the
    client, and ``SELECT * FROM orders`` would find no ``orders``.
    """

    def give_client(
        _dialect: Any, _record: Any, _args: Any, cparams: dict[str, Any]
    ) -> None:
        from google.cloud import bigquery
        from google.oauth2.credentials import Credentials

        job_config = None
        if dataset:
            job_config = bigquery.QueryJobConfig(
                default_dataset=f"{project_id}.{dataset}"
            )
        cparams["client"] = bigquery.Client(
            project=project_id,
            credentials=Credentials(token=token()),
            default_query_job_config=job_config,
        )

    return give_client


def _valid_project_id(project_id: str) -> bool:
    """Whether *project_id* is a Google Cloud project ID safe to connect with.

    Google's IDs are lowercase letters, digits and hyphens (``my-project-123``),
    and nearly every real one has a hyphen, which the generic identifier check
    refused -- so most projects could not be connected to at all. Hyphens are
    allowed here on top of that check, not at either end, as Google allows
    them. The ID goes into the connection URL and into quoted SQL
    identifiers, where a hyphen is harmless. A legacy domain-scoped ID
    (``example.com:project``) is still refused: its colon would split the URL.
    """
    return (
        not project_id.startswith("-")
        and not project_id.endswith("-")
        and identifier_validator.validate_identifier(project_id.replace("-", "_"))
    )


#: What BigQuery accepts as a dataset name: letters, digits and underscores, at
#: most 1,024 of them. A schema name is checked against it before it is written
#: into SQL, since the name comes from the caller.
_DATASET_NAME = re.compile(r"[A-Za-z0-9_]{1,1024}")


class BigQueryDriver(DatabaseDriver):
    """Google BigQuery-specific database operations.

    Uses SQLAlchemy with pybigquery dialect for BigQuery connectivity.
    Supports authentication via service account JSON key file or credentials JSON string.
    """

    db_type = "bigquery"

    def __init__(self, pool_size: int = 5, max_overflow: int = 10):
        self.engine: Engine | None = None
        self.metadata: MetaData | None = None
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self._credential_manager = SecureCredentialManager()
        self._project_id: str | None = None
        self._dataset: str | None = None

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connect(self, **params: Any) -> bool:
        """Connect to BigQuery.

        Expected params:
        - project_id: GCP project ID
        - dataset: Default dataset (optional)
        - credentials_path: Path to service account JSON key file (optional)
        - credentials_json: Service account JSON as string (optional)

        Connection string format:
        bigquery://{project_id}/{dataset}?credentials_path={path}
        """
        project_id = params.get("project_id")
        dataset = params.get("dataset", "")
        # A user login: a callable giving the signed-in user's current Google
        # token each time a connection opens; no key file, no inline key.
        token_provider: Callable[[], str] | None = params.get("token_provider")
        credentials_path = None if token_provider else params.get("credentials_path")
        credentials_json = None if token_provider else params.get("credentials_json")

        try:
            if not project_id:
                logger.error("Missing required BigQuery parameter: project_id")
                return False

            if not _valid_project_id(project_id):
                audit_log_security_event(
                    "invalid_identifier_attempt",
                    {"identifier": project_id[:50]},
                    SecurityLevel.MEDIUM,
                )
                logger.error(f"Invalid project_id: {project_id}")
                return False

            self._project_id = project_id
            self._dataset = dataset

            # Build connection string. The credentials used are exactly the
            # ones configured: a key file, else the inline key, else the
            # environment's default credentials. The inline key used to be
            # accepted and then ignored, so a connection configured as one
            # service account ran as whatever the environment signed in as.
            engine_kwargs: dict[str, Any] = {}
            if token_provider is not None:
                # The dialect builds no client of its own; each connection gets
                # one with the user's token (below).
                connection_string = (
                    f"bigquery://{project_id}/{dataset}?user_supplied_client=true"
                )
            elif credentials_path:
                connection_string = f"bigquery://{project_id}/{dataset}?credentials_path={credentials_path}"
            elif credentials_json:
                try:
                    credentials_info = json.loads(credentials_json)
                except ValueError:
                    credentials_info = None
                # Every Google credential file names its "type". An empty
                # object passes a dict check, and the dialect reads it as no
                # credentials at all -- the fallback this refuses.
                if not isinstance(credentials_info, dict) or not credentials_info.get(
                    "type"
                ):
                    logger.error(
                        "BIGQUERY_CREDENTIALS_JSON is not a JSON service account "
                        "key; refusing to fall back to default credentials"
                    )
                    return False
                connection_string = f"bigquery://{project_id}/{dataset}"
                engine_kwargs["credentials_info"] = credentials_info
            else:
                # Use default credentials (from environment)
                connection_string = f"bigquery://{project_id}/{dataset}"

            # BigQuery uses NullPool (no connection pooling) as recommended
            self.engine = create_engine(
                connection_string,
                poolclass=NullPool,
                echo=False,
                # No connect_args "timeout": google.cloud.bigquery.dbapi.connect()
                # takes only client, bqstorage_client and
                # prefer_bqstorage_client, so it failed every connection with
                # a TypeError.
                **engine_kwargs,
            )
            if token_provider is not None:
                event.listen(
                    self.engine,
                    "do_connect",
                    _user_client(project_id, dataset, token_provider),
                )
            event.listen(self.engine, "do_connect", _name_client)
            self.metadata = MetaData()

            # Initialize encryption
            try:
                if not self._credential_manager._cipher:
                    key_material = f"{project_id}:{dataset}"
                    self._credential_manager._initialize_encryption(key_material)
                logger.info(
                    f"BigQuery connection encryption initialized for {project_id}"
                )
            except Exception as e:
                logger.warning(f"Could not initialize credential encryption: {e}")

            # Test connection
            with self.engine.connect() as conn:
                result = conn.execute(text("SELECT 1"))
                result.fetchone()

            logger.info(
                f"Connected to BigQuery project: {project_id}, dataset: {dataset or 'default'}"
            )
            return True

        except (SQLAlchemyError, OperationalError, DatabaseError) as e:
            logger.error(
                f"Failed to connect to BigQuery project {project_id}: "
                f"{type(e).__name__}: {e}"
            )
            self.engine = None
            return False
        except Exception as e:
            logger.error(
                f"Unexpected error connecting to BigQuery: {type(e).__name__}: {e}"
            )
            self.engine = None
            return False

    # ------------------------------------------------------------------
    # Schema introspection
    # ------------------------------------------------------------------

    def get_schemas(self) -> list[str]:
        """Get datasets in the BigQuery project.

        In BigQuery terminology, datasets are equivalent to schemas.
        """
        try:
            # Query INFORMATION_SCHEMA to get datasets
            query = text(
                names_except(
                    "bigquery",
                    "schema_name",
                    table_path(
                        quoted(self._project_id or ""),
                        plain("INFORMATION_SCHEMA"),
                        plain("SCHEMATA"),
                    ),
                    BIGQUERY_SYSTEM_SCHEMAS,
                )
            )
            assert self.engine is not None
            with self.engine.connect() as conn:
                result = conn.execute(query)
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get BigQuery datasets: {e}")
            return []

    def _information_schema(self, dataset: str, view: str) -> Any:
        """``project.dataset.INFORMATION_SCHEMA.<view>`` as a sqlglot table."""
        return table_path(
            quoted(self._project_id or ""),
            quoted(dataset),
            plain("INFORMATION_SCHEMA"),
            plain(view),
        )

    def _dataset_for(self, schema_name: str | None) -> str | None:
        """The dataset a metadata query reads: *schema_name*, else the default.

        None, and logged, when there is neither or the name is not one BigQuery
        allows -- the name is written into the query's SQL.
        """
        dataset = schema_name or self._dataset
        if not dataset:
            logger.error("No dataset specified and no default dataset set")
            return None
        if not _DATASET_NAME.fullmatch(dataset):
            logger.error(f"Not a BigQuery dataset name: {dataset!r}")
            return None
        return dataset

    def get_tables(self, schema_name: str | None = None) -> list[str]:
        """Get tables in a dataset.

        Args:
            schema_name: BigQuery dataset name (if None, uses default dataset)
        """
        try:
            dataset = self._dataset_for(schema_name)
            if dataset is None:
                return []

            assert self.engine is not None
            with self.engine.connect() as conn:
                query = text(
                    select_where(
                        "bigquery",
                        ["table_name"],
                        self._information_schema(dataset, "TABLES"),
                        {"table_type": "BASE TABLE"},
                        order_by="table_name",
                    )
                )
                result = conn.execute(query)
                return [row[0] for row in result.fetchall()]
        except SQLAlchemyError as e:
            logger.error(f"Failed to get BigQuery tables: {e}")
            return []

    def get_views(self, schema_name: str | None = None) -> dict[str, str | None]:
        try:
            dataset = self._dataset_for(schema_name)
            if dataset is None:
                return {}

            assert self.engine is not None
            with self.engine.connect() as conn:
                query = text(
                    select_where(
                        "bigquery",
                        ["table_name", "view_definition"],
                        self._information_schema(dataset, "VIEWS"),
                        order_by="table_name",
                    )
                )
                result = conn.execute(query)
                return {row[0]: row[1] for row in result.fetchall()}
        except SQLAlchemyError as e:
            logger.error(f"Failed to get BigQuery views: {e}")
            return {}

    def analyze_table(
        self, table_name: str, schema_name: str | None = None
    ) -> TableInfo | None:
        """Analyze a BigQuery table and return its metadata.

        BigQuery doesn't support traditional foreign keys, so FK detection is limited.
        """
        try:
            dataset = schema_name or self._dataset
            if not dataset:
                logger.error("No dataset specified for table analysis")
                return None

            assert self.engine is not None
            with self.engine.connect():
                inspector = inspect(self.engine)

                # Check if table exists
                if not inspector.has_table(table_name, schema=dataset):
                    logger.error(f"Table {dataset}.{table_name} not found")
                    return None

                table_columns = inspector.get_columns(table_name, schema=dataset)

                # BigQuery doesn't have traditional primary keys or foreign keys
                # but we can check for clustering/partitioning
                primary_keys: list[str] = []
                foreign_keys: list[dict[str, Any]] = []

                columns = []
                for col_info in table_columns:
                    column_name = col_info["name"]

                    columns.append(
                        ColumnInfo(
                            name=column_name,
                            data_type=str(col_info["type"]),
                            is_nullable=col_info.get("nullable", True),
                            is_primary_key=False,  # BigQuery doesn't enforce PKs
                            is_foreign_key=False,  # BigQuery doesn't enforce FKs
                            foreign_key_table=None,
                            foreign_key_column=None,
                            comment=col_info.get("comment"),
                        )
                    )

                logger.info(
                    f"Analyzed BigQuery table {dataset}.{table_name}: "
                    f"{len(columns)} columns"
                )

                return TableInfo(
                    name=table_name,
                    schema=dataset,
                    columns=columns,
                    primary_keys=primary_keys,
                    foreign_keys=foreign_keys,
                    comment=None,
                    row_count=None,
                    sample_data=None,
                )

        except SQLAlchemyError as e:
            logger.error(f"Failed to analyze BigQuery table {table_name}: {e}")
            return None

    # ------------------------------------------------------------------
    # Query validation & execution
    # ------------------------------------------------------------------

    def validate_sql_syntax(
        self, sql_query: str, validation_result: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate BigQuery SQL syntax using dry run."""
        try:
            assert self.engine is not None
            with self.engine.connect() as conn:
                # BigQuery supports dry run via query job config
                # For now, we'll do basic syntax check via EXPLAIN
                try:
                    explain_query = f"SELECT * FROM ({sql_query}) LIMIT 0"
                    conn.execute(text(explain_query))
                    validation_result["is_valid"] = True
                except Exception as syntax_error:
                    error_msg = str(syntax_error)
                    validation_result["database_error"] = error_msg
                    validation_result["error"] = f"BigQuery syntax error: {error_msg}"
                    validation_result["error_type"] = "syntax_error"

                    if "not found" in error_msg.lower():
                        validation_result["suggestions"].append(
                            "Check table/dataset names - use fully qualified names like `project.dataset.table`"
                        )
                    elif "syntax error" in error_msg.lower():
                        validation_result["suggestions"].append(
                            "Review BigQuery SQL syntax - it differs from standard SQL in some aspects"
                        )
                    elif (
                        "permission" in error_msg.lower()
                        or "denied" in error_msg.lower()
                    ):
                        validation_result["suggestions"].append(
                            "Insufficient permissions to access the specified tables/datasets"
                        )
        except Exception as conn_error:
            validation_result["error"] = (
                f"Database connection error during validation: {conn_error}"
            )
            validation_result["error_type"] = "connection_error"

        return validation_result

    def execute_sql_query(self, sql_query: str, limit: int = 1000) -> dict[str, Any]:
        """Execute BigQuery SQL query."""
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

            assert self.engine is not None
            with self.engine.connect() as conn:
                logger.info(f"🔍 BIGQUERY SQL QUERY: {sql_query}")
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
                    f"BigQuery query executed: {result_data['row_count']} rows "
                    f"in {result_data['execution_time_ms']}ms"
                )

        except SQLAlchemyError as e:
            result_data["error"] = str(e)
            result_data["error_type"] = "execution_error"
            logger.error(f"BigQuery SQL execution failed: {e}")
        except Exception as e:
            result_data["error"] = f"Unexpected execution error: {e!s}"
            result_data["error_type"] = "internal_error"
            logger.error(f"Unexpected BigQuery SQL execution error: {e}")

        return result_data

    def sample_table_data(
        self,
        table_name: str,
        schema_name: str | None = None,
        limit: int = DEFAULT_SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        """Sample data from a BigQuery table."""
        if not isinstance(limit, int) or limit < MIN_SAMPLE_LIMIT:
            limit = DEFAULT_SAMPLE_LIMIT
        elif limit > MAX_SAMPLE_LIMIT:
            limit = MAX_SAMPLE_LIMIT
            logger.warning(f"Sample limit capped at {MAX_SAMPLE_LIMIT}")

        try:
            dataset = schema_name or self._dataset
            if not dataset:
                logger.error("No dataset specified for sampling")
                return []

            assert self.engine is not None
            with self.engine.connect() as conn:
                query_str = sample_rows(
                    "bigquery", limit, self._project_id, dataset, table_name
                )
                logger.info(f"🔍 BIGQUERY SQL QUERY: {query_str}")
                result = conn.execute(text(query_str))
                columns = list(result.keys())
                return serialize_rows(result.fetchall(), columns)

        except (SQLAlchemyError, ValueError) as e:
            logger.error(
                f"Failed to sample data from BigQuery table {table_name}: {type(e).__name__}: {e}"
            )
            return []
        except Exception as e:
            logger.error(
                f"Unexpected error sampling BigQuery table {table_name}: {type(e).__name__}: {e}"
            )
            return []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def test_connection(self) -> bool:
        """Test BigQuery connection health."""
        if not self.engine:
            return False
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                return True
        except Exception as e:
            logger.warning(f"BigQuery connection health check failed: {e}")
            return False

    def disconnect(self) -> None:
        """Close BigQuery connection."""
        if self.engine:
            self.engine.dispose()
            self.engine = None
            self.metadata = None
            logger.info("BigQuery connection closed")
