# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Live tests against real databases: opt-in, never part of a plain test run.

Name the databases to test in ``OBA_LIVE``, comma-separated (``all`` for every
one):

    docker compose -f tests/live/compose.yml up -d --wait
    OBA_LIVE=postgres,mysql,clickhouse,dremio uv run pytest tests/live

PostgreSQL, MySQL, ClickHouse and Dremio run in the containers of
``compose.yml``, on the ports below; ``OBA_LIVE_<NAME>_URL`` points a test at
another server. Snowflake and Databricks have no container: their settings
come from ``OBA_LIVE_SNOWFLAKE_*`` and ``OBA_LIVE_DATABRICKS_*`` (see
``docs/development.md``), and a database named in ``OBA_LIVE`` without them
fails rather than skips, so a missing setting is never read as a pass.

The variables have a prefix of their own on purpose: the tests create and drop
schemas, so they never pick up the connection a ``.env`` gives the server.

Each run makes a schema of its own (``oba_live_<random>``), loads a small shop
into it -- customers, products, orders and their lines -- and drops it again.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest

# --- The shop ---------------------------------------------------------------------

# (column, kind) with kind one of "int", "money", "text".
Columns = list[tuple[str, str]]


@dataclass(frozen=True)
class Table:
    name: str
    columns: Columns
    #: Foreign keys as (column, referenced table); every key references "id".
    references: tuple[tuple[str, str], ...]
    rows: tuple[tuple[Any, ...], ...]


SHOP: tuple[Table, ...] = (
    Table(
        "customers",
        [("id", "int"), ("name", "text"), ("region", "text")],
        (),
        ((1, "Ada", "north"), (2, "Bo", "south"), (3, "Cy", "north")),
    ),
    Table(
        "products",
        [("id", "int"), ("name", "text"), ("category", "text")],
        (),
        ((1, "Pen", "office"), (2, "Mug", "kitchen"), (3, "Pad", "office")),
    ),
    Table(
        "orders",
        [("id", "int"), ("customer_id", "int"), ("total", "money")],
        (("customer_id", "customers"),),
        (
            (1, 1, Decimal("100.00")),
            (2, 1, Decimal("50.00")),
            (3, 2, Decimal("80.00")),
            (4, 3, Decimal("30.00")),
        ),
    ),
    Table(
        "order_items",
        [
            ("id", "int"),
            ("order_id", "int"),
            ("product_id", "int"),
            ("quantity", "int"),
            ("price", "money"),
        ],
        (("order_id", "orders"), ("product_id", "products")),
        (
            (1, 1, 1, 2, Decimal("10.00")),
            (2, 1, 2, 1, Decimal("20.00")),
            (3, 1, 3, 4, Decimal("5.00")),
            (4, 2, 1, 1, Decimal("50.00")),
            (5, 3, 2, 2, Decimal("40.00")),
            (6, 3, 3, 1, Decimal("0.00")),
            (7, 4, 1, 3, Decimal("10.00")),
        ),
    ),
)

#: Order value per customer: what the right query returns ...
ORDER_VALUE = {1: Decimal("150.00"), 2: Decimal("80.00"), 3: Decimal("30.00")}
#: ... and what summing order totals across their lines returns: each order
#: counted once per line.
ORDER_VALUE_ACROSS_LINES = {
    1: Decimal("350.00"),
    2: Decimal("160.00"),
    3: Decimal("30.00"),
}


def literal(value: Any) -> str:
    """*value* as a SQL literal; the shop's values only, never user input."""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return str(value)


# --- The databases ----------------------------------------------------------------


