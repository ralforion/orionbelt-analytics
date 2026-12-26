# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tests for the DatabaseManager class with enhanced coverage."""

import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from sqlalchemy.exc import SQLAlchemyError

from src.database_manager import ColumnInfo, DatabaseManager, TableInfo


def _snowflake_connector_kwargs(mock_create_engine):
    """What a mocked ``create_engine`` call would hand ``snowflake.connector``.

    Mirrors SQLAlchemy: the dialect reads the URL, then ``connect_args`` are
    merged over the result.
    """
    from snowflake.sqlalchemy.snowdialect import SnowflakeDialect
    from sqlalchemy.engine import make_url

    call = mock_create_engine.call_args
    _, kwargs = SnowflakeDialect().create_connect_args(make_url(call.args[0]))
    kwargs.update(call.kwargs.get("connect_args", {}))
    return kwargs


class TestDatabaseManager(unittest.TestCase):
    """Test suite for DatabaseManager functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.db_manager = DatabaseManager()

    def test_init(self):
        """Test DatabaseManager initialization."""
        self.assertIsNone(self.db_manager.engine)
        self.assertIsNone(self.db_manager.metadata)
        self.assertEqual(self.db_manager.connection_info, {})
        self.assertEqual(self.db_manager._connection_pool_size, 5)
        self.assertEqual(self.db_manager._max_overflow, 10)

    @patch("src.drivers.postgresql.create_engine")
    def test_connect_postgresql_success(self, mock_create_engine):
        """Test successful PostgreSQL connection."""
        mock_engine = Mock()
        mock_create_engine.return_value = mock_engine

        # Mock the connection context manager
        mock_conn = Mock()
        mock_result = Mock()
        mock_result.fetchone.return_value = (1,)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_postgresql(
            host="localhost",
            port=5432,
            database="testdb",
            username="testuser",
            password="testpass",
        )

        self.assertTrue(result)
        self.assertIsNotNone(self.db_manager.engine)
        self.assertEqual(self.db_manager.connection_info["type"], "postgresql")
        self.assertEqual(self.db_manager.connection_info["host"], "localhost")
        self.assertEqual(self.db_manager.connection_info["database"], "testdb")

    @patch("src.drivers.postgresql.create_engine")
    def test_connect_postgresql_failure(self, mock_create_engine):
        """Test PostgreSQL connection failure."""
        mock_create_engine.side_effect = SQLAlchemyError("Connection failed")

        result = self.db_manager.connect_postgresql(
            host="localhost",
            port=5432,
            database="testdb",
            username="testuser",
            password="wrongpass",
        )

        self.assertFalse(result)
        self.assertIsNone(self.db_manager.engine)

    def test_connect_postgresql_missing_params(self):
        """Test PostgreSQL connection with missing parameters."""
        result = self.db_manager.connect_postgresql(
            host="",  # Missing host
            port=5432,
            database="testdb",
            username="testuser",
            password="testpass",
        )

        self.assertFalse(result)

    @patch("src.drivers.snowflake.create_engine")
    def test_connect_snowflake_success(self, mock_create_engine):
        """Test successful Snowflake connection."""
        mock_engine = Mock()
        mock_create_engine.return_value = mock_engine

        # Mock the connection context manager
        mock_conn = Mock()
        mock_result = Mock()
        mock_result.fetchone.return_value = (1,)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_snowflake(
            account="test-account",
            username="testuser",
            password="testpass",
            warehouse="COMPUTE_WH",
            database="TESTDB",
            schema="PUBLIC",
        )

        self.assertTrue(result)
        self.assertIsNotNone(self.db_manager.engine)
        self.assertEqual(self.db_manager.connection_info["type"], "snowflake")
        self.assertEqual(self.db_manager.connection_info["account"], "test-account")

    @patch("src.drivers.snowflake.create_engine")
    def test_connect_snowflake_passes_names_unchanged(self, mock_create_engine):
        """Credentials, names and role reach the connector exactly as given."""
        mock_engine = mock_create_engine.return_value
        mock_engine.connect.return_value.__enter__ = Mock(return_value=Mock())
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_snowflake(
            account="test-account",
            username="test.user@example.com",
            password="p@ss w+rd/%2F",
            warehouse="WH 1",
            database="MY+DB %2F",
            schema="S/1",
            role="DATA&ROLE",
        )

        self.assertTrue(result)
        opts = _snowflake_connector_kwargs(mock_create_engine)
        self.assertEqual(opts["account"], "test-account")
        self.assertEqual(opts["user"], "test.user@example.com")
        self.assertEqual(opts["password"], "p@ss w+rd/%2F")
        self.assertEqual(opts["role"], "DATA&ROLE")
        self.assertEqual(opts["warehouse"], "WH 1")
        self.assertEqual(opts["database"], "MY+DB %2F")
        self.assertEqual(opts["schema"], "S/1")

    @patch("src.drivers.snowflake.create_engine")
    def test_connect_snowflake_without_role_leaves_default_role(
        self, mock_create_engine
    ):
        """No role is passed, so Snowflake uses the user's default role."""
        mock_engine = mock_create_engine.return_value
        mock_engine.connect.return_value.__enter__ = Mock(return_value=Mock())
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_snowflake(
            account="test-account",
            username="testuser",
            password="testpass",
            warehouse="COMPUTE_WH",
            database="TESTDB",
        )

        self.assertTrue(result)
        opts = _snowflake_connector_kwargs(mock_create_engine)
        self.assertNotIn("role", opts)
        self.assertEqual(opts["warehouse"], "COMPUTE_WH")
        self.assertEqual(opts["schema"], "PUBLIC")

    def test_validate_identifier(self):
        """Test identifier validation."""
        # Valid identifiers
        self.assertTrue(self.db_manager._validate_identifier("valid_table"))
        self.assertTrue(self.db_manager._validate_identifier("table123"))
        self.assertTrue(self.db_manager._validate_identifier("_table"))
        self.assertTrue(self.db_manager._validate_identifier("table-name"))

        # Invalid identifiers
        self.assertFalse(self.db_manager._validate_identifier(""))
        self.assertFalse(self.db_manager._validate_identifier("123table"))
        self.assertFalse(self.db_manager._validate_identifier("table@name"))
        self.assertFalse(self.db_manager._validate_identifier("table name"))
        self.assertFalse(self.db_manager._validate_identifier("a" * 64))  # Too long

    @patch("src.drivers.postgresql.inspect")
    def test_analyze_table_success(self, mock_inspect):
        """Test successful table analysis."""
        # Setup mocks
        mock_engine = Mock()
        mock_inspector = Mock()
        mock_inspect.return_value = mock_inspector

        mock_inspector.has_table.return_value = True
        mock_inspector.get_columns.return_value = [
            {
                "name": "id",
                "type": "INTEGER",
                "nullable": False,
                "comment": "Primary key",
            },
            {
                "name": "name",
                "type": "VARCHAR(255)",
                "nullable": False,
                "comment": "User name",
            },
        ]
        mock_inspector.get_pk_constraint.return_value = {"constrained_columns": ["id"]}
        mock_inspector.get_foreign_keys.return_value = []

        # Mock connection as context manager
        mock_conn = MagicMock()
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        # Set up the driver directly
        from src.drivers.postgresql import PostgreSQLDriver

        driver = PostgreSQLDriver()
        driver.engine = mock_engine
        self.db_manager._driver = driver
        self.db_manager.engine = mock_engine
        self.db_manager.connection_info = {"type": "postgresql"}

        # Mock _test_connection to return True so _ensure_connection doesn't fail
        with patch.object(self.db_manager, "_test_connection", return_value=True):
            result = self.db_manager.analyze_table("test_table", "public")

        self.assertIsInstance(result, TableInfo)
        self.assertEqual(result.name, "test_table")
        self.assertEqual(result.schema, "public")
        self.assertEqual(len(result.columns), 2)
        self.assertEqual(result.primary_keys, ["id"])
        # row_count is no longer fetched during analyze_table (use sample_table_data tool instead)
        self.assertIsNone(result.row_count)

    def test_analyze_table_no_engine(self):
        """Test table analysis without engine."""
        with self.assertRaises(RuntimeError):
            self.db_manager.analyze_table("test_table")

    @patch("src.drivers.postgresql.inspect")
    def test_analyze_table_not_found(self, mock_inspect):
        """Test analysis of non-existent table."""
        mock_engine = Mock()
        mock_inspector = Mock()
        mock_inspect.return_value = mock_inspector

        mock_inspector.has_table.return_value = False

        # Mock connection for _test_connection
        mock_conn = Mock()
        mock_result = Mock()
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        # Set up driver
        from src.drivers.postgresql import PostgreSQLDriver

        driver = PostgreSQLDriver()
        driver.engine = mock_engine
        self.db_manager._driver = driver
        self.db_manager.engine = mock_engine
        self.db_manager.connection_info = {"type": "postgresql"}

        # Mock _test_connection to return True so _ensure_connection doesn't fail
        with patch.object(self.db_manager, "_test_connection", return_value=True):
            result = self.db_manager.analyze_table("nonexistent_table")

        self.assertIsNone(result)

    def test_sample_table_data_no_engine(self):
        """Test data sampling without engine."""
        with self.assertRaises(RuntimeError):
            self.db_manager.sample_table_data("test_table")

    def test_sample_table_data_invalid_table_name(self):
        """Test data sampling with invalid table name."""
        self.db_manager.engine = Mock()

        with self.assertRaises(ValueError):
            self.db_manager.sample_table_data("invalid@table")

    def test_sample_table_data_invalid_schema(self):
        """Test data sampling with invalid schema name."""
        self.db_manager.engine = Mock()

        with self.assertRaises(ValueError):
            self.db_manager.sample_table_data("table", "invalid schema")

    def test_sample_table_data_limit_validation(self):
        """Test data sampling with various limit values."""
        self.db_manager.connection_info = {"type": "postgresql"}

        from src.drivers.postgresql import PostgreSQLDriver

        driver = PostgreSQLDriver()

        # Test with negative limit - should use default
        mock_engine = Mock()
        mock_conn = MagicMock()
        mock_result = Mock()
        mock_result.keys = Mock(return_value=["id", "name"])
        mock_result.fetchall = Mock(return_value=[])
        mock_conn.execute = Mock(return_value=mock_result)
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)
        driver.engine = mock_engine
        self.db_manager._driver = driver
        self.db_manager.engine = mock_engine

        result = self.db_manager.sample_table_data("test_table", limit=-1)
        self.assertEqual(result, [])

        # Test with very large limit - should be capped at MAX_SAMPLE_LIMIT (1000)
        mock_engine2 = Mock()
        mock_conn2 = MagicMock()
        mock_result2 = Mock()
        mock_result2.keys = Mock(return_value=["id", "name"])
        mock_result2.fetchall = Mock(return_value=[])
        mock_conn2.execute = Mock(return_value=mock_result2)
        mock_engine2.connect.return_value.__enter__ = Mock(return_value=mock_conn2)
        mock_engine2.connect.return_value.__exit__ = Mock(return_value=None)
        driver.engine = mock_engine2
        self.db_manager.engine = mock_engine2

        result = self.db_manager.sample_table_data("test_table", limit=2000)
        # Should be capped at MAX_SAMPLE_LIMIT (1000)
        mock_conn2.execute.assert_called()
        # The limit is written into the generated SQL
        call_args = mock_conn2.execute.call_args
        self.assertTrue(str(call_args[0][0]).endswith("LIMIT 1000"))

    def test_disconnect(self):
        """Test database disconnection."""
        mock_engine = Mock()
        self.db_manager.engine = mock_engine
        self.db_manager.connection_info = {"type": "postgresql"}

        self.db_manager.disconnect()

        mock_engine.dispose.assert_called_once()
        self.assertIsNone(self.db_manager.engine)
        self.assertEqual(self.db_manager.connection_info, {})

    def test_get_connection_context_manager(self):
        """Test connection context manager."""
        mock_engine = Mock()
        mock_conn = Mock()
        mock_engine.connect.return_value = mock_conn
        self.db_manager.engine = mock_engine

        with self.db_manager.get_connection() as conn:
            self.assertEqual(conn, mock_conn)

        mock_conn.close.assert_called_once()

    def test_get_connection_no_engine(self):
        """Test connection context manager without engine."""
        with self.assertRaises(RuntimeError), self.db_manager.get_connection():
            pass

    def test_strip_leading_sql_comments_preserves_duplicates(self):
        """Ensure comment stripping doesn't mis-handle duplicate lines."""
        sql = "-- leading comment\nSELECT 1;\nSELECT 1;"
        result = self.db_manager._strip_leading_sql_comments(sql)
        self.assertEqual(result, "SELECT 1;\nSELECT 1;")

    @patch("src.dremio_client.create_dremio_client")
    def test_dremio_health_check_pat(self, mock_create_client):
        """Test Dremio health check for PAT connections."""
        self.db_manager._dremio_rest_connection = {
            "uri": "https://dremio.example",
            "pat": "pat",
        }

        # Set up driver
        from src.drivers.dremio import DremioDriver

        driver = DremioDriver()
        driver._rest_connection = {"uri": "https://dremio.example", "pat": "pat"}
        self.db_manager._driver = driver

        mock_client = Mock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.test_connection = AsyncMock(return_value={"success": True})
        mock_create_client.return_value = mock_client

        self.assertTrue(self.db_manager._test_dremio_connection())

    @patch("src.dremio_client.create_dremio_client")
    def test_is_connected_uses_dremio_health_check(self, mock_create_client):
        """Test is_connected for Dremio REST connections."""
        self.db_manager._dremio_rest_connection = {
            "uri": "https://dremio.example",
            "pat": "pat",
        }

        # Set up driver
        from src.drivers.dremio import DremioDriver

        driver = DremioDriver()
        driver._rest_connection = {"uri": "https://dremio.example", "pat": "pat"}
        self.db_manager._driver = driver

        mock_client = Mock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.test_connection = AsyncMock(return_value={"success": True})
        mock_create_client.return_value = mock_client

        self.assertTrue(self.db_manager.is_connected())

    def test_reconnect_dremio_pat(self):
        """Reconnect should route through PAT when available."""
        self.db_manager._last_connection_params = {
            "type": "dremio",
            "uri": "https://dremio.example",
            "pat": "pat",
        }

        with patch.object(
            self.db_manager, "connect_dremio", return_value=True
        ) as mock_connect:
            self.db_manager._reconnect()
            mock_connect.assert_called_once_with(
                uri="https://dremio.example", pat="pat"
            )

    @patch("src.drivers.snowflake.create_engine")
    def test_reconnect_snowflake_keeps_role(self, mock_create_engine):
        """Recovery reconnects with the configured role, not the default one."""
        mock_engine = mock_create_engine.return_value
        mock_engine.connect.return_value.__enter__ = Mock(return_value=Mock())
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)
        self.assertTrue(
            self.db_manager.connect_snowflake(
                account="test-account",
                username="testuser",
                password="testpass",
                warehouse="COMPUTE_WH",
                database="TESTDB",
                role="ANALYST_ROLE",
            )
        )
        mock_create_engine.reset_mock()

        self.db_manager._reconnect()

        opts = _snowflake_connector_kwargs(mock_create_engine)
        self.assertEqual(opts["role"], "ANALYST_ROLE")
        self.assertEqual(self.db_manager.connection_info["role"], "ANALYST_ROLE")
        self.assertEqual(
            self.db_manager._last_connection_params["role"], "ANALYST_ROLE"
        )