class Backend:
    """One database to test: how to load the shop, connect and name things."""

    #: Its name in OBA_LIVE and in the server's connection type.
    name = ""
    #: The connection type OBA records, which picks its SQL dialect.
    db_type = ""
    #: Whether the database declares the shop's keys, so OBA reads them;
    #: otherwise OBA infers them from names.
    declares_keys = True
    #: Column type per kind.
    types: dict[str, str] = {}

    def __init__(self) -> None:
        self.schema = f"oba_live_{secrets.token_hex(3)}"
        #: Whether this run created the schema. Only what it created is
        #: dropped: a name that already exists makes the CREATE fail, and
        #: dropping then would delete someone else's schema.
        self.owned = False

    # Loading the shop. Each statement runs on a connection that may write,
    # which OBA's own never does.
    def create(self) -> None:
        """Create the schema, mark it owned, then load the shop into it."""
        raise NotImplementedError

    def drop(self) -> None:
        """Drop what create() made, and nothing else."""
        raise NotImplementedError

    def shop_sql(self) -> list[str]:
        return [statement for t in SHOP for statement in self.create_table_sql(t)]

    def connect(self, manager: Any) -> bool:
        raise NotImplementedError

    #: The schema as OBA names it in get_tables and analyze_tables.
    @property
    def oba_schema(self) -> str:
        return self.schema

    def qualify(self, table: str) -> str:
        """*table* as a query names it."""
        return f"{self.schema}.{table}"

    def create_table_sql(self, table: Table) -> list[str]:
        """CREATE TABLE and INSERT for *table*, with its keys declared."""
        columns = [f"{name} {self.types[kind]}" for name, kind in table.columns]
        columns += self.key_clauses(table)
        rows = ", ".join(
            "(" + ", ".join(literal(v) for v in row) + ")" for row in table.rows
        )
        return [
            f"CREATE TABLE {self.qualify(table.name)} ({', '.join(columns)})"
            + self.table_suffix(table),
            f"INSERT INTO {self.qualify(table.name)} VALUES {rows}",
        ]

    def key_clauses(self, table: Table) -> list[str]:
        clauses = ["PRIMARY KEY (id)"]
        clauses += [
            f"FOREIGN KEY ({column}) REFERENCES {self.qualify(target)} (id)"
            for column, target in table.references
        ]
        return clauses

    def table_suffix(self, table: Table) -> str:
        return ""


def _url(name: str, default: str) -> Any:
    return urlsplit(os.environ.get(f"OBA_LIVE_{name.upper()}_URL", default))


def _required(prefix: str, *names: str) -> dict[str, str]:
    """The ``OBA_LIVE_<PREFIX>_<NAME>`` settings; fails when one is missing."""
    found = {n: os.environ.get(f"OBA_LIVE_{prefix}_{n}", "") for n in names}
    missing = [f"OBA_LIVE_{prefix}_{n}" for n, v in found.items() if not v]
    if missing:
        pytest.fail(
            f"{prefix.lower()} is in OBA_LIVE but {', '.join(missing)} "
            "is not set (see docs/development.md, Live database tests)"
        )
    return found


class _SQLAlchemyBackend(Backend):
    """A database the shop is loaded into through SQLAlchemy."""

    def admin_url(self) -> Any:
        raise NotImplementedError

    def run(self, statements: list[str]) -> None:
        from sqlalchemy import create_engine, text

        engine = create_engine(self.admin_url())
        try:
            with engine.begin() as conn:
                for statement in statements:
                    conn.execute(text(statement))
        finally:
            engine.dispose()


class Postgres(_SQLAlchemyBackend):
    name = "postgres"
    db_type = "postgresql"
    types = {"int": "INTEGER", "money": "NUMERIC(12, 2)", "text": "VARCHAR(50)"}

    def __init__(self) -> None:
        super().__init__()
        self.url = _url(
            "postgres", "postgresql://oba:oba-live@localhost:55432/oba_live"
        )

    def admin_url(self) -> Any:
        from sqlalchemy.engine import URL

        u = self.url
        return URL.create(
            "postgresql+psycopg2",
            username=unquote(u.username or ""),
            password=unquote(u.password or ""),
            host=u.hostname,
            port=u.port,
            database=u.path.lstrip("/"),
        )

    def create(self) -> None:
        self.run([f"CREATE SCHEMA {self.schema}"])
        self.owned = True
        self.run(self.shop_sql())

    def drop(self) -> None:
        if self.owned:
            self.run([f"DROP SCHEMA IF EXISTS {self.schema} CASCADE"])

    def connect(self, manager: Any) -> bool:
        u = self.url
        return bool(
            manager.connect_postgresql(
                host=u.hostname,
                port=u.port or 5432,
                database=u.path.lstrip("/"),
                username=unquote(u.username or ""),
                password=unquote(u.password or ""),
            )
        )


class MySQL(_SQLAlchemyBackend):
    name = db_type = "mysql"
    types = {"int": "INT", "money": "DECIMAL(12, 2)", "text": "VARCHAR(50)"}

    def __init__(self) -> None:
        super().__init__()
        # Read by OBA as a user granted SELECT only; loaded as an admin.
        self.url = _url("mysql", "mysql://oba:oba-live@localhost:53306/")
        self.admin = _url("mysql_admin", "mysql://root:oba-live-root@localhost:53306/")
        self.granted = False

    def admin_url(self) -> Any:
        from sqlalchemy.engine import URL

        u = self.admin
        return URL.create(
            "mysql+pymysql",
            username=unquote(u.username or ""),
            password=unquote(u.password or ""),
            host=u.hostname,
            port=u.port,
        )

    @property
    def _grant_target(self) -> str:
        """The schema in a GRANT: "_" is a wildcard there unless escaped."""
        return "`" + self.schema.replace("_", "\\_") + "`.*"

    @property
    def _reader(self) -> str:
        return "'" + unquote(self.url.username or "").replace("'", "''") + "'@'%'"

    def create(self) -> None:
        self.run([f"CREATE DATABASE {self.schema}"])
        self.owned = True
        self.run(self.shop_sql())
        self.run([f"GRANT SELECT ON {self._grant_target} TO {self._reader}"])
        self.granted = True

    def drop(self) -> None:
        if not self.owned:
            return
        try:
            # A grant outlives DROP DATABASE, so it is taken back first. A
            # failure to take it back is reported, after the database is
            # dropped all the same.
            if self.granted:
                self.run([f"REVOKE SELECT ON {self._grant_target} FROM {self._reader}"])
        finally:
            self.run([f"DROP DATABASE IF EXISTS {self.schema}"])

    def connect(self, manager: Any) -> bool:
        u = self.url
        return bool(
            manager.connect_mysql(
                host=u.hostname,
                port=u.port or 3306,
                database=self.schema,
                username=unquote(u.username or ""),
                password=unquote(u.password or ""),
            )
        )


class ClickHouse(_SQLAlchemyBackend):
    name = db_type = "clickhouse"
    # ClickHouse has no foreign keys: OBA infers them from names.
    declares_keys = False
    types = {"int": "Int32", "money": "Decimal(12, 2)", "text": "String"}

    def __init__(self) -> None:
        super().__init__()
        self.url = _url(
            "clickhouse", "clickhouse://oba:oba-live@localhost:58123/oba_live"
        )

    def admin_url(self) -> Any:
        from sqlalchemy.engine import URL

        u = self.url
        return URL.create(
            "clickhouse+http",
            username=unquote(u.username or ""),
            password=unquote(u.password or ""),
            host=u.hostname,
            port=u.port,
            database=u.path.lstrip("/") or "default",
        )

    def run(self, statements: list[str]) -> None:
        # No transactions in ClickHouse: one statement at a time.
        from sqlalchemy import create_engine, text

        engine = create_engine(self.admin_url())
        try:
            with engine.connect() as conn:
                for statement in statements:
                    conn.execute(text(statement))
        finally:
            engine.dispose()

    def key_clauses(self, table: Table) -> list[str]:
        return []

    def table_suffix(self, table: Table) -> str:
        return " ENGINE = MergeTree ORDER BY id"

    def create(self) -> None:
        self.run([f"CREATE DATABASE {self.schema}"])
        self.owned = True
        self.run(self.shop_sql())

    def drop(self) -> None:
        if self.owned:
            self.run([f"DROP DATABASE IF EXISTS {self.schema}"])

    def connect(self, manager: Any) -> bool:
        u = self.url
        return bool(
            manager.connect_clickhouse(
                host=u.hostname,
                port=u.port or 8123,
                database=self.schema,
                username=unquote(u.username or ""),
                password=unquote(u.password or ""),
            )
        )