class TestClickHouseConnection(unittest.TestCase):
    """Test suite for ClickHouse connection functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.db_manager = DatabaseManager()

    @patch("src.drivers.clickhouse.create_engine")
    def test_connect_clickhouse_success(self, mock_create_engine):
        """Test successful ClickHouse connection."""
        mock_engine = Mock()
        mock_create_engine.return_value = mock_engine

        mock_conn = Mock()
        mock_result = Mock()
        mock_result.fetchone.return_value = (1,)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_clickhouse(
            host="localhost",
            port=8123,
            database="testdb",
            username="default",
            password="",
        )

        self.assertTrue(result)
        self.assertIsNotNone(self.db_manager.engine)
        self.assertEqual(self.db_manager.connection_info["type"], "clickhouse")
        self.assertEqual(self.db_manager.connection_info["host"], "localhost")
        self.assertEqual(self.db_manager.connection_info["database"], "testdb")

        # Verify connection string uses clickhouse+http://
        call_args = mock_create_engine.call_args
        connection_string = call_args[0][0]
        self.assertIn("clickhouse+http://", connection_string)

    @patch("src.drivers.clickhouse.create_engine")
    def test_connect_clickhouse_failure(self, mock_create_engine):
        """Test ClickHouse connection failure."""
        mock_create_engine.side_effect = SQLAlchemyError("Connection failed")

        result = self.db_manager.connect_clickhouse(
            host="localhost",
            port=8123,
            database="testdb",
            username="default",
            password="",
        )

        self.assertFalse(result)
        self.assertIsNone(self.db_manager.engine)

    def test_connect_clickhouse_missing_params(self):
        """Test ClickHouse connection with missing parameters."""
        result = self.db_manager.connect_clickhouse(
            host="", port=8123, database="testdb"  # Missing host
        )

        self.assertFalse(result)

    @patch("src.drivers.clickhouse.create_engine")
    def test_connect_clickhouse_native_protocol(self, mock_create_engine):
        """Test ClickHouse connection with native protocol."""
        mock_engine = Mock()
        mock_create_engine.return_value = mock_engine

        mock_conn = Mock()
        mock_result = Mock()
        mock_result.fetchone.return_value = (1,)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_clickhouse(
            host="localhost",
            port=9000,
            database="testdb",
            username="default",
            password="",
            protocol="native",
        )

        self.assertTrue(result)
        # Verify connection string uses clickhouse+native://
        call_args = mock_create_engine.call_args
        connection_string = call_args[0][0]
        self.assertIn("clickhouse+native://", connection_string)

    @patch("src.drivers.clickhouse.create_engine")
    def test_connect_clickhouse_secure(self, mock_create_engine):
        """Test ClickHouse connection with HTTPS."""
        mock_engine = Mock()
        mock_create_engine.return_value = mock_engine

        mock_conn = Mock()
        mock_result = Mock()
        mock_result.fetchone.return_value = (1,)
        mock_conn.execute.return_value = mock_result
        mock_engine.connect.return_value.__enter__ = Mock(return_value=mock_conn)
        mock_engine.connect.return_value.__exit__ = Mock(return_value=None)

        result = self.db_manager.connect_clickhouse(
            host="localhost",
            port=8443,
            database="testdb",
            username="default",
            password="secret",
            secure=True,
        )

        self.assertTrue(result)
        call_args = mock_create_engine.call_args
        connection_string = call_args[0][0]
        self.assertIn("clickhouse+https://", connection_string)


class TestTableInfoDataClass(unittest.TestCase):
    """Test suite for TableInfo and ColumnInfo data classes."""

    def test_column_info_creation(self):
        """Test ColumnInfo creation and attributes."""
        col_info = ColumnInfo(
            name="test_column",
            data_type="VARCHAR(255)",
            is_nullable=True,
            is_primary_key=False,
            is_foreign_key=True,
            foreign_key_table="ref_table",
            foreign_key_column="ref_id",
            comment="Test column",
        )

        self.assertEqual(col_info.name, "test_column")
        self.assertEqual(col_info.data_type, "VARCHAR(255)")
        self.assertTrue(col_info.is_nullable)
        self.assertFalse(col_info.is_primary_key)
        self.assertTrue(col_info.is_foreign_key)
        self.assertEqual(col_info.foreign_key_table, "ref_table")
        self.assertEqual(col_info.foreign_key_column, "ref_id")
        self.assertEqual(col_info.comment, "Test column")

    def test_table_info_creation(self):
        """Test TableInfo creation and attributes."""
        columns = [
            ColumnInfo(
                name="id",
                data_type="INTEGER",
                is_nullable=False,
                is_primary_key=True,
                is_foreign_key=False,
            )
        ]

        table_info = TableInfo(
            name="test_table",
            schema="public",
            columns=columns,
            primary_keys=["id"],
            foreign_keys=[],
            comment="Test table",
            row_count=100,
        )

        self.assertEqual(table_info.name, "test_table")
        self.assertEqual(table_info.schema, "public")
        self.assertEqual(len(table_info.columns), 1)
        self.assertEqual(table_info.primary_keys, ["id"])
        self.assertEqual(table_info.foreign_keys, [])
        self.assertEqual(table_info.comment, "Test table")
        self.assertEqual(table_info.row_count, 100)


class TestClickHouseStarColumns(unittest.TestCase):
    """SELECT * leaves out ClickHouse's MATERIALIZED, ALIAS, EPHEMERAL columns."""

    def _analyzed(self, left_out: object) -> TableInfo:
        from src.drivers.clickhouse import ClickHouseDriver

        driver = ClickHouseDriver()
        driver.engine = MagicMock()
        conn = driver.engine.connect.return_value.__enter__.return_value
        if isinstance(left_out, Exception):
            conn.execute.side_effect = left_out
        else:
            conn.execute.return_value.fetchall.return_value = left_out
        inspector = MagicMock()
        inspector.get_columns.return_value = [
            {"name": n, "type": "Int32", "nullable": False} for n in ("id", "v", "m")
        ]
        inspector.get_pk_constraint.return_value = {"constrained_columns": ["id"]}
        inspector.get_foreign_keys.return_value = []
        with patch("src.drivers.clickhouse.inspect", return_value=inspector):
            table = driver.analyze_table("events")
        assert table is not None
        return table

    def test_a_column_star_leaves_out_is_marked(self) -> None:
        # name, default_kind, and the two settings as this connection has them
        table = self._analyzed([("m", "MATERIALIZED", "false", "false")])
        self.assertEqual(
            [(c.name, c.in_star) for c in table.columns],
            [("id", True), ("v", True), ("m", False)],
        )

    def test_what_star_returns_follows_the_connections_settings(self) -> None:
        """asterisk_include_*_columns put computed columns back into *."""
        cases = [
            # MATERIALIZED: back in its place.
            (("m", "MATERIALIZED", "true", "false"), True),
            (("m", "MATERIALIZED", 1, 0), True),
            # ALIAS: back, but after every other column -- no place known.
            (("m", "ALIAS", "false", "true"), None),
            (("m", "ALIAS", "true", "false"), False),
            # EPHEMERAL: never selected.
            (("m", "EPHEMERAL", "true", "true"), False),
        ]
        for row, in_star in cases:
            table = self._analyzed([row])
            self.assertEqual(
                [c.in_star for c in table.columns], [True, True, in_star], row
            )

    def test_not_known_when_the_catalog_cannot_say(self) -> None:
        from clickhouse_sqlalchemy.exceptions import DatabaseException

        # The dialect raises its own exception, no SQLAlchemyError; either
        # way the table is kept, with no column's place known.
        for error in (
            SQLAlchemyError("no system.columns"),
            DatabaseException("HTTP 403: Not enough privileges"),
        ):
            table = self._analyzed(error)
            self.assertEqual(
                [c.in_star for c in table.columns], [None, None, None], error
            )