class Dremio(Backend):
    """Dremio OSS: the shop is written as Iceberg tables to a file source.

    Each run adds a file source of its own (``<schema>_src``) on a directory
    kept for these tests -- ``/oba_live``, a tmpfs of the compose container,
    or ``OBA_LIVE_DREMIO_PATH``, which must exist on the server -- writes the
    shop into a folder of it, and removes the tables and the source again. A
    file source is how Dremio is usually fed, and its folders are what OBA
    lists as schemas -- ``$scratch`` is not among them, and CREATE TABLE AS
    writes Parquet there that Dremio does not list as a table. Iceberg it
    does.

    Dremio has no keys at all, so OBA infers them from names. OSS issues no
    personal access tokens, but takes its own login token the same way, so
    OBA connects by URL and token -- the route it prefers.
    """

    name = db_type = "dremio"
    declares_keys = False
    types = {"int": "INTEGER", "money": "DECIMAL(12, 2)", "text": "VARCHAR"}

    def __init__(self) -> None:
        super().__init__()
        u = _url("dremio", "http://oba:oba-live-1@localhost:59047")
        self.base = f"{u.scheme}://{u.hostname}:{u.port or 9047}"
        self.user = unquote(u.username or "")
        self.password = unquote(u.password or "")
        self.path = os.environ.get("OBA_LIVE_DREMIO_PATH") or "/oba_live"
        self.source = f"{self.schema}_src"
        self.source_id = ""
        #: The tables this run wrote, which are all it drops.
        self.created: list[str] = []
        self._token = ""

    @property
    def oba_schema(self) -> str:
        return f"{self.source}.{self.schema}"

    def qualify(self, table: str) -> str:
        return f"{self.source}.{self.schema}.{table}"

    def add_source(self) -> None:
        """Add this run's file source."""
        import httpx

        source = {
            "entityType": "source",
            "name": self.source,
            "type": "NAS",
            "config": {"path": self.path, "defaultCtasFormat": "ICEBERG"},
        }
        reply = httpx.post(
            f"{self.base}/api/v3/catalog",
            json=source,
            headers={"Authorization": f"Bearer {self.token()}"},
            timeout=60,
        )
        if reply.status_code >= 400:
            raise RuntimeError(
                f"Dremio refused a file source {self.source} on {self.path} "
                "(the name may be taken; OBA_LIVE_DREMIO_PATH must exist on the "
                f"server): {reply.text}"
            )
        self.source_id = str(reply.json()["id"])

    def remove_source(self) -> None:
        """Remove the file source this run added."""
        import httpx

        httpx.delete(
            f"{self.base}/api/v3/catalog/{self.source_id}",
            headers={"Authorization": f"Bearer {self.token()}"},
            timeout=60,
        ).raise_for_status()

    def token(self) -> str:
        """A login token; creates the first user on a fresh server."""
        import httpx

        if self._token:
            return self._token
        login = {"userName": self.user, "password": self.password}
        reply = httpx.post(f"{self.base}/apiv2/login", json=login, timeout=30)
        if reply.status_code != 200:
            # A fresh Dremio has no user: the first one is made this way.
            first = {
                "userName": self.user,
                "firstName": "OBA",
                "lastName": "Live",
                "email": "oba-live@example.invalid",
                "createdAt": 1,
                "password": self.password,
            }
            made = httpx.put(
                f"{self.base}/apiv2/bootstrap/firstuser",
                json=first,
                headers={"Authorization": "_dremionull"},
                timeout=30,
            )
            made.raise_for_status()
            reply = httpx.post(f"{self.base}/apiv2/login", json=login, timeout=30)
        reply.raise_for_status()
        self._token = str(reply.json()["token"])
        return self._token

    def run(self, statements: list[str]) -> None:
        import time

        import httpx

        headers = {"Authorization": f"Bearer {self.token()}"}
        for statement in statements:
            job = httpx.post(
                f"{self.base}/api/v3/sql",
                json={"sql": statement},
                headers=headers,
                timeout=30,
            )
            job.raise_for_status()
            job_id = job.json()["id"]
            deadline = time.monotonic() + 120
            while True:
                state = httpx.get(
                    f"{self.base}/api/v3/job/{job_id}", headers=headers, timeout=30
                ).json()
                if state["jobState"] == "COMPLETED":
                    break
                if state["jobState"] in ("FAILED", "CANCELED"):
                    raise RuntimeError(f"{statement}: {state.get('errorMessage')}")
                if time.monotonic() > deadline:
                    raise TimeoutError(statement)
                time.sleep(0.5)

    def create(self) -> None:
        self.add_source()
        self.owned = True
        for table in SHOP:
            casts = ", ".join(
                f"CAST({name} AS {self.types[kind]}) AS {name}"
                for name, kind in table.columns
            )
            rows = ", ".join(
                "(" + ", ".join(literal(v) for v in row) + ")" for row in table.rows
            )
            names = ", ".join(name for name, _ in table.columns)
            self.run(
                [
                    f"CREATE TABLE {self.qualify(table.name)} AS SELECT {casts} "
                    f"FROM (VALUES {rows}) AS t({names})"
                ]
            )
            # The directory under a new source may hold a table already: only
            # the ones this run wrote are its own.
            self.created.append(table.name)

    def drop(self) -> None:
        if not self.owned:
            return
        # The tables first: removing a source leaves its files behind. Each
        # is tried, and the first failure is raised once the source is gone.
        failures: list[Exception] = []
        for name in self.created:
            try:
                self.run([f"DROP TABLE {self.qualify(name)}"])
            except Exception as error:  # raised below
                failures.append(error)
        self.remove_source()
        if failures:
            raise failures[0]

    def connect(self, manager: Any) -> bool:
        return bool(manager.connect_dremio(uri=self.base, pat=self.token()))