class TestMySQLStarColumns(unittest.TestCase):
    """SELECT * leaves out MySQL's and MariaDB's INVISIBLE columns."""

    def _marked(self, rows: object) -> tuple[list[bool | None], MagicMock]:
        from src.drivers.mysql import MySQLDriver

        driver = MySQLDriver()
        driver.engine = MagicMock()
        conn = driver.engine.connect.return_value.__enter__.return_value
        if isinstance(rows, Exception):
            conn.execute.side_effect = rows
        else:
            conn.execute.return_value.fetchall.return_value = rows
        table = TableInfo(
            "t",
            "shop",
            [ColumnInfo(n, "INT", False, n == "id", False) for n in ("id", "H", "x")],
            ["id"],
            [],
        )
        driver._mark_star_columns([table], "shop", "t")
        return [c.in_star for c in table.columns], conn

    def test_an_invisible_column_is_marked(self) -> None:
        marked, conn = self._marked(
            [("t", "id", ""), ("t", "h", "VIRTUAL GENERATED INVISIBLE")]
        )
        # x the catalog did not list: not known.
        self.assertEqual(marked, [True, False, None])
        # Names go as bound values, not into the SQL.
        self.assertEqual(
            conn.execute.call_args.args[1], {"schema_name": "shop", "table_name": "t"}
        )

    def test_not_known_when_the_catalog_cannot_say(self) -> None:
        marked, _ = self._marked(RuntimeError("no information_schema"))
        self.assertEqual(marked, [None, None, None])


if __name__ == "__main__":
    unittest.main(verbosity=2)