class Snowflake(Backend):
    """Snowflake keeps declared keys without enforcing them; OBA reads them."""

    name = db_type = "snowflake"
    types = {"int": "INTEGER", "money": "NUMBER(12, 2)", "text": "VARCHAR(50)"}

    def __init__(self) -> None:
        super().__init__()
        self.settings = _required(
            "SNOWFLAKE", "ACCOUNT", "USER", "PASSWORD", "WAREHOUSE", "DATABASE"
        )
        self.role = os.environ.get("OBA_LIVE_SNOWFLAKE_ROLE") or None
        # Unquoted names are stored upper-case, which is how OBA lists them.
        self.schema = self.schema.upper()

    def run(self, statements: list[str]) -> None:
        import snowflake.connector

        s = self.settings
        conn = snowflake.connector.connect(
            account=s["ACCOUNT"],
            user=s["USER"],
            password=s["PASSWORD"],
            warehouse=s["WAREHOUSE"],
            database=s["DATABASE"],
            role=self.role,
        )
        try:
            with conn.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        finally:
            conn.close()

    def create(self) -> None:
        self.run([f"CREATE SCHEMA {self.schema}"])
        self.owned = True
        self.run(self.shop_sql())

    def drop(self) -> None:
        if self.owned:
            self.run([f"DROP SCHEMA IF EXISTS {self.schema} CASCADE"])

    def connect(self, manager: Any) -> bool:
        s = self.settings
        return bool(
            manager.connect_snowflake(
                account=s["ACCOUNT"],
                username=s["USER"],
                password=s["PASSWORD"],
                warehouse=s["WAREHOUSE"],
                database=s["DATABASE"],
                schema=self.schema,
                role=self.role,
            )
        )


class Databricks(Backend):
    """Unity Catalog keeps declared keys as information; hive_metastore none."""

    name = db_type = "databricks"
    types = {"int": "INT", "money": "DECIMAL(12, 2)", "text": "STRING"}

    def __init__(self) -> None:
        super().__init__()
        self.settings = _required("DATABRICKS", "HOST", "HTTP_PATH", "TOKEN")
        self.catalog = os.environ.get("OBA_LIVE_DATABRICKS_CATALOG") or "main"
        self.declares_keys = self.catalog != "hive_metastore"

    def qualify(self, table: str) -> str:
        return f"{self.catalog}.{self.schema}.{table}"

    def key_clauses(self, table: Table) -> list[str]:
        if not self.declares_keys:
            return []
        clauses = [f"CONSTRAINT pk_{table.name} PRIMARY KEY (id)"]
        clauses += [
            f"CONSTRAINT fk_{table.name}_{column} FOREIGN KEY ({column}) "
            f"REFERENCES {self.qualify(target)} (id)"
            for column, target in table.references
        ]
        return clauses

    def create_table_sql(self, table: Table) -> list[str]:
        statements = super().create_table_sql(table)
        # A primary key column must be NOT NULL.
        return [statements[0].replace("id INT,", "id INT NOT NULL,", 1), statements[1]]

    def run(self, statements: list[str]) -> None:
        from databricks import sql as databricks_sql

        s = self.settings
        with (
            databricks_sql.connect(
                server_hostname=s["HOST"],
                http_path=s["HTTP_PATH"],
                access_token=s["TOKEN"],
            ) as conn,
            conn.cursor() as cursor,
        ):
            for statement in statements:
                cursor.execute(statement)

    def create(self) -> None:
        self.run([f"CREATE SCHEMA {self.catalog}.{self.schema}"])
        self.owned = True
        self.run(self.shop_sql())

    def drop(self) -> None:
        if self.owned:
            self.run([f"DROP SCHEMA IF EXISTS {self.catalog}.{self.schema} CASCADE"])

    def connect(self, manager: Any) -> bool:
        s = self.settings
        return bool(
            manager.connect_databricks(
                server_hostname=s["HOST"],
                http_path=s["HTTP_PATH"],
                access_token=s["TOKEN"],
                catalog=self.catalog,
                schema=self.schema,
            )
        )


BACKENDS: dict[str, type[Backend]] = {
    b.name: b for b in (Postgres, MySQL, ClickHouse, Dremio, Snowflake, Databricks)
}


def requested() -> set[str]:
    """The databases OBA_LIVE names; an unknown name is an error."""
    names = {n.strip().lower() for n in os.environ.get("OBA_LIVE", "").split(",")}
    names.discard("")
    if "all" in names:
        return set(BACKENDS)
    unknown = names - set(BACKENDS)
    if unknown:
        raise pytest.UsageError(
            f"OBA_LIVE names {', '.join(sorted(unknown))}; "
            f"known: {', '.join(sorted(BACKENDS))}"
        )
    return names


@dataclass
class Live:
    """A database with the shop loaded, and OBA connected to it."""

    backend: Backend
    manager: Any

    @property
    def schema(self) -> str:
        return self.backend.oba_schema

    def q(self, table: str) -> str:
        return self.backend.qualify(table)


@pytest.fixture(scope="module", params=sorted(BACKENDS))
def live(request: pytest.FixtureRequest) -> Iterator[Live]:
    name = request.param
    if name not in requested():
        pytest.skip(f"{name} is not in OBA_LIVE")

    from src.database_manager import DatabaseManager

    backend = BACKENDS[name]()
    # Dropped whatever happens from here: a load that fails halfway leaves a
    # schema behind otherwise. Every drop tolerates what was never created.
    try:
        backend.create()
        manager = DatabaseManager()
        try:
            assert backend.connect(manager), f"OBA could not connect to {name}"
            yield Live(backend, manager)
        finally:
            manager.disconnect()
    finally:
        backend.drop()
