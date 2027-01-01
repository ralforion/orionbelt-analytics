# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Ontology-Based Query Check (OBQC) validator for semantic SQL validation.

This module provides deterministic, rule-based validation of SQL queries against
an RDF/OWL ontology, detecting schema violations, type mismatches, invalid joins,
and fan-trap patterns without using LLM.
"""

import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from typing import Any, ClassVar, NamedTuple

import sqlglot
from rdflib import Graph, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD
from rdflib.term import Node
from sqlglot import exp
from sqlglot.errors import ParseError

from .constant_values import kind_of
from .constants import DB_SQLGLOT_DIALECTS, OBA_NAMESPACE
from .derived_inlining import (
    DOUBLED,
    ELSEWHERE,
    OPEN,
    Required,
    Schema,
    Visible,
    conjuncts,
    inlined,
    keeps_unmatched,
    marks_repeats,
    worth_inlining,
)
from .fan_trap_examples import (
    SHAPE_LEGS,
    SHAPE_SEMI_JOIN,
    Link,
    only_with,
    semi_join,
    union_all_legs,
)
from .group_grain import (
    Catalog,
    Folds,
    Keyed,
    Merged,
    common_kind,
    decimal_kind,
    folded,
    kept_once,
    one_row_per_group,
    only_tests,
    output_at,
    unplaced,
)
from .name_suggestions import (
    LIMIT,
    Match,
    closest,
    did_you_mean,
    identifier,
    listing,
    sql_name,
)
from .null_logic import may_hold, stated
from .personal_data import enabled as personal_data_enabled
from .relation_rows import KeysOf, TableKeys, time_kind, value_columns
from .relation_uses import is_distinct
from .relationship_validation import (
    STATUS_CONFIRMED,
    STATUS_PARTIAL,
    STATUS_REFUTED,
    STATUS_TARGET_NOT_UNIQUE,
    column_pairs,
    is_composite_key,
    why_not_checkable,
)
from .result_lineage import Known, result_columns
from .table_families import FamilyIndex

logger = logging.getLogger(__name__)


class OBQCIssueType(Enum):
    """Categories of OBQC validation issues."""

    TABLE_NOT_FOUND = "table_not_found"
    COLUMN_NOT_FOUND = "column_not_found"
    TYPE_MISMATCH = "type_mismatch"
    INVALID_JOIN = "invalid_join"
    MISSING_JOIN_CONDITION = "missing_join_condition"
    FAN_TRAP_DETECTED = "fan_trap_detected"
    NON_AGGREGATED_COLUMN = "non_aggregated_column"
    AMBIGUOUS_COLUMN = "ambiguous_column"
    VIEW_NOT_JOINABLE = "view_not_joinable"
    INVALID_AGGREGATION = "invalid_aggregation"
    DATE_FORMAT_MISMATCH = "date_format_mismatch"
    CROSS_FAMILY_JOIN = "cross_family_join"
    PERSONAL_DATA = "personal_data"


class OBQCSeverity(Enum):
    """Severity levels for OBQC issues."""

    ERROR = "error"  # Query will fail or produce incorrect results
    WARNING = "warning"  # Query may have issues or suboptimal patterns
    INFO = "info"  # Informational note about query structure


# Schemas holding database metadata rather than user data, per dialect. Tables
# here are never part of a generated ontology -- that describes the user's
# schema -- so requiring them to appear in it blocks legitimate catalog queries
# such as "SELECT table_name FROM information_schema.tables".
#
# This is not a security decision: src/security.py separately blocks the
# privilege-bearing views (information_schema.*_privileges, pg_catalog.pg_authid
# and friends) and permits the rest, so exempting these from the ontology rule
# follows the security policy instead of widening it.
CATALOG_SCHEMAS = frozenset(
    {
        "information_schema",  # ANSI: PostgreSQL, MySQL, Snowflake, Databricks, ...
        "pg_catalog",  # PostgreSQL
        "pg_toast",  # PostgreSQL
        "performance_schema",  # MySQL runtime statistics
        "sys",  # Dremio metadata views
        "system",  # ClickHouse
        "snowflake",  # Snowflake (snowflake.account_usage)
        "sqlite_schema",  # SQLite
        "sqlite_master",  # SQLite (legacy name)
    }
)

# Deliberately NOT listed above: MySQL's "mysql" schema. It is not a metadata
# catalog but the server's own data -- mysql.user holds account names and
# password hashes, mysql.db and mysql.tables_priv hold grants. Exempting it
# would have let those through on the grounds that they are "catalog tables",
# which they are not. src/security.py blocks them outright.


# Where a SELECT alias may be referenced, keyed by the database type callers
# pass to validate() (not the sqlglot parsing dialect -- dremio parses as
# trino, but is configured here under its own name).
#
# ORDER BY and GROUP BY see the select list's output names everywhere. HAVING
# is where the dialects diverge, checked against vendor documentation:
#
#   postgresql  no   an output name may be used in GROUP BY and ORDER BY but
#                    not in WHERE or HAVING (PostgreSQL SELECT reference)
#   mysql       yes  permitted in HAVING
#   clickhouse  yes  "reference aggregation results from SELECT clause in
#                    HAVING clause by their alias" (HAVING clause docs)
#   snowflake   yes  "expressions in the SELECT list can be referred to by the
#                    column alias defined in the list" (HAVING docs)
#   databricks  yes  resolvable in HAVING, though a real column of the same
#                    name wins over the alias (name-resolution docs)
#   bigquery    yes  aliases are visible to GROUP BY, HAVING and ORDER BY
#   duckdb      yes  verified directly against duckdb 1.5.5 -- it accepts an
#                    alias in every clause, WHERE included
#   dremio      ?    Trino's SELECT docs describe GROUP BY and ORDER BY in
#                    terms of input columns and ordinals without stating
#                    whether an output alias resolves. Left permissive; see
#                    below for why the unknown case errs that way.
#
# The default is permissive because OBQC errors block execution. Wrongly
# allowing an alias costs nothing -- the database rejects the query itself,
# with a better message. Wrongly forbidding one stops a query that would have
# run. So a clause is only closed off where documentation says it is closed,
# which today means PostgreSQL's HAVING.
DEFAULT_ALIAS_VISIBLE_CLAUSES = ("order", "group", "having", "qualify")

ALIAS_VISIBLE_CLAUSES = {
    "postgresql": ("order", "group", "qualify"),
    # DuckDB resolves aliases laterally, including in WHERE.
    "duckdb": ("order", "group", "having", "qualify", "where"),
}

# Dialects where an output name is only recognised as a whole sort or group
# key, never inside a larger expression. PostgreSQL's ORDER BY documentation
# is explicit that an output name may be used as a sort key but that anything
# more than a bare name is evaluated as an expression over input columns, so
# "ORDER BY t + 1" fails there while DuckDB -- checked against 1.5.5 --
# accepts it. Listed rather than defaulted for the usual reason: forbidding it
# where it is legal would block a query the database would have run.
ALIAS_STANDALONE_ONLY = frozenset({"postgresql"})

# A string literal holding a date or timestamp. SQL has no date literal syntax
# in common use -- every dialect accepts a string and converts it -- so reading
# these as plain strings reported "order_date >= '2024-01-01'" as a mismatch.
# Only consulted against a temporal column: on its own such a literal is still
# a string, and "email = '2024-01-01'" is an ordinary string comparison.
TEMPORAL_LITERAL = re.compile(
    r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$"
)

# The fan-trap findings OBQC can report, strongest first. Named here so the
# rules, the response and the documentation cannot drift apart -- each has gone
# stale separately while this was built.
KIND_MEASURE_ACROSS_FAN_OUT = "measure_across_fan_out"
KIND_DISJOINT_FACTS = "disjoint_facts"
KIND_MULTIPLE_FAN_OUT_JOINS = "multiple_fan_out_joins"
KIND_CONDITIONAL_ROW_COUNT = "conditional_row_count"
KIND_DISTINCT_MEASURE = "distinct_measure_across_fan_out"
KIND_ROW_COUNT = "row_count_across_fan_out"

#: Appended to a fan-trap suggestion whose finding carries a sketch.
SKETCH_NOTE = (
    " A sketch of the fix, with this query's tables and join columns, is in "
    "obqc_fan_trap.findings (example); complete its <...> placeholders."
)

FAN_TRAP_KINDS = (
    KIND_MEASURE_ACROSS_FAN_OUT,
    KIND_DISJOINT_FACTS,
    KIND_MULTIPLE_FAN_OUT_JOINS,
    KIND_CONDITIONAL_ROW_COUNT,
    KIND_DISTINCT_MEASURE,
    KIND_ROW_COUNT,
)

# Kinds that are reported without blocking, whatever the policy: the same SQL
# is right for one question and wrong for another.
WARNING_ONLY_KINDS = frozenset(
    {KIND_CONDITIONAL_ROW_COUNT, KIND_DISTINCT_MEASURE, KIND_ROW_COUNT}
)

# The XSD types of a column, by the kind of value src.group_grain compares:
# exact numbers apart from approximate ones, which round distinct keys alike.
_XSD_KINDS = {
    **dict.fromkeys(
        (
            "integer",
            "int",
            "long",
            "short",
            "byte",
            "decimal",
            "nonnegativeinteger",
            "nonpositiveinteger",
            "positiveinteger",
            "negativeinteger",
            "unsignedlong",
            "unsignedint",
            "unsignedshort",
            "unsignedbyte",
        ),
        "exact",
    ),
    **dict.fromkeys(("float", "double"), "approx"),
    **dict.fromkeys(("string", "normalizedstring", "token", "anyuri"), "text"),
    # xsd:dateTime and xsd:time have no kind, as their SQL types have none.
    "date": "date",
    "boolean": "boolean",
}


# A column's SQL type, by the kind of value src.group_grain compares. Read
# before its XSD type, which says what the column means rather than how the
# database compares it: the ontology writes a DOUBLE named like a count
# (last_item_number) as xsd:integer, and a UUID or bytes as xsd:string.
_SQL_KINDS = {
    **dict.fromkeys(
        (
            "int",
            "integer",
            "bigint",
            "smallint",
            "tinyint",
            "mediumint",
            "ubigint",
            "uinteger",
            "usmallint",
            "utinyint",
            "int2",
            "int4",
            "int8",
            "int16",
            "int32",
            "int64",
            "uint8",
            "uint16",
            "uint32",
            "uint64",
            "serial",
            "smallserial",
            "bigserial",
            "decimal",
            "numeric",
            "number",
            "dec",
            "decimal32",
            "decimal64",
            "decimal128",
            "decimal256",
            "bignumeric",
            "bigdecimal",
        ),
        "exact",
    ),
    # 128- and 256-bit integers have no kind, so they prove no key: DuckDB
    # meets a HUGEINT and a UHUGEINT as a DOUBLE, which rounds two keys to
    # one, and how each database compares them with other integers is not
    # something to rely on.
    **dict.fromkeys(
        (
            "float",
            "float4",
            "float8",
            "float16",
            "float32",
            "float64",
            "double",
            "real",
            "binary_float",
            "binary_double",
            "bfloat16",
        ),
        "approx",
    ),
    **dict.fromkeys(
        (
            "char",
            "character",
            "varchar",
            "varchar2",
            "nchar",
            "nvarchar",
            "nvarchar2",
            "bpchar",
            "text",
            "tinytext",
            "mediumtext",
            "longtext",
            "string",
            "clob",
            "nclob",
            "fixedstring",
            "citext",
        ),
        "text",
    ),
    **dict.fromkeys(("uuid", "uniqueidentifier"), "uuid"),
    **dict.fromkeys(
        (
            "blob",
            "tinyblob",
            "mediumblob",
            "longblob",
            "binary",
            "varbinary",
            "bytea",
            "bytes",
        ),
        "binary",
    ),
    "interval": "interval",
    # A date compares as a date. A timestamp or time of day has no kind: one
    # with a time zone and one without convert through the session's zone,
    # where a daylight-saving change makes two local times one instant
    # (02:30 and 03:30 on 29 March 2026 in Europe/Berlin), and which is
    # which depends on the database -- TIMESTAMP has a zone in MySQL,
    # BigQuery and Databricks and none in PostgreSQL and DuckDB.
    **dict.fromkeys(("date", "date32"), "date"),
    **dict.fromkeys(("bool", "boolean"), "boolean"),
}

#: Wrappers around a ClickHouse type that change nothing about comparing it.
_SQL_TYPE_WRAPPER = re.compile(r"^(?:nullable|lowcardinality)\s*\((.*)\)$")


def _sql_kind(sql_type: str) -> str:
    """The kind of value a SQL type holds; "" when the type is not known."""
    written = (sql_type or "").strip().lower()
    while wrapped := _SQL_TYPE_WRAPPER.match(written):
        written = wrapped.group(1).strip()
    name = re.match(r"[a-z_][a-z0-9_]*", written)
    kind = _SQL_KINDS.get(name.group(0), "") if name else ""
    digits = re.match(r"[a-z_][a-z0-9_]*\s*\((\d+)\s*(?:,\s*(-?\d+)\s*)?\)", written)
    if name is None or kind != "exact" or digits is None:
        return kind
    first, second = int(digits[1]), int(digits[2] or 0)
    if name.group(0) in _DECIMAL_WIDTHS:  # Decimal64(2): its scale
        return decimal_kind(_DECIMAL_WIDTHS[name.group(0)], first)
    if name.group(0) in _DECIMAL_NAMES:
        return decimal_kind(first, second)
    return kind  # INT(11): a display width


#: Integer types of 32 bits at most. Not INT8: 64 bits in PostgreSQL.
_NARROW_INTEGERS = frozenset(
    {
        "int",
        "integer",
        "int4",
        "int32",
        "uint32",
        "uinteger",
        "mediumint",
        "smallint",
        "usmallint",
        "int2",
        "int16",
        "uint16",
        "tinyint",
        "utinyint",
        "uint8",
        "serial",
        "smallserial",
    }
)

#: Dialects whose INTEGER is wider: of 64 bits, or of 38 digits.
_WIDE_INTEGERS = frozenset({"bigquery", "snowflake"})

#: SQL types whose digits their parameters state, as precision and scale.
_DECIMAL_NAMES = frozenset(
    {"decimal", "numeric", "number", "dec", "bignumeric", "bigdecimal"}
)

#: ClickHouse's decimals, whose one parameter is the scale -> their precision.
_DECIMAL_WIDTHS = {
    "decimal32": 9,
    "decimal64": 18,
    "decimal128": 38,
    "decimal256": 76,
}


#: Dialects whose text equality may match keys their unique index keeps
#: apart. DuckDB checks a key byte for byte but compares by the column's
#: collation: 'a' and 'A' are two keys of a VARCHAR COLLATE NOCASE column,
#: and both equal 'a' -- and its catalog reports that column as VARCHAR.
_TEXT_KEYS_MERGE = frozenset({"duckdb"})

#: Join kinds that pair a row with every row matching it, as sqlglot names
#: them. A SEMI or ANTI join keeps a row or drops it, and ClickHouse's ANY
#: pairs it with one match at most; ClickHouse's ALL is the ordinary join.
_PAIRING_KINDS = frozenset({"", "INNER", "OUTER", "CROSS", "STRAIGHT_JOIN", "ALL"})

#: Join kinds that keep no row their condition refuses, where no side is kept.
_MATCHING_KINDS = _PAIRING_KINDS - {"OUTER"} | {"SEMI", "ANY", "ASOF"}

#: Join methods, as sqlglot records them, that pair a row with one row at
#: most: ASOF with the nearest match, POSITIONAL with the row in the same
#: place. NATURAL is an ordinary join on the columns of the same name.
_BOUNDED_METHODS = frozenset({"ASOF", "POSITIONAL"})

#: Dialects that read an unqualified name two relations have from the
#: ``FROM`` relation rather than refuse it: ClickHouse does with one join
#: (``single_join_prefer_left_table``), so ``SUM(total)`` over ``orders o
#: JOIN order_items i`` sums ``o.total``, and refuses it with more.
_FROM_FIRST = frozenset({"clickhouse"})

#: Dialects that read a table by its own name beside an alias for it:
#: SELECT orders.total FROM orders AS o.
_READ_HIDDEN_NAMES = frozenset({"clickhouse"})

#: Dialects that read an unqualified name a USING or NATURAL join folded
#: into one column as that column, though a later relation has one of that
#: name too: DuckDB does (``JOIN order_items i ON i.order_id = order_id``
#: after ``orders o JOIN order_meta m USING (order_id)`` compares with the
#: orders'); PostgreSQL, MySQL and ClickHouse refuse it as ambiguous.
_USING_FIRST = frozenset({"duckdb"})


def _value_kind(column: "ColumnSchema", dialect: str = "") -> str:
    """The kind of value *column* holds, for src.group_grain; "" if unknown.

    The SQL type first; the XSD type only for a column whose SQL type the
    ontology does not state. Text has no kind where its equality may merge
    keys (:data:`_TEXT_KEYS_MERGE`).
    """
    if column.sql_type_declared and column.sql_data_type:
        kind = _sql_kind(column.sql_data_type)
    elif column.xsd_type is None:
        kind = ""
    else:
        kind = _XSD_KINDS.get(str(column.xsd_type).rsplit("#", 1)[-1].lower(), "")
    return "" if kind == "text" and dialect in _TEXT_KEYS_MERGE else kind


def _sized_kind(column: "ColumnSchema", dialect: str) -> str:
    """:func:`_value_kind`, "float" or "double" for an approximate number.

    As *dialect* reads the type: ``FLOAT`` has 24 bits in DuckDB, 53 in
    PostgreSQL. "approx" where the ontology does not state it. And
    "exact(38,?)" for a decimal it states no digits of, and a time as
    :func:`src.relation_rows.time_kind` names it.
    """
    kind = _value_kind(column)
    if not kind and column.sql_type_declared and column.sql_data_type:
        return time_kind(column.sql_data_type, dialect)
    if kind == "exact":
        stated = column.sql_type_declared and column.sql_data_type
        written = str(stated or column.xsd_type or "").rsplit("#", 1)[-1].lower()
        whole = written not in _DECIMAL_NAMES
        return kind if whole else "exact(38,?)"
    if kind != "approx" or not (column.sql_type_declared and column.sql_data_type):
        return kind
    try:
        to = exp.DataType.build(column.sql_data_type, dialect=dialect)
    except ParseError:
        return kind
    return kind_of(exp.Cast(this=exp.Null(), to=to)) or kind


# Comparison operators that can relate two tables. A join condition is not
# always an equality: "ON a.starts < b.ends" is an ordinary theta join.
COMPARISON_TYPES = (exp.EQ, exp.NullSafeEQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)

# XSD type names the ontology uses for dates and times.
TEMPORAL_XSD_TYPES = frozenset({"date", "datetime", "time", "gyear", "gyearmonth"})


def derive_view_columns(definition: str | None, dialect: str = "postgres") -> set[str]:
    """Derive a view's output column names from its definition.

    Returns an empty set whenever the answer is not certain, and the caller
    reads that as "do not check this view's columns". Being wrong in the
    permissive direction costs a missed error; being wrong the other way
    blocks a correct query, which is the failure this whole exemption exists
    to prevent.

    Uncertain means: no definition (PostgreSQL withholds the body from
    non-owners), a body that does not parse (view SQL comes back in
    dialect-specific forms), or a ``SELECT *`` whose output depends on tables
    resolved at creation time.

    Args:
        definition: The view's SQL body, if the backend exposed it.
        dialect: sqlglot dialect name for parsing.

    Returns:
        Lower-cased output column names, or an empty set when not derivable.
    """
    if not definition:
        return set()

    try:
        parsed = sqlglot.parse_one(definition, dialect=dialect)
    except Exception as e:
        logger.debug(f"Could not parse view definition ({e}); columns unchecked.")
        return set()

    # An explicit column header renames the whole output:
    # "CREATE VIEW v (user_id, user_name) AS SELECT id, name ..." exposes
    # user_id/user_name, not id/name. The header wins over the select list, and
    # it is authoritative even when the body selects * -- so this is checked
    # before anything reads the projections. DuckDB returns the full CREATE
    # statement from duckdb_views(), which is how this shape reaches us.
    if isinstance(parsed, exp.Create) and isinstance(parsed.this, exp.Schema):
        declared = [ident.name for ident in parsed.this.expressions if ident.name]
        if declared:
            return {name.lower() for name in declared}

    select = parsed.find(exp.Select)
    if select is None:
        return set()

    columns: set[str] = set()
    for projection in select.expressions:
        # A star anywhere means the output list is not knowable from the text.
        if isinstance(projection, exp.Star) or projection.find(exp.Star):
            return set()

        name = projection.alias_or_name
        if not name:
            # An unnamed expression (e.g. a bare literal) leaves the column
            # name up to the database, so the set would be incomplete.
            return set()
        columns.add(name.lower())

    return columns


@dataclass
class OBQCIssue:
    """Single OBQC validation issue."""

    issue_type: OBQCIssueType
    severity: OBQCSeverity
    message: str
    location: str | None = None
    suggestion: str | None = None
    related_entities: list[str] = field(default_factory=list)
    # For a name the query got wrong: the names it may have meant, best first,
    # as the query should write them. The suggestion says the same in words.
    did_you_mean: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Written:
    """How a column reference qualifies, and could qualify, each table."""

    #: Its own qualifier as the query wrote it (``o``, ``public.orders``), or
    #: None when it has none.
    qualifier: str | None
    #: ``(table, qualifier)`` of every table, not CTE, it could see, innermost
    #: first: the alias when the query gave one, else the name as written --
    #: its last part, or all of it where that alone would be ambiguous.
    sources: tuple[tuple[str, str], ...] = ()
    #: The names an alias gives the columns of its table, if it does. Which of
    #: the table's own are left is not known, so none is offered.
    listed: tuple[str, ...] = ()


class _Relation(NamedTuple):
    """A relation of a SELECT, as the references of the query see it."""

    #: Its name, lower-cased, and as the query wrote it; None without one.
    name: str | None
    written: str | None
    #: Its columns; None where they are not known.
    outputs: frozenset[str] | None
    #: The table or CTE it reads, lower-cased; "" for any other relation.
    of: str
    #: Those of its columns that are certain to go by that name.
    certain: frozenset[str] | None


class _Listing(NamedTuple):
    """The columns of a table by the names its alias lists, lower-cased."""

    #: The table's own column for each name.
    own: dict[str, str]
    #: The names ``*`` returns, in order.
    starred: tuple[str, ...]


class _Stray(NamedTuple):
    """A column reference whose qualifier names nothing it can see."""

    #: The reference as the query wrote it, its qualifier and its column.
    written: str
    qualifier: str
    column: str
    #: What is in sight that has the column, as the query could write it.
    having: tuple[str, ...]
    #: The aliases that hide a table of that name.
    aliases: tuple[str, ...]
    #: Whether a SEMI or ANTI join tests for a relation of that name.
    tested: bool


@dataclass(frozen=True)
class _Source:
    """A relation a reference can see, and how it can name it."""

    #: The table's name, for its columns; None for a relation whose columns
    #: the ontology does not describe (a CTE, a derived table, ``UNNEST``),
    #: which is never offered but still takes the name it goes by.
    table: str | None
    #: The name a bare qualifier would match, lower-cased: the alias, or the
    #: last part of the name.
    known_as: str
    #: The alias, or the last part of the name as written (``orders``).
    short: str
    #: The alias, or the whole name as written (``sales.orders``).
    full: str


#: On a table whose alias named its columns, once the query is read by the
#: table's own (OBQCValidator._read_listed_columns): the names it had.
_LISTED = "listed"

#: On a column reference that is reported already, or known to be right.
_SETTLED = "settled"


def _listed(table: exp.Expr) -> tuple[str, ...]:
    """The names an alias gives the columns of *table*: ``AS u(uid, uname)``."""
    alias = table.args.get("alias")
    if not isinstance(alias, exp.TableAlias):
        return ()
    return tuple(column.name.lower() for column in alias.columns)


def _qualified(seen: Iterable[_Source]) -> tuple[tuple[str, str], ...]:
    """``(table, qualifier)`` of each source, as a reference can name it.

    The alias, when the table has one: its name is then out of sight. Else
    the name, its last part when nothing else in sight is known by that, all
    of it as written when something is -- beside ``archive.orders``,
    ``orders`` is ambiguous, ``sales.orders`` is not.
    """
    sources = tuple(seen)
    known = Counter(s.known_as for s in sources)
    return tuple(
        dict.fromkeys(
            (s.table, s.short if known[s.known_as] == 1 else s.full)
            for s in sources
            if s.table is not None
        )
    )


def _renamed(
    outputs: tuple[str, ...] | None, columns: list[str]
) -> tuple[str, ...] | None:
    """*outputs* under a column alias list: renamed by position, the rest kept.

    Unknown outputs stay unknown: ``(SELECT * ...) d(customer_id)`` renames
    the first column only, and the others are whatever the star holds.
    """
    if outputs is None or not columns:
        return outputs
    return (*columns, *outputs[len(columns) :])


def _names(outputs: tuple[str, ...] | None) -> frozenset[str] | None:
    """The named ones of *outputs*; None when they are not known."""
    return None if outputs is None else frozenset(n for n in outputs if n)


@dataclass
class OBQCResult:
    """Complete OBQC validation result."""

    is_valid: bool
    issues: list[OBQCIssue] = field(default_factory=list)
    parsed_tables: list[str] = field(default_factory=list)
    # Bare names of tables referenced through a database catalog schema
    # (information_schema and friends). They are legitimately absent from the
    # ontology, which describes user data, so ontology-existence rules skip them.
    catalog_tables: set[str] = field(default_factory=set)
    # Lower-cased WITH aliases the query referred to, for reporting. The rules
    # do not consult this: whether a reference is a CTE is a property of that
    # reference, not of its name, and is decided where the reference appears.
    cte_names: set[str] = field(default_factory=set)
    # Table references the ontology is expected to describe: every name in
    # parsed_tables except those that resolved to a CTE where they appear.
    checked_tables: list[str] = field(default_factory=list)
    parsed_columns: list[str] = field(default_factory=list)
    # Lower-cased SELECT aliases referenced from ORDER BY / GROUP BY / HAVING.
    # They resolve to select-list output, not to any table's column.
    select_aliases: set[str] = field(default_factory=set)
    # (column reference, tables it may resolve against) per occurrence. Name
    # resolution is scoped to the SELECT a column appears in plus its enclosing
    # ones, so a subquery's tables cannot answer for the outer query.
    # Each also says how the reference qualifies the tables it could see, so a
    # suggestion for it is written the way it can be.
    column_scopes: list[
        tuple[str, tuple[tuple[tuple[str, bool], ...], ...], _Written]
    ] = field(default_factory=list)
    parsed_joins: list[dict[str, Any]] = field(default_factory=list)
    # Column references whose qualifier names nothing the reference can see.
    stray_qualifiers: list[_Stray] = field(default_factory=list)
    # Tables of each SELECT that applies an aggregate, in its own scope. Only
    # these can be multiplied by that SELECT's joins, so fan-trap rules judge
    # them rather than every table named anywhere in the query.
    aggregating_scopes: list[tuple[str, ...]] = field(default_factory=list)
    has_aggregation: bool = False
    has_group_by: bool = False
    fan_trap_risk: bool = False
    # One entry per fan-trap finding, as data rather than prose: a consumer
    # that keys off fields (an agent reading "success") must be able to see a
    # corrupted aggregate without parsing an English sentence out of warnings.
    fan_trap_findings: list[dict[str, Any]] = field(default_factory=list)
    # Whether the fan-trap verdict actually stopped the query. Computed from
    # the issues that were raised, so it starts false: a run that returns
    # before the rules execute blocked nothing, and saying otherwise
    # contradicted the field's own meaning.
    fan_trap_blocking: bool = False
    # Whether the fan-trap rules actually ran. False means "not checked", which
    # is not the same answer as "nothing found" -- without it, a query validated
    # with no ontology loaded reported detected=false and read as a clean bill
    # of health.
    fan_trap_evaluated: bool = False
    # Whether allow_fan_out actually downgraded a finding that would otherwise
    # have blocked. Distinct from fan_trap_risk, which is also true for
    # findings that never block, so a caller who passed nothing is not told
    # they accepted a risk.
    fan_trap_overridden: bool = False
    ontology_compatible: bool = True  # Whether ontology has oba: annotations

    # Keys of parsed_joins that belong in a response. Everything else the
    # extractor records is bookkeeping for the validation rules and must not
    # reach a caller -- notably scope_id, which identifies a SELECT within one
    # parse and means nothing outside it.
    PUBLIC_JOIN_KEYS: ClassVar[tuple[str, ...]] = (
        "type",
        "table",
        "on_condition",
        "on_tables",
    )

    def to_dict(self) -> dict[str, Any]:
        """Convert result to dictionary for JSON serialization."""
        return {
            "obqc_valid": self.is_valid,
            "obqc_ontology_compatible": self.ontology_compatible,
            "obqc_issues": [
                {
                    "type": issue.issue_type.value,
                    "severity": issue.severity.value,
                    "message": issue.message,
                    "location": issue.location,
                    "suggestion": issue.suggestion,
                    "related_entities": issue.related_entities,
                    **(
                        {"did_you_mean": issue.did_you_mean}
                        if issue.did_you_mean
                        else {}
                    ),
                }
                for issue in self.issues
            ],
            "parsed_tables": self.parsed_tables,
            "parsed_columns": self.parsed_columns,
            "parsed_joins": [
                {k: j[k] for k in self.PUBLIC_JOIN_KEYS if k in j}
                for j in self.parsed_joins
            ],
            "has_aggregation": self.has_aggregation,
            "has_group_by": self.has_group_by,
            "fan_trap_risk": self.fan_trap_risk,
            "obqc_fan_trap": {
                "evaluated": self.fan_trap_evaluated,
                "detected": self.fan_trap_risk,
                "blocking": self.fan_trap_blocking,
                "findings": self.fan_trap_findings,
            },
            "obqc_error_count": sum(
                1 for i in self.issues if i.severity == OBQCSeverity.ERROR
            ),
            "obqc_warning_count": sum(
                1 for i in self.issues if i.severity == OBQCSeverity.WARNING
            ),
        }


@dataclass
class ColumnSchema:
    """Schema information for a single column."""

    name: str
    table_name: str
    sql_data_type: str
    xsd_type: URIRef | None = None
    # Whether the ontology states the SQL type (oba:sqlDataType). Without it
    # sql_data_type reads "VARCHAR", which is no fact about the column.
    sql_type_declared: bool = True
    is_nullable: bool = True
    is_primary_key: bool = False
    is_foreign_key: bool = False
    fk_referenced_table: str | None = None
    fk_referenced_column: str | None = None
    # How the column behaves under aggregation, and how that was decided.
    # None means the ontology did not say -- treated as "no opinion", never
    # as "additive", so an unclassified column is never reported.
    measure_type: str | None = None
    measure_basis: str | None = None
    measure_reason: str | None = None
    # How a text or integer column writes its dates (strftime), from
    # oba:dateFormat; None when the ontology does not say.
    date_format: str | None = None
    # The kind of personal data the column's name says it holds, from
    # oba:personalData; None when the ontology does not say.
    personal_data: str | None = None
    # Its place in the table, from 1, as SELECT * returns it (oba:columnOrdinal).
    ordinal: int | None = None
    # Its business name (rdfs:label), when that is more than the column name.
    label: str | None = None


@dataclass
class TableSchema:
    """Schema information for a single table."""

    name: str
    schema_name: str
    columns: dict[str, ColumnSchema] = field(default_factory=dict)
    primary_keys: list[str] = field(default_factory=list)
    # False when the ontology gave no oba:schemaName and "public" was assumed.
    schema_declared: bool = True
    # The table-name prefix of the copy of a schema this table belongs to
    # (OLD for OLD_ROOMS beside NEW_ROOMS), from oba:tableFamily.
    family: str | None = None
    # The tables it links many to many, when it is a bridge table, from
    # oba:bridgeBetween.
    bridge_between: tuple[str, ...] = ()
    # Its business name (rdfs:label), when that is more than the table name.
    label: str | None = None
    # How many columns SELECT * returns from it, from oba:starColumnCount.
    star_columns: int | None = None
    # Every column, as the ontology records it -- also two whose names differ
    # in case only, ClickHouse's Email and email, which *columns* keys as one.
    all_columns: list[ColumnSchema] = field(default_factory=list)

    def case_twins(self) -> set[str]:
        """Lower-cased names two of its columns have, but for case.

        ClickHouse's ``Item_ID`` and ``item_id`` are two columns, and so are
        two quoted names elsewhere; read by lower-cased name, as the rules
        read columns, either may be taken for the other.
        """
        counts = Counter(column.name.lower() for column in self.all_columns)
        return {name for name, count in counts.items() if count > 1}

    def star_width(self) -> int | None:
        """How many columns SELECT * returns, where their places are known.

        Known where the ontology says how many (oba:starColumnCount) and the
        columns with an ordinal hold exactly the places 1 to that many
        (oba:columnOrdinal), the others none. Ordinals alone do not tell: an
        ontology from before the count numbered ClickHouse's MATERIALIZED
        and MySQL's INVISIBLE columns as well, which * leaves out.
        """
        if self.star_columns is None or self.star_columns < 0:
            return None
        placed = sorted(
            c.ordinal for c in self.columns.values() if c.ordinal is not None
        )
        return (
            self.star_columns
            if placed == list(range(1, self.star_columns + 1))
            else None
        )


# Column-to-column equalities of a join condition: pairs of (table, column).
_Comparisons = frozenset[frozenset[tuple[str, str]]]

# Beside a pair whose join also matches two NULLs, the pair once more with
# this: a unique column may hold several. See OBQCValidator._nulls_met().
_NULLS_MATCH = ("", "")


def _null_target(table: str) -> tuple[str, str]:
    """As :data:`_NULLS_MATCH`, where only *table*'s column, the key, is NULL."""
    return "", table.lower()


def _referenced(rel: "RelationshipInfo") -> str:
    """The table on the "one" side of *rel*, whose key it uses."""
    return rel.from_table if rel.relationship_type == "one_to_many" else rel.to_table


# Whether the query being judged changes what * returns for itself -- a
# ClickHouse SETTINGS asterisk_include_materialized_columns = 1 -- so that no
# star's width is known (OBQCValidator._star_width).
_STAR_CHANGED: ContextVar[bool] = ContextVar("obqc_star_changed", default=False)

# Verdicts that rest on the data: the relationship is no longer an assumption.
_CHECKED_STATUSES = frozenset(
    {STATUS_CONFIRMED, STATUS_PARTIAL, STATUS_TARGET_NOT_UNIQUE}
)


@dataclass
class RelationshipInfo:
    """Information about a foreign key relationship."""

    from_table: str
    from_column: str
    to_table: str
    to_column: str
    relationship_type: str  # "many_to_one" or "one_to_many"
    join_condition: str
    # Inferred from column names rather than declared by the database.
    inferred: bool = False
    # The latest validate_relationship verdict, if it was ever checked.
    validation_status: str | None = None
    # A person reviewed it and kept it (oba:reviewStatus "reviewed").
    reviewed: bool = False
    # (key column, referenced column) for every column of a composite key.
    # Empty for a single-column key, which from_column / to_column describe.
    column_pairs: tuple[tuple[str, str], ...] = ()

    @property
    def pairs(self) -> tuple[tuple[str, str], ...]:
        """(key column, referenced column) for each column of the key."""
        return self.column_pairs or ((self.from_column, self.to_column),)

    @property
    def assumed(self) -> bool:
        """Whether only naming backs it: inferred, unchecked and unreviewed."""
        return (
            self.inferred
            and not self.reviewed
            and self.validation_status not in _CHECKED_STATUSES
        )

    @property
    def target_not_unique(self) -> bool:
        """Whether the data showed the referenced column repeats values."""
        return self.validation_status == STATUS_TARGET_NOT_UNIQUE


@dataclass
class OntologySchema:
    """Cached schema information extracted from ontology."""

    tables: dict[str, TableSchema] = field(default_factory=dict)
    relationships: dict[str, RelationshipInfo] = field(default_factory=dict)
    # (from table, to table), lower-cased, of relationships the data refuted.
    # They join nothing, but say what a generated axiom was derived from.
    refuted_links: set[tuple[str, str]] = field(default_factory=set)
    # (table, column) -> kind, of columns carrying oba:personalData.
    personal_columns: dict[tuple[str, str], str] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedOntology:
    """Everything OBQC reads out of an ontology graph, ready to be reused.

    Parsing Turtle and extracting from it dominates the first query after an
    ontology is generated or loaded: at 300 tables, 930 ms to parse and extract
    against 89 ms to extract from a graph already in memory. None of it depends
    on the query, the session or the database, so it is worth deriving once per
    ontology revision and handing to every validator that needs it.

    Treat the contents as read-only. Validation only reads them, and a test
    asserts that; a caller that wants to change a table or a view must copy
    first, or two sessions sharing one revision would edit each other's
    semantics.
    """

    schema: OntologySchema
    disjoint_pairs: frozenset[frozenset[str]]
    views: dict[str, set[str]]
    is_compatible: bool
    base_uri: str
    table_count: int
    column_count: int


def prepare_ontology(ontology_graph: Graph, base_uri: str) -> PreparedOntology:
    """Extract what OBQC needs from an ontology graph, for reuse.

    Args:
        ontology_graph: The rdflib Graph containing the ontology.
        base_uri: The base URI namespace.

    Returns:
        The extraction, which :meth:`OBQCValidator.load_prepared` accepts.
    """
    validator = OBQCValidator()
    validator.load_ontology(ontology_graph, base_uri)
    return validator.prepared_ontology()


# The GROUP BY constructs whose members are grouping keys in their own right.
# From sqlglot 30.19 these appear inside ``Group.expressions``; before that they
# hung off separate args of the same names.
_GROUPING_SET_CONSTRUCTS = (exp.Rollup, exp.Cube, exp.GroupingSets)


#: The connection a validator's list of 128-bit integer columns came from,
#: before any did.
_NOT_ASKED = object()


class OBQCValidator:
    """Ontology-Based Query Check validator.

    Validates SQL queries against an RDF/OWL ontology to detect:
    - Schema violations (missing tables/columns)
    - Type mismatches in comparisons
    - Invalid or missing join conditions
    - Fan-trap patterns with aggregation
    - GROUP BY completeness
    """

    # Dialect mapping for sqlglot, sourced from the canonical metadata in
    # constants so it always covers exactly SUPPORTED_DB_TYPES (no drift, no
    # silent fallback to postgres for a supported database).
    DIALECT_MAP = DB_SQLGLOT_DIALECTS

    def __init__(self) -> None:
        self._schema_cache: OntologySchema | None = None
        # DuckDB's 128-bit integer columns as the database reports them, by
        # lower-cased (schema, table, column): an ontology built before
        # discovery kept their names (one restored from a workspace) calls
        # them INTEGER. {} until told -- the ontology is trusted -- and None
        # when the database could not say, when no column the ontology calls
        # INTEGER proves a key on DuckDB. _wide_for is the connection the
        # list came from. See note_wide_integers().
        self._wide_integers: dict[tuple[str, str, str], str] | None = {}
        # The database the ontology's tables are in. See note_catalog().
        self._catalog: str | None = None
        self._wide_for: object = _NOT_ASKED
        self._graph: Graph | None = None
        self._base_uri: Namespace | None = None
        self._oba_ns: Namespace | None = None
        self._is_compatible: bool = False  # Whether ontology has oba: annotations
        # Fan-trap topology read straight from the ontology axioms (Phase 2):
        # pairs of lower-cased table names declared owl:disjointWith each other
        # (sibling facts sharing a dimension — the canonical fan-trap shape).
        self._disjoint_pairs: set[frozenset] = set()
        # The ontology's tables as sqlglot reads a schema, for writing CTEs
        # into their readers; rebuilt when the schema cache is replaced.
        self._inline_schema_cached: tuple[Schema, Visible] = ({}, {})
        self._inline_schema_for: OntologySchema | None = None
        self._inline_kinds_cached: dict[str, dict[str, dict[str, str]]] = {}
        self._inline_kinds_for: OntologySchema | None = None
        # Database views: lower-cased name -> lower-cased output columns.
        # Views are deliberately absent from the ontology (a view pre-joins its
        # sources, so a class for it would restate what the base tables already
        # model), but they are real objects a query may legitimately name. Held
        # here so existence checks pass without the ontology having to describe
        # them. An empty column set means "columns not derivable" -- see
        # derive_view_columns.
        self._known_views: dict[str, set[str]] = {}
        # Signature of the view set last registered, so definitions are
        # re-parsed only when they change.
        self._view_signature: tuple[tuple[str, str], ...] | None = None

    def load_views(self, views: dict[str, set[str]]) -> None:
        """Register database views so queries against them are not rejected.

        Without this, every view query fails: OBQC requires each referenced
        table to appear in the ontology, and views never do. That is the same
        false-positive shape already fixed for catalog tables and CTEs -- a
        correct query blocked because the validator had no way to know the
        object exists.

        Args:
            views: Mapping of view name to its output column names. An empty
                set registers the view's existence while leaving its columns
                unchecked, which is the safe reading when the definition could
                not be parsed or selects ``*``.
        """
        self._known_views = {
            name.lower(): {col.lower() for col in columns}
            for name, columns in views.items()
        }
        logger.debug(f"OBQC registered {len(self._known_views)} views")

    def load_views_from_definitions(
        self, definitions: dict[str, str | None], dialect: str = "postgresql"
    ) -> None:
        """Register views, deriving each one's columns from its definition.

        Safe to call on every validation: the definitions are re-parsed only
        when the set of views actually changed, so a session that discovers a
        schema after its validator was built still picks the views up without
        paying to parse them again on each query.

        Args:
            definitions: Mapping of view name to SQL body (None when withheld).
            dialect: Database dialect name, mapped to sqlglot's.
        """
        signature = tuple(
            sorted((name, body or "") for name, body in definitions.items())
        )
        if signature == self._view_signature:
            return

        sqlglot_dialect = self.DIALECT_MAP.get(dialect, "postgres")
        self.load_views(
            {
                name: derive_view_columns(body, sqlglot_dialect)
                for name, body in definitions.items()
            }
        )
        self._view_signature = signature

    def _extract_views_from_ontology(self) -> None:
        """Register views the ontology declares as oba:View.

        Preferred over the definitions path: these columns came from the
        database catalog, which knows the output of ``SELECT *`` and of an
        explicit ``CREATE VIEW v (a, b)`` header -- both of which reading the
        SQL gets wrong or abandons.

        Views are found by asking for oba:View specifically. They are not
        owl:Class and carry oba:viewName rather than oba:tableName, so
        _extract_schema_from_ontology cannot see them at all: no rule that
        reasons about tables has to remember to exclude them.

        An ontology with no views leaves any previously registered set alone,
        so loading a table-only ontology does not silently drop views the
        session discovered.
        """
        if self._graph is None or self._oba_ns is None:
            return

        views: dict[str, set[str]] = {}
        for subject in self._graph.subjects(RDF.type, self._oba_ns.View):
            view_name = self._get_literal(subject, self._oba_ns.viewName)
            if view_name:
                views[view_name.lower()] = set()

        if not views:
            return

        for subject in self._graph.subjects(RDF.type, self._oba_ns.ViewColumn):
            column_name = self._get_literal(subject, self._oba_ns.columnName)
            view_name = self._get_literal(subject, self._oba_ns.viewName)
            if column_name and view_name and view_name.lower() in views:
                views[view_name.lower()].add(column_name.lower())

        self._known_views = views
        # The ontology is authoritative, so a later definitions-based
        # registration must not quietly overwrite it with parsed guesses
        # unless the view set genuinely changed.
        self._view_signature = None
        logger.debug(f"OBQC registered {len(views)} views from the ontology")

    def _view_columns_unknown(self, table_key: str) -> bool:
        """True when *table_key* is a view whose columns could not be derived."""
        return table_key in self._known_views and not self._known_views[table_key]

    def _table_provides_column(self, table_key: str, col_key: str) -> bool:
        """True when *table_key* -- an ontology table or a view -- has *col_key*."""
        if table_key in self._known_views:
            return col_key in self._known_views[table_key]
        if self._schema_cache is None:
            return False
        table = self._schema_cache.tables.get(table_key)
        return table is not None and col_key in table.columns

    def _columns_of(self, table_key: str) -> tuple[list[tuple[str, str | None]], bool]:
        """A table's or view's columns with their business names.

        Returns:
            The ``(column, label)`` pairs, and whether the names keep the
            database's case -- a view's were lower-cased when registered.
        """
        if table_key in self._known_views:
            return [(c, None) for c in sorted(self._known_views[table_key])], False
        table = self._schema_cache.tables.get(table_key) if self._schema_cache else None
        if table is None:
            return [], True
        return [(c.name, c.label) for c in table.columns.values()], True

    def _written_columns(
        self, sources: Iterable[tuple[str, str]], dialect: str
    ) -> list[tuple[str, str, str | None]]:
        """``(column, qualifier.column, label)`` of each ``(table, qualifier)``."""
        found = []
        for table, qualifier in dict.fromkeys(sources):
            columns, exact = self._columns_of(table.lower())
            found += [
                (c, f"{qualifier}.{sql_name(c, dialect, exact)}", label)
                for c, label in columns
            ]
        return found

    def _table_matches(self, wrong: str, dialect: str) -> list[Match]:
        """Tables and views a reference to *wrong* may have meant."""
        tables = self._schema_cache.tables.values() if self._schema_cache else []
        return closest(
            wrong,
            [(t.name, sql_name(t.name, dialect), t.label) for t in tables]
            + [
                (v, sql_name(v, dialect, exact_case=False), None)
                for v in self._known_views
            ],
        )

    def _column_matches(
        self, wrong: str, own: str | None, written: _Written, dialect: str
    ) -> list[Match]:
        """Columns a reference to *wrong* may have meant, as it can write them.

        Each is qualified the way the reference can: by the alias of a table
        that has one -- its name is then out of sight -- and by the name as
        written of one that has none.

        Args:
            wrong: The column name as written.
            own: The table its qualifier names, lower-cased, or None when the
                reference is unqualified.
            written: How the reference qualifies what it could see.
            dialect: The sqlglot dialect, for quoting.

        Returns:
            Unqualified: the closest columns of every table it could see.
            Qualified: the closest of *own*'s, under the qualifier written,
            and -- since a qualifier is easily the wrong one -- the column
            itself in another table it could see, after any of *own*'s that
            is as close.
        """
        if written.listed:
            return []
        if own is None:
            return closest(wrong, self._written_columns(written.sources, dialect))
        mine = closest(
            wrong, self._written_columns([(own, written.qualifier or own)], dialect)
        )
        elsewhere = [
            Match(f"{qualifier}.{sql_name(c, dialect, exact)}", None, 1.0)
            for table, qualifier in dict.fromkeys(written.sources)
            if table.lower() != own
            for columns, exact in [self._columns_of(table.lower())]
            for c, _ in columns
            if c.lower() == wrong.lower()
        ]
        ranked = sorted(
            [(m, 0) for m in mine] + [(m, 1) for m in elsewhere],
            key=lambda pair: (-pair[0].score, pair[1], pair[0].name),
        )
        return [m for m, _ in ranked][:LIMIT]

    def load_ontology(self, ontology_graph: Graph, base_uri: str) -> None:
        """Load and cache schema from ontology graph.

        Args:
            ontology_graph: The rdflib Graph containing the ontology
            base_uri: The base URI namespace (e.g., "http://example.com/ontology/")
        """
        self._graph = ontology_graph
        self._base_uri = Namespace(base_uri)
        self._oba_ns = Namespace(OBA_NAMESPACE)
        self._schema_cache = self._extract_schema_from_ontology()
        self._disjoint_pairs = self._extract_disjoint_pairs()
        self._extract_views_from_ontology()

        # Check if ontology has required oba: annotations for OBQC
        self._is_compatible = self._check_ontology_compatibility()

        # The graph is only read during extraction. Dropped so a prepared
        # artifact and a freshly loaded validator hold the same thing, and so
        # nothing keeps a multi-megabyte parse alive for the session's life.
        self._graph = None

        if self._is_compatible:
            logger.info(
                f"OBQC loaded ontology with {len(self._schema_cache.tables)} tables, "
                f"{sum(len(t.columns) for t in self._schema_cache.tables.values())} columns"
            )
        else:
            logger.warning(
                "OBQC: Ontology lacks oba: namespace annotations - semantic validation disabled. "
                "Use generate_ontology to create a compatible ontology."
            )

    def prepared_ontology(self) -> PreparedOntology:
        """The extraction from the loaded ontology, for another validator.

        Returns:
            A :class:`PreparedOntology` holding what was read out of the graph.

        Raises:
            ValueError: If no ontology has been loaded.
        """
        if self._schema_cache is None or self._base_uri is None:
            raise ValueError("No ontology loaded")

        return PreparedOntology(
            schema=self._schema_cache,
            disjoint_pairs=frozenset(self._disjoint_pairs),
            views=self._known_views,
            is_compatible=self._is_compatible,
            base_uri=str(self._base_uri),
            table_count=len(self._schema_cache.tables),
            column_count=sum(
                len(table.columns) for table in self._schema_cache.tables.values()
            ),
        )

    def load_prepared(self, prepared: PreparedOntology) -> None:
        """Load an extraction produced earlier, instead of reading a graph.

        The ontology's own views are registered as
        :meth:`load_ontology` would, including the reset of the view signature
        that lets a later definitions-based registration replace them.

        Args:
            prepared: An extraction from :func:`prepare_ontology` or
                :meth:`prepared_ontology`.
        """
        self._graph = None
        self._base_uri = Namespace(prepared.base_uri)
        self._oba_ns = Namespace(OBA_NAMESPACE)
        self._schema_cache = prepared.schema
        self._disjoint_pairs = set(prepared.disjoint_pairs)
        self._is_compatible = prepared.is_compatible

        if prepared.views:
            self._known_views = prepared.views
            self._view_signature = None

        if self._is_compatible:
            logger.info(
                f"OBQC reused a prepared ontology with {prepared.table_count} "
                f"tables, {prepared.column_count} columns"
            )
        else:
            logger.warning(
                "OBQC: Ontology lacks oba: namespace annotations - semantic "
                "validation disabled. Use generate_ontology to create a "
                "compatible ontology."
            )

    def _check_ontology_compatibility(self) -> bool:
        """Check if ontology has required oba: namespace annotations for OBQC.

        Returns:
            True if ontology has oba:tableName annotations, False otherwise
        """
        if self._schema_cache is None:
            return False

        # Ontology is compatible if it has at least one table with oba:tableName
        # and at least one column with oba:columnName
        has_tables = len(self._schema_cache.tables) > 0
        has_columns = any(
            len(table.columns) > 0 for table in self._schema_cache.tables.values()
        )

        return has_tables and has_columns

    @property
    def is_compatible(self) -> bool:
        """Whether the loaded ontology is compatible with OBQC validation."""
        return self._is_compatible

    def _extract_schema_from_ontology(self) -> OntologySchema:
        """Extract schema information from ontology graph."""
        schema = OntologySchema()

        if self._graph is None or self._oba_ns is None:
            return schema

        # Extract tables (owl:Class with oba:tableName)
        for subject in self._graph.subjects(RDF.type, OWL.Class):
            if subject == OWL.Class:
                continue
            table_name = self._get_literal(subject, self._oba_ns.tableName)
            if table_name:
                declared_schema = self._get_literal(subject, self._oba_ns.schemaName)
                table_schema = TableSchema(
                    name=table_name,
                    schema_name=declared_schema or "public",
                    schema_declared=bool(declared_schema),
                    family=self._get_literal(subject, self._oba_ns.tableFamily),
                    label=self._business_name(subject, table_name),
                    star_columns=self._get_int(subject, self._oba_ns.starColumnCount),
                    bridge_between=tuple(
                        sorted(
                            str(o)
                            for o in self._graph.objects(
                                subject, self._oba_ns.bridgeBetween
                            )
                        )
                    ),
                )

                # Get primary keys
                for pk in self._graph.objects(subject, self._oba_ns.primaryKey):
                    table_schema.primary_keys.append(str(pk))

                schema.tables[table_name.lower()] = table_schema

        # Extract columns (owl:DatatypeProperty with oba:columnName)
        for subject in self._graph.subjects(RDF.type, OWL.DatatypeProperty):
            column_name = self._get_literal(subject, self._oba_ns.columnName)
            table_name = self._get_literal(subject, self._oba_ns.tableName)

            if column_name and table_name:
                table_key = table_name.lower()
                if table_key in schema.tables:
                    declared_type = self._get_literal(subject, self._oba_ns.sqlDataType)
                    col_schema = ColumnSchema(
                        name=column_name,
                        table_name=table_name,
                        sql_data_type=declared_type or "VARCHAR",
                        sql_type_declared=bool(declared_type),
                        is_nullable=self._get_bool(
                            subject, self._oba_ns.isNullable, True
                        ),
                        is_primary_key=self._get_bool(
                            subject, self._oba_ns.isPrimaryKey, False
                        ),
                        is_foreign_key=self._get_bool(
                            subject, self._oba_ns.isForeignKey, False
                        ),
                        measure_type=self._get_literal(
                            subject, self._oba_ns.measureType
                        ),
                        measure_basis=self._get_literal(
                            subject, self._oba_ns.measureBasis
                        ),
                        measure_reason=self._get_literal(
                            subject, self._oba_ns.measureReason
                        ),
                        date_format=self._get_literal(subject, self._oba_ns.dateFormat),
                        personal_data=self._get_literal(
                            subject, self._oba_ns.personalData
                        ),
                        ordinal=self._get_int(subject, self._oba_ns.columnOrdinal),
                        label=self._business_name(subject, column_name),
                    )

                    # Get XSD type from rdfs:range
                    for range_val in self._graph.objects(subject, RDFS.range):
                        if isinstance(range_val, URIRef):
                            col_schema.xsd_type = range_val
                            break

                    schema.tables[table_key].columns[column_name.lower()] = col_schema
                    schema.tables[table_key].all_columns.append(col_schema)
                    if col_schema.personal_data:
                        schema.personal_columns[
                            (schema.tables[table_key].name, column_name)
                        ] = col_schema.personal_data

        # A key over a name two columns share but for case proves nothing: the
        # query's item_id may be the other column, of repeated values.
        for table_schema in schema.tables.values():
            twins = table_schema.case_twins()
            if any(key.lower() in twins for key in table_schema.primary_keys):
                logger.debug(
                    "Table %s: key %s shares a name with another column",
                    table_schema.name,
                    table_schema.primary_keys,
                )
                table_schema.primary_keys = []

        # Extract relationships (owl:ObjectProperty with oba:foreignKeyColumn)
        for subject in self._graph.subjects(RDF.type, OWL.ObjectProperty):
            fk_column = self._get_literal(subject, self._oba_ns.foreignKeyColumn)
            ref_table = self._get_literal(subject, self._oba_ns.referencedTable)
            ref_column = self._get_literal(subject, self._oba_ns.referencedColumn)
            rel_type = self._get_literal(subject, self._oba_ns.relationshipType)
            status = self._get_literal(subject, self._oba_ns.validationStatus)
            # What a person decided outranks inference and sampling alike.
            review = self._get_literal(subject, self._oba_ns.reviewStatus)
            if not (fk_column and ref_table):
                continue
            from_table = None
            for domain in self._graph.objects(subject, RDFS.domain):
                from_table = self._get_literal(domain, self._oba_ns.tableName)
                break
            if not from_table:
                continue

            pairs = self._key_column_pairs(subject, from_table)
            composite = len(pairs) > 1 and is_composite_key(self._graph, subject)
            if why_not_checkable(self._graph, subject) is not None:
                # A verdict checks one column against one referenced column.
                # On a composite key it says nothing about the tuple (order_id
                # repeats in every unique (order_id, line_no)); on a property
                # shared by separate keys it cannot say which key it is about
                # -- refuting shipping must not remove billing.
                status = None
            if status == STATUS_REFUTED or review == "rejected":
                # The data contradicts it, or a reviewer rejected it: no join
                # may lean on it.
                schema.refuted_links.add((from_table.lower(), ref_table.lower()))
                continue

            # Columns that are not one constraint are separate keys sharing
            # a property -- billing and shipping customer -- each joined alone.
            if composite:
                groups = [pairs]
            elif pairs:
                groups = [[pair] for pair in pairs]
            else:
                groups = [[(fk_column, ref_column or "id")]]

            for group in groups:
                first_child, first_parent = group[0]
                rel_key = "->".join(
                    (
                        ",".join(f"{from_table}.{c}" for c, _ in group),
                        ",".join(f"{ref_table}.{p}" for _, p in group),
                    )
                )
                schema.relationships[rel_key] = RelationshipInfo(
                    from_table=from_table,
                    from_column=first_child,
                    to_table=ref_table,
                    to_column=first_parent,
                    relationship_type=rel_type or "many_to_one",
                    join_condition=" AND ".join(
                        f"{from_table}.{child} = {ref_table}.{parent}"
                        for child, parent in group
                    ),
                    inferred=self._get_bool(
                        subject, self._oba_ns.isInferredRelationship, False
                    ),
                    validation_status=status,
                    reviewed=review == "reviewed",
                    column_pairs=tuple(group) if len(group) > 1 else (),
                )

                # Update column FK info
                table_key = from_table.lower()
                for child, parent in group:
                    col_key = child.lower()
                    if (
                        table_key in schema.tables
                        and col_key in schema.tables[table_key].columns
                    ):
                        col = schema.tables[table_key].columns[col_key]
                        col.is_foreign_key = True
                        col.fk_referenced_table = ref_table
                        col.fk_referenced_column = parent

        return schema

    def _key_column_pairs(
        self, subject: Node, from_table: str
    ) -> list[tuple[str, str]]:
        """Every (key column, referenced column) of a relationship.

        A composite key is one property holding several ``oba:foreignKeyColumn``
        and ``oba:referencedColumn`` values, which say nothing about which goes
        with which; its ``oba:sqlJoinCondition`` values, one equality per
        column, do. A single-column key needs no pairing.

        Args:
            subject: The relationship's object property.
            from_table: Its key table.

        Returns:
            The pairs, sorted; empty when the key columns cannot be paired,
            and the caller falls back to one of them.
        """
        if self._graph is None:
            return []
        pairs = column_pairs(self._graph, subject, from_table)
        if not pairs:
            logger.debug(
                "Cannot pair the key columns of %s; using one of them", subject
            )
        return pairs

    def _extract_disjoint_pairs(self) -> set[frozenset]:
        """Read owl:disjointWith axioms as pairs of lower-cased table names.

        The generator emits owl:disjointWith between sibling fact tables that
        share a dimension but have no FK between them — exactly the fan-trap
        topology. Reading it here lets OBQC ground fan-trap detection in the
        ontology instead of re-deriving it from the relationship heuristic.
        """
        pairs: set[frozenset] = set()
        if self._graph is None or self._oba_ns is None:
            return pairs

        for a_uri, b_uri in self._graph.subject_objects(OWL.disjointWith):
            a_name = self._get_literal(a_uri, self._oba_ns.tableName)
            b_name = self._get_literal(b_uri, self._oba_ns.tableName)
            if a_name and b_name and a_name.lower() != b_name.lower():
                pairs.add(frozenset((a_name.lower(), b_name.lower())))

        return pairs

    def _get_literal(self, subject: Node, predicate: URIRef) -> str | None:
        """Get string value of a literal predicate."""
        if self._graph is None:
            return None
        for obj in self._graph.objects(subject, predicate):
            return str(obj)
        return None

    def _business_name(self, subject: Node, name: str) -> str | None:
        """The business name of *subject*, unless it only repeats *name*.

        apply_semantic_names records it as oba:semanticName, and as the
        rdfs:label -- which it may extend with the table to tell two apart,
        so the semantic name comes first. The generator labels every class
        and column with its own name, which says nothing more.
        """
        if self._oba_ns is None:
            return None
        for predicate in (self._oba_ns.semanticName, RDFS.label):
            label = (self._get_literal(subject, predicate) or "").strip()
            if label and label.lower() != name.lower():
                return label
        return None

    def _get_int(self, subject: Node, predicate: URIRef) -> int | None:
        """Get an integer literal, or None when absent or not one."""
        val = self._get_literal(subject, predicate)
        try:
            return int(val) if val is not None else None
        except ValueError:
            return None

    def _get_bool(self, subject: Node, predicate: URIRef, default: bool) -> bool:
        """Get boolean value of a literal predicate."""
        val = self._get_literal(subject, predicate)
        if val is None:
            return default
        return val.lower() in ("true", "1", "yes")

    def validate(
        self,
        sql_query: str,
        dialect: str = "postgresql",
        allow_fan_out: bool = False,
    ) -> OBQCResult:
        """Validate SQL query against loaded ontology.

        Args:
            sql_query: The SQL query to validate
            dialect: Database dialect ("postgresql", "snowflake", "dremio")
            allow_fan_out: Downgrade fan-trap findings from blocking errors to
                warnings. For a caller that has judged the fan-out harmless or
                wants the multiplied rows on purpose; the finding is still
                reported either way.

        Returns:
            OBQCResult with validation findings
        """
        result = OBQCResult(is_valid=True)
        # The table nodes in *this* query that name a CTE. Passed down rather
        # than held on the validator: one validator serves every query of a
        # session, and per-query state on it would be a query's findings
        # leaking into the next one the moment two are validated at once.
        cte_refs: set[int] = set()

        if not self._schema_cache:
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.TABLE_NOT_FOUND,
                    severity=OBQCSeverity.WARNING,
                    message="No ontology loaded - OBQC validation skipped",
                    suggestion="Load ontology using generate_ontology or load_my_ontology",
                )
            )
            return result

        # Check if ontology has required oba: namespace annotations
        if not self._is_compatible:
            result.ontology_compatible = False
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.TABLE_NOT_FOUND,
                    severity=OBQCSeverity.INFO,
                    message="Ontology lacks oba: namespace annotations - OBQC validation skipped",
                    suggestion=(
                        "The loaded ontology does not contain oba:tableName/oba:columnName annotations. "
                        "Use generate_ontology to create a compatible ontology from your database schema."
                    ),
                )
            )
            return result

        # Parse SQL using sqlglot
        try:
            sqlglot_dialect = self.DIALECT_MAP.get(dialect.lower(), "postgres")
            parsed = sqlglot.parse_one(sql_query, dialect=sqlglot_dialect)
        except ParseError as e:
            result.is_valid = False
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.TABLE_NOT_FOUND,
                    severity=OBQCSeverity.ERROR,
                    message=f"SQL parse error: {e!s}",
                    location="Query",
                )
            )
            return result

        # Past the guards: the rules below really run, so a "not detected"
        # verdict from here on means the query was checked and came back clean.
        result.fan_trap_evaluated = True

        # A ClickHouse query may change what * returns for itself; no star's
        # width is known then.
        star_changed = _STAR_CHANGED.set(self._changes_star(parsed, sqlglot_dialect))
        try:
            # Extract query components. CTE names first: the rules below need to
            # know which references name a WITH alias rather than a real table.
            self._extract_ctes(parsed, result, cte_refs)
            # As written: what a GROUP BY finding tells the query to add.
            written = self._read_listed_columns(
                parsed, result, cte_refs, sqlglot_dialect
            )
            self._extract_tables(parsed, result, cte_refs)
            self._extract_columns(parsed, result, dialect, cte_refs)
            self._extract_joins(parsed, result, cte_refs, sqlglot_dialect)
            self._extract_aggregations(parsed, result)

            # Run validation rules
            self._validate_tables(result, sqlglot_dialect)
            self._validate_columns(result, sqlglot_dialect)
            self._validate_qualifiers(result)
            self._validate_joins(parsed, result, cte_refs)
            self._validate_table_families(result)
            self._validate_personal_data(parsed, result, sqlglot_dialect)
            self._validate_type_compatibility(parsed, result, sqlglot_dialect)
            self._validate_date_formats(
                parsed, result, cte_refs, sqlglot_dialect, dialect.lower()
            )
            self._validate_aggregation_context(written, result, sqlglot_dialect)
            self._validate_measure_aggregation(
                parsed, result, cte_refs, sqlglot_dialect
            )
            self._detect_fan_trap(
                result, blocking=not allow_fan_out, dialect=sqlglot_dialect
            )
            self._detect_fan_trap_inlined(
                parsed, result, sqlglot_dialect, blocking=not allow_fan_out
            )
        finally:
            _STAR_CHANGED.reset(star_changed)

        # Set overall validity
        result.is_valid = not any(
            issue.severity == OBQCSeverity.ERROR for issue in result.issues
        )

        # Whether the fan-trap verdict actually stopped the query, rather than
        # just what the caller asked for: an ambiguous conditional count is
        # reported without blocking even when blocking is on.
        result.fan_trap_blocking = any(
            issue.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
            and issue.severity == OBQCSeverity.ERROR
            for issue in result.issues
        )

        return result

    def _extract_ctes(
        self, parsed: exp.Expr, result: OBQCResult, cte_refs: set[int]
    ) -> None:
        """Record which table references resolve to a WITH alias.

        A CTE is a table the query defines for itself, so the ontology never
        describes it. Without this, ``WITH recent AS (...) SELECT ... FROM
        recent`` was rejected outright: ``recent`` was reported as a table not
        found in the ontology, an error, which blocks execution.

        The decision belongs to each *reference*, not to the name. A name can
        be a CTE in one scope and a real table in another, and neither reading
        may leak into the other:

        - Collecting names globally let a CTE hide a real table elsewhere in
          the query, so ``SELECT users.nonexistent FROM users WHERE EXISTS
          (WITH users AS (...) SELECT 1 FROM users)`` reported nothing.
        - Dropping the name from the exemption when it is used both ways fixed
          that but broke the other half: the inner CTE's own columns were then
          checked against the real table, and a valid query was blocked.

        So the exemption is recorded against the table node, and ``cte_names``
        stays purely informational.

        Args:
            parsed: Parsed query.
            result: Result to record the names on.
            cte_refs: Collects the ids of the references that name a CTE.
        """
        for table in parsed.find_all(exp.Table):
            name = table.name
            # A CTE is only ever named bare: dw.old_rooms is the schema's table
            # beside a WITH old_rooms, in every dialect.
            if table.db or table.catalog:
                continue
            if name and name.lower() in self._visible_ctes(table):
                result.cte_names.add(name.lower())
                cte_refs.add(id(table))

    @staticmethod
    def _is_cte_reference(table: exp.Table | None, cte_refs: set[int]) -> bool:
        """Whether this table node resolves to a WITH alias rather than a table.

        Args:
            table: The reference to classify, or None.
            cte_refs: The ids :meth:`_extract_ctes` collected for this query.

        Returns:
            True if a CTE of that name was in scope at the reference.
        """
        return table is not None and id(table) in cte_refs

    @staticmethod
    def _visible_ctes(node: exp.Expression) -> set[str]:
        """Lower-cased WITH aliases in scope at *node*.

        Only enclosing WITH clauses are visible. One declared in a sibling
        subquery is not in scope here, which is exactly what makes a name
        usable as a CTE in one place and a real table in another.

        Position within a WITH matters too. A CTE sees the siblings declared
        *before* it and, only when the WITH is RECURSIVE, itself; the query
        body sees all of them. Exposing every name to every reference below
        the WITH skipped validation that should have happened, and matched no
        database: ``WITH orders AS (SELECT nonexistent FROM orders) ...`` reads
        the real table inside the body, and a forward reference to a later
        sibling is an error rather than a CTE.

        Args:
            node: The table reference to resolve from.

        Returns:
            CTE names visible at that position.
        """

        def names_of(ctes: list[exp.Expression]) -> set[str]:
            return {cte.alias_or_name.lower() for cte in ctes if cte.alias_or_name}

        names: set[str] = set()
        previous: exp.Expr | None = None
        current: exp.Expr | None = node

        while current is not None:
            if isinstance(current, exp.With):
                # Reached from inside one of its own CTE definitions: only the
                # ones declared earlier are in scope, plus this one if the
                # WITH is recursive.
                siblings = list(current.expressions)
                if previous is not None and any(cte is previous for cte in siblings):
                    index = next(i for i, cte in enumerate(siblings) if cte is previous)
                    end = index + 1 if current.args.get("recursive") else index
                    names |= names_of(siblings[:end])
                else:
                    names |= names_of(siblings)
            else:
                # A node owning a WITH: its aliases are visible in the body.
                # Found by node type rather than by arg name, since sqlglot
                # spells the key "with" in some versions and "with_" in
                # others, and a lookup by the wrong name silently finds none.
                # A WITH we arrived *through* is skipped -- it was judged
                # above, by position.
                for value in current.args.values():
                    for item in value if isinstance(value, list) else [value]:
                        if isinstance(item, exp.With) and item is not previous:
                            names |= names_of(list(item.expressions))

            previous = current
            current = current.parent

        return names

    def _extract_tables(
        self, parsed: exp.Expr, result: OBQCResult, cte_refs: set[int]
    ) -> None:
        """Extract all table references, noting which come from a catalog schema."""
        # Bare names that also appear as a non-catalog reference. Catalog
        # membership is tracked by bare name -- sqlglot gives no other handle --
        # so a user table sharing a catalog table's name would otherwise be
        # exempted along with it, hiding an unknown table called e.g. "tables".
        shadowed: set[str] = set()

        for table in parsed.find_all(exp.Table):
            table_name = table.name
            if not table_name:
                continue
            if table_name not in result.parsed_tables:
                result.parsed_tables.append(table_name)

            # A reference the ontology is expected to describe. Judged per
            # reference, so the same name can be a CTE in one scope and a real
            # table needing to exist in another.
            if (
                not self._is_cte_reference(table, cte_refs)
                and table_name not in result.checked_tables
            ):
                result.checked_tables.append(table_name)

            # Without the qualifier a catalog reference is indistinguishable
            # from a user table: sqlglot reports information_schema.tables as
            # simply "tables". Both positions are checked -- ``db`` carries the
            # schema in ``information_schema.tables`` and
            # ``mydb.information_schema.tables``, while ``catalog`` carries it
            # in Snowflake's ``snowflake.account_usage.query_history``.
            qualifiers = {q.lower() for q in (table.db, table.catalog) if q}
            if qualifiers & CATALOG_SCHEMAS:
                result.catalog_tables.add(table_name)
            else:
                shadowed.add(table_name)

        # A name used both ways is ambiguous, and the ontology rule is the only
        # thing that would catch the non-catalog use, so it keeps applying.
        result.catalog_tables -= shadowed

    def _extract_columns(
        self,
        parsed: exp.Expr,
        result: OBQCResult,
        dialect: str,
        cte_refs: set[int],
    ) -> None:
        """Extract column references, excluding legal SELECT-alias references."""
        alias_refs = self._select_alias_references(parsed, result, dialect)
        scope_cache: dict[Any, tuple[tuple[tuple[str, bool], ...], ...]] = {}
        source_cache: dict[int, tuple[_Source, ...]] = {}
        table_cache: dict[int, list[exp.Table]] = {}
        sqlglot_dialect = self.DIALECT_MAP.get(dialect.lower(), "postgres")

        for column in parsed.find_all(exp.Column):
            # Alias references resolve to the select list, not to a table, so
            # they are not column references at all. Dropping them here rather
            # than excusing their names later keeps the exemption tied to the
            # exact node: a name is only excused where it really is an alias
            # use, in the query scope that declared it.
            if id(column) in alias_refs or column.meta.get(_SETTLED):
                continue
            col_ref = column.name
            if column.table:
                col_ref = f"{column.table}.{column.name}"
            if not col_ref:
                continue
            if col_ref not in result.parsed_columns:
                result.parsed_columns.append(col_ref)

            owner = column.find_ancestor(exp.Select)

            # Validation needs the table, not the alias the query happened to
            # write. The reference is reported as written (above); only the
            # form the rules consume is resolved.
            scoped_ref = col_ref
            listed: tuple[str, ...] = ()
            if column.table:
                source = self._resolve_qualifier_table(
                    owner, column.table, column, sqlglot_dialect, table_cache
                )
                if self._is_cte_reference(source, cte_refs):
                    # The qualifier names a CTE here, so its columns come from
                    # that CTE's select list and the ontology cannot judge
                    # them. Dropped at the node, so the same name qualifying a
                    # real table elsewhere is still checked.
                    continue
                listed = _listed(source) if source is not None else ()
                if column.name.lower() in listed:
                    continue  # u.uname
                if source is not None and source.name:
                    scoped_ref = f"{source.name}.{column.name}"
                elif owner is not None:
                    seen = self._scope_sources(
                        owner, source_cache, cte_refs, sqlglot_dialect
                    )
                    if self._names_derived(
                        owner, column.table.lower(), column, sqlglot_dialect
                    ):
                        # Its columns are not those of a table of the
                        # ontology that has its name.
                        continue
                    stray = self._stray_qualifier(
                        column, owner, seen, cte_refs, sqlglot_dialect
                    )
                    if stray is not None:
                        # Reported once; not also judged as a column of a
                        # table of that name, which the query does not read.
                        if stray not in result.stray_qualifiers:
                            result.stray_qualifiers.append(stray)
                        continue

            # t.* reads every column of t, not one named "*". Its qualifier
            # was judged above; there is no column name left to judge.
            if isinstance(column.this, exp.Star):
                continue

            # Which tables the name could resolve against, which is a property
            # of where it appears. Resolving against every table in the query
            # let a subquery's table answer for the outer SELECT: "SELECT
            # quantity FROM users WHERE id IN (SELECT order_id FROM
            # order_items)" found quantity in order_items and reported nothing.
            scope = (
                self._scope_tables(
                    owner, scope_cache, cte_refs, column, sqlglot_dialect
                )
                if owner
                else ()
            )
            written = _Written(
                qualifier=(
                    ".".join(
                        part.sql(dialect=sqlglot_dialect)
                        for part in (
                            column.args.get("catalog"),
                            column.args.get("db"),
                            column.args.get("table"),
                        )
                        if part
                    )
                    if column.table
                    else None
                ),
                sources=(
                    _qualified(
                        self._scope_sources(
                            owner, source_cache, cte_refs, sqlglot_dialect
                        )
                    )
                    if owner
                    else ()
                ),
                listed=listed,
            )
            entry = (scoped_ref, scope, written)
            if entry not in result.column_scopes:
                result.column_scopes.append(entry)

    def _visible_relations(
        self,
        select: exp.Select,
        cte_refs: set[int],
        dialect: str,
        at: exp.Expr | None = None,
    ) -> list[_Relation]:
        """Every relation a reference in *select* sees, with its outputs.

        Its SELECT's FROM, joins and laterals, then those of each SELECT out
        (:meth:`_enclosing_select`), a relation without alias having no name.
        Outputs are a table's columns, a CTE's or derived table's select list
        -- the CTE the reference binds to, whatever its alias -- or an alias's
        column list; None where they are not known: a star, a table or view
        OBQC cannot describe, ``UNNEST``, ``VALUES``, a table function,
        ``LATERAL``. Not one a SEMI or ANTI join only tests for, where *at*,
        the reference, cannot read it.
        """
        found: list[_Relation] = []
        node: exp.Select | None = select
        here = at
        while node is not None:
            tested = self._tested_relations(node, here, dialect)
            found += self._own_relations(node, cte_refs, dialect, tested)
            here = node
            node = self._enclosing_select(node)
        return found

    def _names_derived(
        self, select: exp.Select, key: str, at: exp.Column, dialect: str
    ) -> bool:
        """Whether *key*, lower-cased, is a derived table *at* can read.

        Any relation that is no table: VALUES, UNNEST, a table function, too.
        """
        node: exp.Select | None = select
        here: exp.Expr = at
        while node is not None:
            named = [n for n in self._relation_names(node, set()) if n.name]
            if any(n.name.lower() == key for n in named):
                hidden = self._hidden_relations(node, here, dialect)
                if here is at:
                    # Not the (a JOIN b ON ...) whose ON it stands in.
                    hidden = [r for r in hidden if not self._within(at, [r])]
                if any(
                    n.name.lower() == key and not self._within(n, hidden) for n in named
                ):
                    return True
            here = node
            node = self._enclosing_select(node)
        return False

    def _names_tested(
        self, select: exp.Select, key: str, at: exp.Column, dialect: str
    ) -> bool:
        """Whether *key* is a relation a SEMI or ANTI join hides from *at*."""
        node: exp.Select | None = select
        here: exp.Expr = at
        while node is not None:
            if any(
                (relation.alias_or_name or "").lower() == key
                for relation in self._tested_relations(node, here, dialect)
            ):
                return True
            here = node
            node = self._enclosing_select(node)
        return False

    def _tested_relations(
        self, select: exp.Select, at: exp.Expr | None, dialect: str
    ) -> list[exp.Expr]:
        """Those :meth:`_hidden_relations` of a SEMI or ANTI join around *at*."""
        if at is None:
            return []
        return [
            relation
            for relation in self._hidden_relations(select, at, dialect)
            if isinstance(relation.parent, exp.Join)
            and only_tests(relation.parent, dialect)
            and not self._within(at, [relation])
        ]

    def _own_relations(
        self,
        select: exp.Select,
        cte_refs: set[int],
        dialect: str,
        but: list[exp.Expr],
    ) -> list[_Relation]:
        """The relations of *select* itself *but* some, as
        :meth:`_visible_relations` lists them.
        """
        from_ = select.args.get("from_") or select.args.get("from")
        pending: list[exp.Expr] = [from_.this] if from_ is not None else []
        pending += [join.this for join in select.args.get("joins") or []]
        pending += list(select.args.get("laterals") or [])
        found: list[_Relation] = []
        while pending:
            node = pending.pop()
            if any(node is other for other in but):
                continue
            if (
                isinstance(node, exp.Subquery)
                and not node.alias
                and (
                    isinstance(node.this, exp.Subquery)  # ((SELECT ...) AS a JOIN b)
                    or not isinstance(node.this, exp.Query)
                )
            ):
                # Only parentheses, around a join: what they hold is in sight.
                pending.append(node.this)
                continue
            pending += [join.this for join in node.args.get("joins") or []]
            alias = node.args.get("alias")
            ident: exp.Expr | None = None
            columns: list[str] = []
            if isinstance(alias, exp.TableAlias):
                ident = alias.this
                columns = [c.name.lower() for c in alias.columns]
            elif isinstance(alias, exp.Identifier):
                # A plain alias: ClickHouse's ARRAY JOIN arr AS a.
                ident = alias
            outputs: frozenset[str] | None = None
            listed: frozenset[str] | None = None
            if isinstance(node, exp.Table) and node.name:
                ident = ident or node.this
                if self._is_cte_reference(node, cte_refs):
                    cte = self._cte_for(node)
                    ordered = self._query_outputs(cte.this) if cte else None
                    # The CTE's own list first (WITH c(loc) AS ...), then the
                    # reference's (FROM c AS d(x)).
                    if cte is not None:
                        cte_alias = cte.args.get("alias")
                        ordered = _renamed(
                            ordered,
                            (
                                [c.name.lower() for c in cte_alias.columns]
                                if isinstance(cte_alias, exp.TableAlias)
                                else []
                            ),
                        )
                    ordered = _renamed(ordered, columns)
                    outputs = _names(ordered)
                else:
                    outputs = node.meta.get(_LISTED) or self._table_outputs(
                        node.name.lower()
                    )
                    # The ontology keeps no reliable column order here, so a
                    # list renames some column: either name may be in use.
                    if outputs is not None and columns:
                        listed = frozenset(columns)
                        outputs = outputs | listed
            elif isinstance(node, exp.Subquery) and isinstance(node.this, exp.Query):
                ordered = _renamed(self._query_outputs(node.this), columns)
                outputs = _names(ordered)
            # Anything else (UNNEST, VALUES, a table function): unknown, a
            # column list or not -- it may name only the first of them.
            of = node.name.lower() if isinstance(node, exp.Table) else ""
            name = written = None
            if isinstance(ident, exp.Identifier) and ident.name:
                name, written = ident.name.lower(), ident.sql(dialect=dialect)
            found.append(
                _Relation(
                    name, written, outputs, of, outputs if listed is None else listed
                )
            )
        return found

    def _table_outputs(self, table_key: str) -> frozenset[str] | None:
        """A table's or view's columns, lower-cased; None when not known."""
        if table_key in self._known_views:
            columns = self._known_views[table_key]
            return frozenset(columns) if columns else None
        schema = (
            self._schema_cache.tables.get(table_key) if self._schema_cache else None
        )
        return frozenset(schema.columns) if schema is not None else None

    @staticmethod
    def _query_outputs(query: exp.Expr) -> tuple[str, ...] | None:
        """A query's outputs in order, lower-cased; None behind a star.

        One per projection, so a column list renames the right one: an
        expression without a name (``id + 1``) holds its place as ``""``,
        where ``named_selects`` would leave it out and shift the rest. A
        parenthesized column keeps its name (``(address)``). A set operation
        is named by its first branch, by position -- unless it matches its
        branches ``BY NAME``: then each branch's columns are in it, the first
        branch's in order, then those the others add.
        """
        if isinstance(query, exp.Subquery):
            return OBQCValidator._query_outputs(query.this)
        if isinstance(query, exp.SetOperation):
            left = OBQCValidator._query_outputs(query.left)
            if not query.args.get("by_name"):
                return left
            if query.args.get("on"):
                # BY NAME ON (...): which columns it keeps is not read here.
                return None
            right = OBQCValidator._query_outputs(query.right)
            # An unnamed output is matched by the name the database gives it
            # (DuckDB: its text), which is not read here: where one is, which
            # columns the union has, and in what order, is unknown.
            if left is None or right is None or "" in left or "" in right:
                return None
            return (*left, *(n for n in right if n not in left))
        if not isinstance(query, exp.Query):
            return None
        projections = query.selects
        if any(
            isinstance(p, exp.Star) or isinstance(p.this, exp.Star) for p in projections
        ):
            return None
        names = []
        for projection in projections:
            unwrapped = (
                projection.unnest() if isinstance(projection, exp.Paren) else projection
            )
            names.append(
                unwrapped.alias_or_name.lower()
                if isinstance(unwrapped, (exp.Alias, exp.Column))
                else ""
            )
        return tuple(names)

    @staticmethod
    def _cte_for(table: exp.Table) -> exp.CTE | None:
        """The CTE a reference binds to: the innermost WITH defining its name.

        Within a WITH, a CTE's body sees only the CTEs declared before it.
        """
        name = table.name.lower()
        node: exp.Expr | None = table.parent
        inside: exp.CTE | None = None
        while node is not None:
            if isinstance(node, exp.CTE):
                inside = node
            with_ = node.args.get("with_") or node.args.get("with")
            if isinstance(with_, exp.With):
                ctes = [c for c in with_.expressions if isinstance(c, exp.CTE)]
                ours = [i for i, c in enumerate(ctes) if c is inside]
                for cte in ctes[: ours[0]] if ours else ctes:
                    if cte.alias_or_name.lower() == name:
                        return cte
            node = node.parent
        return None

    def _stray_qualifier(
        self,
        column: exp.Column,
        owner: exp.Select,
        seen: tuple[_Source, ...],
        cte_refs: set[int],
        dialect: str = "postgres",
    ) -> _Stray | None:
        """The reference, when its qualifier names nothing it can see.

        ``SELECT products.category FROM orders``: ``products`` may be a table
        of the schema, but this SELECT does not read it, so no database runs
        the query -- and judged as a column of the table its qualifier names,
        it passed. Not every dotted name is a table's column, so the
        reference is let be wherever the qualifier may be something else:

        - a name with a schema or catalog part as well, whose middle part may
          be a struct column (``c.address.city``);
        - a column of a table in sight, or an output of a relation in sight,
          of that name (a struct: ``address.city``), a column an alias list
          in sight names (BigQuery's ``UNNEST(arr) AS x``) -- or a relation
          in sight whose columns are not known (a view the ontology cannot
          describe, ``UNNEST``, a table function, a star). Only relations the
          reference sees count (:meth:`_visible_relations`), not ones of
          another subquery;
        - the parameter of a lambda around it (``x -> x.price``);
        - a query that pivots, whose aliases name no relation sqlglot lists.

        Args:
            column: The reference.
            owner: The SELECT it stands in.
            seen: What :meth:`_scope_sources` says *owner* sees.
            cte_refs: The references to CTEs.
            dialect: The sqlglot dialect.

        Returns:
            The reference and what may be written instead, or None.
        """
        if (
            column.args.get("db")
            or column.args.get("catalog")
            or self._schema_cache is None
        ):
            return None
        qualifier = column.table
        key = qualifier.lower()
        tested = self._names_tested(owner, key, column, dialect)
        if not tested and any(source.known_as == key for source in seen):
            return None
        lambda_ = column.find_ancestor(exp.Lambda)
        while lambda_ is not None:
            if key in {p.name.lower() for p in lambda_.expressions}:
                return None
            lambda_ = lambda_.find_ancestor(exp.Lambda)
        if next(column.root().find_all(exp.Pivot), None) is not None:
            return None
        relations = self._visible_relations(owner, cte_refs, dialect, column)
        if any(relation.name == key for relation in relations):
            return None
        having: list[str] = []
        aliases: list[str] = []
        hidden: list[str] = []
        name = column.name.lower()
        # Every name a suggestion writes is as the query wrote it, quotes and
        # all: a relation by its alias, the column by the reference itself.
        written_column = column.this.sql(dialect=dialect)
        for _, relation, outputs, of, certain in relations:
            # A column of a relation in sight may be a struct the dotted name
            # reads into -- also of one without a name: (SELECT address ...).
            if outputs is None or key in outputs:
                return None
            # Not a name that AS u(uid, uname) may have replaced.
            has = certain is not None and name in certain
            if relation and of == key:
                aliases.append(relation)
                if has or isinstance(column.this, exp.Star):
                    hidden.append(f"{relation}.{written_column}")
            if relation and has:
                having.append(f"{relation}.{written_column}")
        # Its table is in sight by an alias, and has the column: that is meant.
        return _Stray(
            column.sql(dialect=dialect),
            qualifier,
            column.name,
            tuple(dict.fromkeys(hidden or having)),
            tuple(dict.fromkeys(aliases)),
            tested,
        )

    def _scope_sources(
        self,
        select: exp.Select,
        cache: dict[int, tuple[_Source, ...]],
        cte_refs: set[int],
        dialect: str,
    ) -> tuple[_Source, ...]:
        """The tables a reference in *select* can see, and how it can name them.

        The same tables and order as :meth:`_scope_tables`, CTEs left out,
        then the names of every other relation in sight. Which name a
        reference uses depends on all of them, so :func:`_qualified` chooses.
        """
        cached = cache.get(id(select))
        if cached is not None:
            return cached
        own = []
        for table in select.find_all(exp.Table):
            if not table.name or table.find_ancestor(exp.Select) is not select:
                continue
            if self._is_cte_reference(table, cte_refs):
                continue
            alias = table.args.get("alias")
            if alias is not None and alias.this:
                written = alias.this.sql(dialect=dialect)
                # Its columns may go by other names: none of them is offered.
                of = None if _listed(table) or _LISTED in table.meta else table.name
                own.append(_Source(of, alias.name.lower(), written, written))
                continue
            path = ".".join(
                part.sql(dialect=dialect)
                for part in (
                    table.args.get("catalog"),
                    table.args.get("db"),
                    table.this,
                )
                if part
            )
            own.append(
                _Source(
                    table.name,
                    table.name.lower(),
                    table.this.sql(dialect=dialect),
                    path,
                )
            )
        # The other relations offer no columns, but a name they take is not
        # free: beside (SELECT 0 AS total) orders, orders.total is ambiguous.
        own += [
            _Source(None, name.name.lower(), written, written)
            for name in self._relation_names(select, cte_refs)
            for written in (name.sql(dialect=dialect),)
        ]
        parent = self._enclosing_select(select)
        outer = (
            self._scope_sources(parent, cache, cte_refs, dialect)
            if parent is not None
            else ()
        )
        sources = tuple(dict.fromkeys((*own, *outer)))
        cache[id(select)] = sources
        return sources

    @staticmethod
    def _relations_of(select: exp.Select) -> Iterator[exp.Expr]:
        """Each relation *select* reads, in order, none of a SELECT inside it.

        Whatever its ``FROM``, its joins (also those inside parentheses) and
        Spark's ``LATERAL VIEW`` name.
        """
        from_ = select.args.get("from_") or select.args.get("from")
        pending: list[exp.Expr] = [from_.this] if from_ is not None else []
        pending += [join.this for join in select.args.get("joins") or []]
        pending += list(select.args.get("laterals") or [])
        pending.reverse()
        while pending:
            node = pending.pop()
            inside = [join.this for join in node.args.get("joins") or []]
            pending += reversed(inside)
            if (
                isinstance(node, exp.Subquery)
                and not node.alias
                and (
                    isinstance(node.this, exp.Subquery)  # ((SELECT ...) AS a JOIN b)
                    or not isinstance(node.this, exp.Query)
                )
            ):
                # Only parentheses, around a join: what they hold is in sight.
                pending.append(node.this)
                continue
            yield node

    def _read_listed_columns(
        self, parsed: exp.Expr, result: OBQCResult, cte_refs: set[int], dialect: str
    ) -> exp.Expr:
        """Have *parsed* read tables by their own columns, not an alias's names.

        ``SUM(amount) FROM orders AS o(id, buyer_id, amount)`` adds up
        ``o.total``: written so, every rule judges it as the measure it is.
        An output keeps its name, ``o.total AS amount``. By the places of the
        columns, where the ontology has them. Where it does not, the names
        stay, each qualified by the table it is of.

        Returns:
            The query as it was: *parsed* itself if no alias lists columns.
        """
        tables = {
            id(table): table
            for table in parsed.find_all(exp.Table)
            if table.name
            and _listed(table)
            and not self._is_cte_reference(table, cte_refs)
        }
        if not tables:
            return parsed
        written = parsed.copy()
        listings = {at: self._listing(table, dialect) for at, table in tables.items()}
        for select in parsed.find_all(exp.Select):
            self._drop_unreadable(select, listings, dialect)
        stars = [
            (select, output, outputs)
            for select in parsed.find_all(exp.Select)
            for output in select.expressions
            if (outputs := self._star_outputs(select, output, listings, dialect))
        ]
        reads = []
        cache: dict[int, list[exp.Table]] = {}
        for column in parsed.find_all(exp.Column):
            owner = column.find_ancestor(exp.Select)
            if owner is None or column.find(exp.Star) or column.find_ancestor(exp.Star):
                continue
            table = (
                self._resolve_qualifier_table(
                    owner, column.table, column, dialect, cache
                )
                if column.table
                else self._listing_read(
                    column, owner, listings, result, cte_refs, dialect
                )
            )
            if table is not None and id(table) in tables:
                reads.append((column, owner, table))
        for column, owner, table in reads:
            listing = listings[id(table)]
            name = column.name.lower()
            if listing is not None and name not in listing.own:
                self._report_not_listed(column, [(table, listing)], result, dialect)
                continue
            if not column.table:
                read = self._resolve_qualifier_table(
                    owner, table.alias, column, dialect, cache
                )
                if read is table:
                    column.set("table", table.args["alias"].this.copy())
                else:
                    # Its alias names another relation here, too.
                    column.meta[_SETTLED] = True
                    if table.find_ancestor(exp.Select) is not owner:
                        continue
            if listing is None or listing.own[name] == name:
                continue
            output = next((e for e in owner.expressions if e.unnest() is column), None)
            before = column.this
            column.set("this", exp.to_identifier(listing.own[name]))
            if output is not None:
                named = exp.Alias(this=output.copy(), alias=before.copy())
                output.replace(named)
        for select, star, outputs in stars:
            every: list[exp.Expr] = []
            for output in select.expressions:
                every += outputs if output is star else [output]
            select.set("expressions", every)
        for at, table in tables.items():
            listing = listings[at]
            if listing is not None:
                table.meta[_LISTED] = frozenset(listing.own)
                table.args["alias"].set("columns", None)
        return written

    def _listing(self, table: exp.Table, dialect: str) -> _Listing | None:
        """What the names that the alias of *table* lists are; None if not known.

        An alias may name the first columns only; the others keep theirs.
        """
        schema = self._declared_table(table, dialect)
        listed = _listed(table)
        width = schema.star_width() if schema is not None else None
        if (
            schema is None
            or width is None
            or len(listed) > width
            or schema.case_twins()
            or table.args.get("pivots")
        ):
            return None
        every = sorted(
            schema.columns.values(),
            # Those * leaves out (MySQL's INVISIBLE) have no place, and no alias.
            key=lambda column: (column.ordinal is None, column.ordinal or 0),
        )
        own = [column.name.lower() for column in every]
        names = [*listed, *own[len(listed) :]]
        if len(set(names)) < len(names):
            return None
        return _Listing(dict(zip(names, own, strict=True)), tuple(names[:width]))

    def _drop_unreadable(
        self, select: exp.Select, listings: dict[int, _Listing | None], dialect: str
    ) -> None:
        """Take from *listings* the tables whose columns cannot be written out.

        Those a NATURAL join, or a USING of a name that is not the column's
        own, folds, and those a star reads that says more than what to leave
        out. None for each.
        """
        relations = list(self._relations_of(select))
        listed = [r for r in relations if listings.get(id(r)) is not None]
        if not listed:
            return
        joins = [
            join
            for join in select.find_all(exp.Join)
            if join.find_ancestor(exp.Select) is select
        ]
        natural = any((join.method or "").upper() == "NATURAL" for join in joins)
        folded = {
            column.name.lower()
            for join in joins
            for column in join.args.get("using") or []
        }
        for relation in listed:
            listing = listings[id(relation)]
            renamed = {
                name
                for new, own in (listing.own.items() if listing else ())
                if new != own
                for name in (new, own)
            }
            if natural or folded & renamed:
                listings[id(relation)] = None
        for output in select.expressions:
            if self._star_of(output) is None:
                continue
            if self._star_outputs(select, output, listings, dialect) is None:
                for relation in self._star_reads(select, output, dialect):
                    if id(relation) in listings:
                        listings[id(relation)] = None

    @staticmethod
    def _star_of(output: exp.Expr) -> exp.Star | None:
        """The star *output* is: ``*`` or ``t.*``."""
        star = output.this if isinstance(output, exp.Column) else output
        return star if isinstance(star, exp.Star) else None

    def _star_reads(
        self, select: exp.Select, output: exp.Expr, dialect: str
    ) -> list[exp.Expr]:
        """The relations of *select* whose columns the star *output* returns."""
        hidden = self._hidden_relations(select, output, dialect)
        of = output.table.lower() if isinstance(output, exp.Column) else ""
        return [
            relation
            for relation in self._relations_of(select)
            if not self._within(relation, hidden)
            and (not of or (relation.alias_or_name or "").lower() == of)
        ]

    def _star_outputs(
        self,
        select: exp.Select,
        output: exp.Expr,
        listings: dict[int, _Listing | None],
        dialect: str,
    ) -> list[exp.Expr] | None:
        """What the star *output* returns, the tables of *listings* by column.

        Empty for one that reads none of them, or no star; None where it
        cannot be written out.
        """
        star = self._star_of(output)
        if star is None:
            return []
        read = self._star_reads(select, output, dialect)
        if not any(listings.get(id(relation)) for relation in read):
            return []
        but = {column.name.lower() for column in star.args.get("except_") or []}
        joined = len(read) > 1 and any(
            join.args.get("using")
            for join in select.find_all(exp.Join)
            if join.find_ancestor(exp.Select) is select
        )
        if (
            star.args.get("replace")
            or star.args.get("rename")
            or (len(read) > 1 and but)
            or joined
        ):
            return None
        outputs: list[exp.Expr] = []
        for relation in read:
            name = self._name_of(relation)
            if name is None:
                return None
            listing = listings.get(id(relation))
            if listing is None:
                outputs.append(exp.Column(this=exp.Star(), table=name.copy()))
                continue
            outputs += [
                exp.alias_(
                    exp.Column(
                        this=exp.to_identifier(listing.own[new]), table=name.copy()
                    ),
                    new,
                )
                for new in listing.starred
                if new not in but
            ]
        return outputs

    def _listing_read(
        self,
        column: exp.Column,
        owner: exp.Select,
        listings: dict[int, _Listing | None],
        result: OBQCResult,
        cte_refs: set[int],
        dialect: str,
    ) -> exp.Table | None:
        """The table whose alias lists the unqualified *column*, if one does.

        The innermost SELECT with a relation that has it decides. One that no
        relation has but by a name its alias replaced is reported.
        """
        name = column.name.lower()
        outputs = {e.alias.lower() for e in owner.expressions if e.alias}
        ordered = column.find_ancestor(exp.Ordered, exp.Select)
        if name in outputs and ordered is not None and ordered.this is column:
            return None  # ORDER BY reads an output first.
        replaced = []
        node: exp.Select | None = owner
        here: exp.Expr = column
        while node is not None:
            hidden = self._hidden_relations(node, here, dialect)
            if here is column:
                # Not the (a JOIN b ON ...) whose ON it stands in.
                hidden = [r for r in hidden if not self._within(column, [r])]
            tables = [
                relation
                for relation in self._relations_of(node)
                if id(relation) in listings
                and isinstance(relation, exp.Table)
                and not self._within(relation, hidden)
            ]
            having = []
            unsure = False  # Which of its own names a table still has.
            for table in tables:
                listing = listings[id(table)]
                if name in (_listed(table) if listing is None else listing.own):
                    having.append(table)
                elif listing is None:
                    schema = self._declared_table(table, dialect)
                    unsure = unsure or schema is None or name in schema.columns
                elif name in listing.own.values():
                    replaced.append((table, listing))
            if having:
                return having[0] if len(having) == 1 else None
            if unsure:
                return None
            aliases = {table.alias.lower() for table in tables}
            for relation in self._own_relations(node, cte_refs, dialect, hidden):
                if relation.name in aliases:
                    continue
                if relation.outputs is None or name in relation.outputs:
                    return None
            here = node
            node = self._enclosing_select(node)
        if replaced and name not in outputs:
            self._report_not_listed(column, replaced, result, dialect)
        return None

    def _report_not_listed(
        self,
        column: exp.Column,
        read: list[tuple[exp.Table, _Listing]],
        result: OBQCResult,
        dialect: str,
    ) -> None:
        """Report *column*, which the alias of a table *read* lists under no name."""
        column.meta[_SETTLED] = True
        name = column.name
        meant = [
            f"{table.args['alias'].this.sql(dialect=dialect)}.{new}"
            for table, listing in read
            for new, own in listing.own.items()
            if own == name.lower()
        ]
        aliases = " and ".join(table.alias for table, _ in read)
        result.issues.append(
            OBQCIssue(
                issue_type=OBQCIssueType.COLUMN_NOT_FOUND,
                severity=OBQCSeverity.ERROR,
                message=f"Column '{name}' not found in {aliases}, "
                "whose alias names the columns",
                location="Column reference",
                suggestion=did_you_mean([Match(m) for m in meant])
                or listing("columns", (new for _, names in read for new in names.own)),
                related_entities=[column.sql(dialect=dialect)],
                did_you_mean=meant,
            )
        )

    @staticmethod
    def _name_of(relation: exp.Expr) -> exp.Identifier | None:
        """What a reference calls *relation*: its alias, or a table's name."""
        alias = relation.args.get("alias")
        name: Any = None
        if isinstance(alias, exp.TableAlias) and alias.this:
            name = alias.this
        elif isinstance(alias, exp.Identifier):
            # A plain alias: ClickHouse's ARRAY JOIN arr AS a.
            name = alias
        elif isinstance(relation, exp.Table) and relation.name:
            name = relation.this
        return name if isinstance(name, exp.Identifier) and name.name else None

    def _relation_names(
        self, select: exp.Select, cte_refs: set[int]
    ) -> list[exp.Identifier]:
        """Names of *select*'s relations other than the schema's tables.

        A CTE, a derived table, ``VALUES``, ``UNNEST``, a table function,
        ``LATERAL``: by alias or, a CTE, by its name. As the query wrote it,
        quoted or not: what a suggestion repeats.
        """
        names = (
            self._name_of(relation)
            for relation in self._relations_of(select)
            if not (isinstance(relation, exp.Table) and relation.name)
            or self._is_cte_reference(relation, cte_refs)
        )
        return [name for name in names if name is not None]

    def _scope_tables(
        self,
        select: exp.Select,
        cache: dict[Any, tuple[tuple[tuple[str, bool], ...], ...]],
        cte_refs: set[int],
        at: exp.Expr | None = None,
        dialect: str = "",
    ) -> tuple[tuple[tuple[str, bool], ...], ...]:
        """Tables a name in *select* may resolve against, innermost level first.

        Returned as levels rather than one flat set because SQL resolves a name
        in the innermost scope that provides it and stops. Flattening made
        ``SELECT name FROM users WHERE EXISTS (SELECT 1 FROM orders WHERE id =
        user_id)`` look ambiguous between orders.id and users.id, when the
        inner ``id`` is simply orders.id.

        Enclosing levels are still included: a correlated subquery legally
        references them, so dropping them would report those names as missing.

        Args:
            select: The SELECT a column appears in.
            cache: Memo keyed by the SELECT and the relations hidden from it.
            at: Where the column stands: only the relations it can read count
                (:meth:`_hidden_relations`) -- not a table joined later, nor
                one a SEMI join before it only tested for.
            dialect: The sqlglot dialect.

        Returns:
            One tuple per scope level, innermost first, each holding
            ``(table name, is a CTE reference)`` pairs.
        """
        hidden = self._hidden_relations(select, at, dialect)
        key = (id(select), frozenset(id(relation) for relation in hidden))
        cached = cache.get(key)
        if cached is not None:
            return cached

        own = tuple(
            dict.fromkeys(
                (t.name, self._is_cte_reference(t, cte_refs))
                for t in select.find_all(exp.Table)
                if t.name
                and t.find_ancestor(exp.Select) is select
                and not (hidden and self._within(t, hidden))
            )
        )
        # A CTE body is not a nested scope of the query that declares it: it
        # may reference earlier CTEs and real tables, never that query's FROM.
        # Treating it as nested let the outer query's tables answer for names
        # inside the CTE -- and, once WITH aliases became undescribable, let a
        # mere reference to the CTE excuse any bogus name in its own body.
        # It does see what encloses that query (_enclosing_select).
        parent = self._enclosing_select(select)
        outer = (
            self._scope_tables(parent, cache, cte_refs, select, dialect)
            if parent is not None
            else ()
        )

        levels = (own, *outer) if own else outer
        cache[key] = levels
        return levels

    def _enclosing_select(self, query: exp.Expr) -> exp.Select | None:
        """The SELECT whose names a reference in *query* sees next, or None.

        Its parent SELECT -- except for a CTE's body, which is not nested in
        the query declaring the CTE: it sees what that query sees, not that
        query's own FROM. In ``SELECT (WITH x AS (SELECT o.total AS total)
        SELECT SUM(total) FROM x) FROM orders o``, the body reads the outer
        ``o``; under a top-level WITH there is nothing further out.

        Args:
            query: The SELECT (or other query) a reference appears in.

        Returns:
            The next SELECT out, or None.
        """
        node = query.parent
        while node is not None and not isinstance(node, exp.Select):
            if isinstance(node, exp.CTE):
                with_ = node.parent
                declaring = with_.parent if with_ is not None else None
                return (
                    self._enclosing_select(declaring) if declaring is not None else None
                )
            node = node.parent
        return node

    @staticmethod
    def _is_cte_body(select: exp.Select) -> bool:
        """Whether *select* is the body of a WITH clause definition.

        Args:
            select: The SELECT to classify.

        Returns:
            True if the nearest enclosing construct is a CTE definition rather
            than an enclosing query.
        """
        node = select.parent
        while node is not None and not isinstance(node, exp.Select):
            if isinstance(node, exp.CTE):
                return True
            node = node.parent
        return False

    def _select_alias_references(
        self, parsed: exp.Expr, result: OBQCResult, dialect: str
    ) -> set[int]:
        """Identify column nodes that legally reference a SELECT alias.

        ``SELECT SUM(total) AS revenue FROM orders ORDER BY revenue`` is valid
        SQL, but ``revenue`` is not a column of any table, so the column rule
        reported it missing and -- being an error -- blocked the query.

        Resolution is per SELECT and per clause. An alias is visible only to
        clauses evaluated after the select list, and only within the query that
        declared it: a subquery's alias must not excuse a bogus name in the
        outer SELECT.

        Args:
            parsed: Parsed query.
            result: Result to record resolved alias names on (reporting only).
            dialect: Database dialect, which decides where aliases are visible.

        Returns:
            ``id()`` of every column node that is an alias reference.
        """
        clauses = ALIAS_VISIBLE_CLAUSES.get(
            dialect.lower(), DEFAULT_ALIAS_VISIBLE_CLAUSES
        )
        alias_refs: set[int] = set()

        for select in parsed.find_all(exp.Select):
            aliases = {
                projection.alias.lower()
                for projection in select.expressions
                if isinstance(projection, exp.Alias) and projection.alias
            }
            if not aliases:
                continue

            standalone_only = dialect.lower() in ALIAS_STANDALONE_ONLY

            for clause in clauses:
                node = select.args.get(clause)
                if node is None:
                    continue
                for column in node.find_all(exp.Column):
                    # A qualified reference names a real table, so it is not an
                    # alias use and stays subject to the normal column rule.
                    if column.table or column.name.lower() not in aliases:
                        continue
                    # A nested SELECT re-declares its own scope; its clauses
                    # are resolved on its own iteration, not this one.
                    if column.find_ancestor(exp.Select) is not select:
                        continue
                    if standalone_only and not self._is_standalone_key(column, node):
                        continue
                    alias_refs.add(id(column))
                    result.select_aliases.add(column.name.lower())

        return alias_refs

    def _is_real_column(self, name: str, result: OBQCResult) -> bool:
        """Whether *name* is a column of some table the query references.

        Args:
            name: Bare or qualified column name, lower-cased.
            result: Result carrying the query's tables.

        Returns:
            True if any queried table declares the column.
        """
        if self._schema_cache is None:
            return False

        bare = name.split(".")[-1]
        for table_name in result.parsed_tables:
            table = self._schema_cache.tables.get(table_name.lower())
            if table and bare in table.columns:
                return True
        return False

    def _is_standalone_key(self, column: exp.Column, clause_node: exp.Expr) -> bool:
        """Whether *column* is a whole sort/group key rather than part of one.

        ``ORDER BY t`` refers to the output name; ``ORDER BY t + 1`` is an
        expression, which strict dialects evaluate over input columns only.

        Args:
            column: Candidate alias reference.
            clause_node: The ORDER BY / GROUP BY node containing it.

        Returns:
            True if the column is one of the clause's top-level keys.
        """
        keys = (
            self._group_by_keys(clause_node)
            if isinstance(clause_node, exp.Group)
            else clause_node.expressions
        )
        for key in keys:
            # ORDER BY keys are wrapped in Ordered (carrying ASC/DESC etc.);
            # GROUP BY keys are the expressions themselves.
            target = key.this if isinstance(key, exp.Ordered) else key
            if target is column:
                return True
        return False

    def _extract_joins(
        self,
        parsed: exp.Expr,
        result: OBQCResult,
        cte_refs: set[int],
        dialect: str = "",
    ) -> None:
        """Extract join information from parsed query."""
        # Alias maps are built per SELECT. Table aliases are scoped to the
        # query that declares them, and a subquery may reuse an outer one: a
        # single map over the whole tree let "FROM order_items u" inside an
        # EXISTS overwrite the outer "FROM users u", so the outer join's ON
        # condition resolved to order_items and its fan-out was judged against
        # the wrong table -- silently dropping a fan-trap warning.
        for scope_index, select in enumerate(parsed.find_all(exp.Select)):
            alias_map = self._build_alias_map(select)
            # What its outputs, WHERE and GROUP BY read by: not a relation
            # a SEMI or ANTI join only tests for (only_tests), whose alias
            # a later join may even take again.
            read_map = self._build_alias_map(
                select,
                [
                    join.this
                    for join in select.args.get("joins") or []
                    if only_tests(join, dialect)
                ],
            )
            first = self._first_read(select, cte_refs, dialect)
            # What each USING or NATURAL join compares, and the columns
            # they fold into one, which a bare name reads.
            folds = folded(
                select, partial(self._known_columns, cte_refs=cte_refs), dialect
            )
            merged = self._merged_tables(folds.read_at(), read_map, dialect)
            required = partial(
                self._never_null_column, cte_refs=cte_refs, dialect=dialect
            )
            # The relation WHERE reads a bare name from; ClickHouse may read
            # an output's alias instead.
            where_owner = (
                None
                if dialect == "clickhouse"
                else partial(
                    self._sole_owner,
                    references=self._visible_references(
                        select, None, cte_refs, dialect
                    ),
                    dialect=dialect,
                    merged=folds.read_at(),
                )
            )
            # Whether the SELECT owning these joins aggregates. Fan-out only
            # inflates a total if the aggregation happens over these joins --
            # an aggregate in some unrelated subquery does not.
            scope_aggregates = self._select_aggregates(select)
            # Whether any of them is one duplication would corrupt. MAX and
            # COUNT(DISTINCT ...) read the same answer off multiplied rows, so
            # a query using only those is safe across any join shape -- and was
            # being blocked outright by the rules below.
            scope_sensitive = bool(self._duplication_sensitive_aggregates(select))
            # Tables whose columns this SELECT adds up. A join can only report
            # a wrong number if it multiplies rows a measure is taken from.
            measure_tables = self._measure_tables(select, read_map, first, merged)
            if scope_sensitive:
                # The tables whose rows this SELECT may repeat: not a CTE,
                # whatever its name, nor one joined so that its rows stay
                # once each and the rows before it too -- a SEMI or ANTI
                # join's (only tested for, or shown once per row before it,
                # unless it is measured), POSITIONAL's.
                held = {
                    id(join.this)
                    for index, join in enumerate(select.args.get("joins") or [])
                    if not (
                        repeats := self._repeated_sides(
                            join,
                            select,
                            folds.compared.get(index),
                            dialect,
                            required,
                            where_owner,
                        )
                    )[0]
                    and not (
                        repeats[1]
                        and isinstance(join.this, exp.Table)
                        and join.this.name.lower() in measure_tables
                    )
                }
                result.aggregating_scopes.append(
                    tuple(
                        dict.fromkeys(
                            t.name
                            for t in select.find_all(exp.Table)
                            if t.name
                            and t.find_ancestor(exp.Select) is select
                            and not self._is_cte_reference(t, cte_refs)
                            and id(t) not in held
                        )
                    )
                )

            # The comma form's join conditions live in WHERE, so a join here
            # may carry no ON and still be conditioned.
            where_joins = self._where_joins_tables(select)

            # Tables a constant-valued conditional aggregate counts by. Judged
            # separately: those are ambiguous rather than provably wrong.
            counted_tables = self._counted_tables(select, read_map, first, merged)
            # The FROM table an unconditional COUNT(*) of this SELECT counts.
            row_counted = self._row_counted_table(select, cte_refs)
            # Tables whose values a SUM or AVG adds up DISTINCT: no repeat of a
            # row changes those, but equal values of two rows count once.
            distinct_tables = (
                self._distinct_measure_tables(
                    select, read_map, cte_refs, dialect, merged
                )
                if scope_aggregates and select.args.get("joins")
                else set()
            )
            # Tables whose rows this SELECT's GROUP BY keeps once per group:
            # a fan-out join cannot inflate what is taken from them.
            grain_kept = (
                self._kept_once(select, cte_refs, dialect)
                if scope_aggregates and select.args.get("joins")
                else set()
            )
            # What a fan-trap sketch needs to know of the grouping: whether
            # there is one, and which tables its keys come from.
            grouped = select.args.get("group") is not None
            group_tables = (
                self._group_tables(select, read_map, dialect) if grouped else set()
            )
            outer_tables = self._outer_tables(select, read_map, group_tables, dialect)

            for position, join in enumerate(select.args.get("joins") or []):
                # An unqualified column is read among the relations its
                # condition can see (_visible_references).
                visible = self._visible_references(select, position, cte_refs, dialect)
                owner = partial(
                    self._sole_owner,
                    references=visible,
                    dialect=dialect,
                    merged=folds.read_at(position),
                )
                # The names its condition reads by: those it sees first.
                seen_as = {**alias_map, **{n: t for n, t in visible.items() if t}}
                join_info: dict[str, Any] = {
                    "type": join.kind or "INNER",
                    "table": None,
                    "on_condition": None,
                    "scope_aggregates": scope_aggregates,
                    # Whether this scope's aggregates can be corrupted at all.
                    "scope_sensitive": scope_sensitive,
                    # Identifies the owning SELECT so fan-out is counted within
                    # one query rather than pooled across unrelated ones. A
                    # traversal index, not id(select): object addresses vary
                    # per run, and this value must never reach a response.
                    "scope_id": scope_index,
                    # Real table names referenced by the ON condition. Fan-trap
                    # detection needs to know which table this join attaches
                    # to, and the ON condition is the only place that says so.
                    "on_tables": [],
                    # Column-to-column equalities the ON condition states,
                    # each a pair of (table, column), lower-cased: which
                    # relationship a join uses, when two tables are related
                    # more than one way.
                    "on_comparisons": frozenset(),
                    # Pairs of tables of the schema whose columns the join's
                    # condition compares, in any position: which rows it pairs.
                    "compared_tables": [],
                    # Tables this SELECT sums or averages over, lower-cased.
                    "measure_tables": measure_tables,
                    "counted_tables": counted_tables,
                    "distinct_measure_tables": distinct_tables,
                    "row_counted": row_counted,
                    "kept_once": grain_kept,
                    # LEFT, RIGHT, FULL, or "" for an inner join. "type" holds
                    # the join's kind, which sqlglot leaves empty for a LEFT
                    # JOIN, so it reads INNER there.
                    "side": (join.side or "").upper(),
                    # Whether the join pairs a row with every row it
                    # matches, so that it can repeat rows at all.
                    "pairing": (join.args.get("kind") or "").upper() in _PAIRING_KINDS
                    and (join.args.get("method") or "").upper() not in _BOUNDED_METHODS
                    and not keeps_unmatched(
                        select,
                        join,
                        folds.compared.get(position),
                        dialect,
                        required,
                        where_owner,
                    ),
                    "grouped": grouped,
                    # Lower-cased tables the GROUP BY keys come from, and
                    # every table the SELECT reads outside FROM and WHERE;
                    # None when that is not known for certain.
                    "group_tables": group_tables,
                    "outer_tables": outer_tables,
                    # Whether the join may repeat the rows before it, and
                    # the joined table's (_repeated_sides).
                    "repeats": self._repeated_sides(
                        join,
                        select,
                        folds.compared.get(position),
                        dialect,
                        required,
                        where_owner,
                    ),
                    # The ON condition as written and the names it uses, for a
                    # sketch that must keep the predicate the query states.
                    "on_node": None,
                    "alias_map": alias_map,
                }

                # How to name this join in a message. A joined subquery has
                # no table name, and the missing-condition error read "JOIN
                # with 'None' has no ON condition".
                joined_item = join.this
                join_info["label"] = (
                    (
                        getattr(joined_item, "alias", "")
                        or getattr(joined_item, "name", "")
                    )
                    if joined_item is not None
                    else ""
                ) or "subquery"

                # Get joined table
                if join.this and isinstance(join.this, exp.Table):
                    join_info["table"] = join.this.name
                    # Judged at the reference: the FK rule cannot speak about a
                    # CTE, but the same name may be a real table elsewhere.
                    join_info["table_is_cte"] = self._is_cte_reference(
                        join.this, cte_refs
                    )

                # Whether the join is conditioned at all -- by ON, by USING or
                # NATURAL, or by a cross-table predicate in WHERE. Recorded so
                # the missing-condition rule does not demand an ON that these
                # forms never have. None of them yields a pair of qualified
                # columns in the join itself, so they are not judged for
                # fan-out.
                join_info["has_condition"] = (
                    self._join_is_qualified(join) or where_joins
                )

                # Get ON condition
                on_clause = join.args.get("on")
                if on_clause is not None:
                    join_info["on_condition"] = on_clause.sql()
                    join_info["on_node"] = on_clause
                    join_info["on_tables"] = self._condition_tables(
                        on_clause, alias_map, select, owner, visible
                    )
                    join_info["cte_anchors"] = self._relation_named_tables(
                        on_clause, alias_map, visible
                    )
                    join_info["on_comparisons"] = self._column_comparisons(
                        on_clause, seen_as, owner
                    )
                    join_info["compared_tables"] = self._compared_tables(
                        on_clause, select, visible, join.this, owner=owner
                    )
                    self._through_folds(
                        join_info, "on_comparisons", folds.read_at(position), visible
                    )
                    self._tie_in_where(
                        select, position, join_info, alias_map, cte_refs, dialect, folds
                    )
                elif join_info["table"] and (
                    join.args.get("using")
                    or (join.args.get("method") or "").upper() == "NATURAL"
                ):
                    self._read_named_columns(
                        join, join_info, visible, folds.held.get(position, {})
                    )
                    self._tie_in_where(
                        select, position, join_info, alias_map, cte_refs, dialect, folds
                    )
                elif join_info["table"]:
                    # A comma join states the same relationship in WHERE.
                    # Reading anchors only from ON let the identical query
                    # escape fan-trap detection by being written the older way:
                    # "FROM orders o, order_items i WHERE i.order_id = o.id"
                    # inflates SUM(o.total) exactly as the JOIN ... ON spelling
                    # does, and returned fan_trap_risk=False.
                    where = select.args.get("where")
                    if where is not None:
                        # WHERE sees every relation of the SELECT.
                        visible = self._visible_references(
                            select, None, cte_refs, dialect
                        )
                        owner = partial(
                            self._sole_owner,
                            references=visible,
                            dialect=dialect,
                            merged=folds.read_at(),
                        )
                        join_info["on_tables"] = self._where_anchors(
                            select,
                            position,
                            alias_map,
                            owner,
                            visible,
                            self._grain_catalog(cte_refs, dialect),
                            self._is_measured(join_info),
                        )
                        join_info["cte_anchors"] = self._relation_named_tables(
                            where, alias_map, visible
                        )
                        seen_as = {
                            **alias_map,
                            **{n: t for n, t in visible.items() if t},
                        }
                        join_info["compared_tables"] = self._compared_tables(
                            where,
                            select,
                            visible,
                            join.this,
                            True,
                            owner,
                            self._names_through(select, position),
                        )
                        for tie in self._where_ties(
                            select,
                            position,
                            owner,
                            None,
                            self._grain_catalog(cte_refs, dialect),
                            self._is_measured(join_info),
                        ):
                            join_info["on_comparisons"] |= self._tied_columns(
                                where.this, tie, seen_as, owner
                            )
                        # Every key the WHERE compares, for the COUNT(*) rule.
                        join_info["where_comparisons"] = self._column_comparisons(
                            where.this, seen_as, owner
                        )
                        self._through_folds(
                            join_info, "where_comparisons", folds.read_at(), visible
                        )

                if nulls := self._nulls_met(
                    select, position, join_info["table"], cte_refs, dialect, folds
                ):
                    for key in ("on_comparisons", "where_comparisons"):
                        join_info[key] = join_info.get(key, frozenset()) | nulls
                result.parsed_joins.append(join_info)

    def _declared_kind(self, table: str, column: str) -> str:
        """The kind of value a column holds as the ontology states its type."""
        known = self._schema_cache.tables.get(table) if self._schema_cache else None
        held = known.columns.get(column) if known is not None else None
        if held is None or not held.sql_type_declared:
            return ""
        return _sql_kind(held.sql_data_type)

    def _nulls_met(
        self,
        select: exp.Select,
        position: int,
        joined: str | None,
        cte_refs: set[int],
        dialect: str,
        folds: Folds,
    ) -> _Comparisons:
        """The key columns by which a join pairs a row with NULL keys.

        Per relationship between the joined table and one before it whose two
        columns the join's condition, or WHERE, reads: those of which the
        referenced one may be NULL in a row the SELECT keeps, whatever
        compares them (:func:`src.null_logic.may_hold`) -- where the other is
        NULL too, and where it is not: ``ON COALESCE(c.code, o.code) =
        o.code`` pairs an order's code with every customer without one.

        Args:
            select: The SELECT owning the join.
            position: The join's index.
            joined: The joined table; None for a derived table.
            cte_refs: The table nodes that read a CTE.
            dialect: The sqlglot dialect.
            folds: What its USING and NATURAL joins compare.

        Returns:
            Each as its pair of (table, column) with :data:`_NULLS_MATCH`,
            or for the latter with :func:`_null_target` of the referenced.
        """
        joins = select.args["joins"]
        join = joins[position]
        if not joined or not isinstance(join.this, exp.Table):
            return frozenset()
        alias = join.this.alias_or_name.lower()
        within = self._names_through(select, position) - {alias}
        visible = self._visible_references(select, None, cte_refs, dialect)
        where = select.args.get("where")

        def passed(at: int) -> bool:
            """Whether each pair of rows this join makes and the SELECT keeps
            passed the condition of the join at *at*.

            Its own; an inner, SEMI, ANY or ASOF join's, which keep no other
            rows. Not one before a RIGHT or FULL join before this one, which
            adds rows that never met it.
            """
            if at == position:
                return True
            other = joins[at]
            side, kind = (other.side or "").upper(), (other.kind or "").upper()
            return (
                (
                    side in ("", "INNER", "ANY", "ALL")
                    or (side == "LEFT" and kind == "SEMI")
                )
                and kind in _MATCHING_KINDS
                and (other.args.get("method") or "").upper() != "POSITIONAL"
                and not any(
                    (j.side or "").upper() in ("RIGHT", "FULL")
                    for j in joins[at + 1 : position]
                )
            )

        conditions: list[tuple[exp.Expr, int | None]] = [
            (j.args["on"], at)
            for at, j in enumerate(joins)
            if j.args.get("on") is not None and passed(at)
        ]
        # Only its own condition reads what a SEMI join adds: a relation
        # joined later may take the name again.
        apart: dict[tuple[int | None, str], str] = {
            (at, name): f"{name} of join {at}"
            for at, j in enumerate(joins)
            if at != position
            and (j.kind or "").upper() in ("SEMI", "ANTI")
            and (j.side or "").upper() != "RIGHT"
            for name in [j.this.alias_or_name.lower()]
        }
        # USING and NATURAL keep no row without the columns they compare: the
        # joined relation's, and that of the one relation it is compared with.
        never = {
            (name, column)
            for at, compared in folds.compared.items()
            if passed(at)
            for column, readers in compared.items()
            for joins_name in [joins[at].this.alias_or_name.lower()]
            for name in (
                apart.get((at, joins_name), joins_name),
                *(readers if len(readers) == 1 else ()),
            )
        }
        if where is not None:
            conditions.append((where.this, None))
        owners = {
            at: partial(
                self._sole_owner,
                references=self._visible_references(select, at, cte_refs, dialect),
                dialect=dialect,
                merged=folds.read_at(at),
            )
            for _, at in conditions
        }

        def ref(column: exp.Column, at: int | None) -> tuple[str, str]:
            name = column.name.lower()
            relation = (column.table or owners[at](name) or "").lower()
            return apart.get((at, relation), relation), name

        def outer(column: exp.Column) -> bool:
            """Whether *column* is read from *select*: a subquery's only by the
            name of a relation of *select* that it has none of."""
            scope = column.find_ancestor(exp.Select)
            while scope is not None and scope is not select:
                if not column.table or column.table.lower() in self._names_through(
                    scope, len(scope.args.get("joins") or ())
                ):
                    return False
                scope = scope.find_ancestor(exp.Select)
            return scope is select

        # The values a condition leaves a column: o.code = 'a', or IN a list.
        pinned: dict[tuple[str, str], set[str]] = {}
        for condition, at in conditions:
            for test in conjuncts(condition):
                if isinstance(test, exp.EQ):
                    sides = (test.this.unnest(), test.expression.unnest())
                    options = [(a, [b]) for a, b in (sides, sides[::-1])]
                elif isinstance(test, exp.In):
                    options = [(test.this.unnest(), test.expressions)]
                else:
                    continue
                for column, items in options:
                    values = {value for item in items if (value := stated(item))}
                    # Each item has to be a literal.
                    if (
                        isinstance(column, exp.Column)
                        and values
                        and all(stated(item) for item in items)
                    ):
                        pinned.setdefault(ref(column, at), values)

        def kept(null: dict[tuple[str, str], bool], kind: str) -> bool:
            """Whether a row may be kept in which *null* columns are NULL, or
            where false, are not; both hold *kind*, "" where not known."""

            def value(column: exp.Column, at: int | None) -> Any:
                if not outer(column):
                    return None
                held = ref(column, at)
                is_null = null.get(held)
                if is_null is False and kind == "text":
                    return pinned.get(held, False)
                return is_null

            def met(condition: exp.Expr, at: int | None) -> bool:
                return may_hold(condition, lambda c: value(c, at), dialect, kind)

            return not any(null.get(column) for column in never) and all(
                met(condition, at) for condition, at in conditions
            )

        # What the join itself compares, not another join.
        read = {
            ref(column, at)
            for condition, at in conditions
            if at in (position, None)
            for column in condition.find_all(exp.Column)
            if column.find_ancestor(exp.Select) is select
        }
        for name, (members, _) in folds.read_at().items():
            if any((member, name) in read for member in members):
                read |= {(member, name) for member in members}
        equal = folds.compared.get(position) or {}

        met = set()
        for other in within:
            table = visible.get(other)
            for rel in self._relationships_between(joined, table) if table else ():
                for child, parent in rel.pairs:
                    ends = {
                        rel.from_table.lower(): child.lower(),
                        rel.to_table.lower(): parent.lower(),
                    }
                    if len(ends) != 2:
                        continue
                    own = (alias, ends[joined.lower()])
                    its = (other, ends[(table or "").lower()])
                    if not {own, its} <= read or own[1] == its[1] in equal:
                        continue
                    kinds = {self._declared_kind(*end) for end in ends.items()}
                    kind = kinds.pop() if len(kinds) == 1 else ""
                    if kept({own: True, its: True}, kind):
                        met.add(frozenset({*ends.items(), _NULLS_MATCH}))
                    one = _referenced(rel).lower()
                    target, source = (own, its) if one == joined.lower() else (its, own)
                    if kept({target: True, source: False}, kind):
                        met.add(frozenset({*ends.items(), _null_target(one)}))
        return frozenset(met)

    def _tie_in_where(
        self,
        select: exp.Select,
        position: int,
        join_info: dict[str, Any],
        alias_map: dict[str, str],
        cte_refs: set[int],
        dialect: str,
        folds: Folds,
    ) -> None:
        """Add what WHERE ties a join with an ``ON`` or ``USING`` by.

        ``orders o JOIN order_items i ON i.qty > 0 WHERE i.order_id = o.id``
        pairs what ``ON i.order_id = o.id`` would, and so does the comma join
        of a relation filtering the lines, whose filter goes to the join's
        ``ON`` once it is written in (:mod:`src.derived_inlining`). Read from
        its ``ON`` alone, the join was tied to nothing, and its fan-out passed.

        Its record gains the tables, the columns compared -- which say the
        relationship used -- and, for a sketch, the condition: as if the
        ``ON`` stated them. An equality with a relation joined later is that
        join's (:meth:`_where_ties`).
        """
        join = select.args["joins"][position]
        where = select.args.get("where")
        if where is None or not isinstance(join.this, exp.Table):
            return
        visible = self._visible_references(select, None, cte_refs, dialect)
        owner = partial(
            self._sole_owner,
            references=visible,
            dialect=dialect,
            merged=folds.read_at(),
        )
        ties = self._where_ties(
            select,
            position,
            owner,
            folds.compared.get(position),
            self._grain_catalog(cte_refs, dialect),
            self._is_measured(join_info),
        )
        if not ties:
            return
        named = self._relation_named_tables(where, alias_map, visible)
        for tie in ties:
            for table in self._condition_tables(tie, alias_map, select, owner, visible):
                if table.lower() in named:
                    continue
                if table not in join_info["on_tables"]:
                    join_info["on_tables"].append(table)
                # Reached through the table here, whatever ON reads by its name.
                join_info["cte_anchors"] = join_info.get("cte_anchors", set()) - {
                    table.lower()
                }
        pairs = join_info["compared_tables"]
        for pair in self._compared_tables(
            where,
            select,
            visible,
            join.this,
            True,
            owner,
            self._names_through(select, position),
        ):
            if pair not in pairs:
                pairs.append(pair)
        seen_as = {**alias_map, **{n: t for n, t in visible.items() if t}}
        on = join_info["on_node"]
        stated = set() if on is None else {c.sql() for c in conjuncts(on)}
        added: list[exp.Expr] = []
        for tie in ties:
            join_info["on_comparisons"] |= self._tied_columns(
                where.this, tie, seen_as, owner
            )
        for conjunct in conjuncts(where.this):
            if not any(tie is node for node in conjunct.walk() for tie in ties):
                continue
            if conjunct.sql() not in stated:
                added.append(conjunct)
        if on is not None and added:
            join_info["on_node"] = exp.and_(on, *added)
        self._through_folds(join_info, "on_comparisons", folds.read_at(), visible)

    @staticmethod
    def _is_measured(join_info: dict[str, Any]) -> bool:
        """Whether the SELECT aggregates the table a join introduces."""
        table = (join_info.get("table") or "").lower()
        measured = {(join_info.get("row_counted") or "").lower()}
        for key in ("measure_tables", "counted_tables", "distinct_measure_tables"):
            measured |= {name.lower() for name in join_info.get(key) or ()}
        return table in measured

    @classmethod
    def _tied_columns(
        cls,
        where: exp.Expr,
        tie: exp.Expr,
        alias_map: dict[str, str],
        owner: Callable[[str], str | None] | None,
    ) -> _Comparisons:
        """The columns *tie* compares, where *where* requires it of every row."""
        if not any(conjunct.unnest() is tie for conjunct in conjuncts(where)):
            return frozenset()
        return cls._column_comparisons(tie, alias_map, owner)

    @staticmethod
    def _names_through(select: exp.Select, position: int) -> set[str]:
        """The names of *select*'s relations up to the join at *position*, its own too."""
        from_ = select.args.get("from_") or select.args.get("from")
        relations = [from_.this] if from_ is not None else []
        relations += [
            join.this for join in (select.args.get("joins") or [])[: position + 1]
        ]
        return {(relation.alias_or_name or "").lower() for relation in relations}

    def _where_ties(
        self,
        select: exp.Select,
        position: int,
        owner: Callable[[str], str | None] | None = None,
        compared: dict[str, list[str]] | None = None,
        catalog: Catalog | None = None,
        measured: bool = True,
    ) -> list[exp.Expr]:
        """What WHERE ties the relation joined at *position* to one before it by.

        Its equalities, ``IS NOT DISTINCT FROM`` too, whatever each side makes
        of its columns (``CAST(i.order_id AS BIGINT) = o.id``). With a
        relation that no equality and nothing in the join's own condition
        compares it with, any test reading both, as in an ``ON``: ``i.order_id
        BETWEEN o.id AND o.id`` -- unless the join is by its primary key, so
        that no row before it is repeated (:meth:`_joined_by_key`), and none
        of its own rows, which several of those may meet, is *measured*.

        One with a relation joined later says nothing of which rows this join
        pairs: that join's rows are compared with this one's, and only that
        join, by its own kind -- an ``ASOF`` join matches one row -- can
        repeat any for it.

        Args:
            select: The SELECT owning the join and the WHERE.
            position: The join's index.
            owner: The name or alias an unqualified column is read through
                (:meth:`_sole_owner`).
            compared: What the join compares by USING or NATURAL: each column
                -> the relations before it whose column that is.
            catalog: The keys of the tables; without it, none is known.
            measured: Whether the SELECT aggregates the joined table.
        """
        joined = select.args["joins"][position].this
        where = select.args.get("where")
        if where is None or not isinstance(joined, exp.Table):
            return []
        key = (joined.alias or joined.name).lower()
        within = self._names_through(select, position)

        def read(node: exp.Expr) -> set[str]:
            """The relations *node* reads, not those a subquery in it does."""
            return {
                name
                for column in node.find_all(exp.Column)
                if column.find_ancestor(exp.Select) is select
                and (
                    name := (
                        column.table.lower()
                        if column.table
                        else (owner and owner(column.name)) or ""
                    )
                )
            }

        equal: list[exp.Expr] = []
        other: list[tuple[exp.Expr, set[str]]] = []
        # The relations the joined one is compared with by some equality, or
        # by its own condition.
        tied: set[str] = set()
        for test in where.find_all(exp.Predicate):
            # A test inside a nested subquery belongs to that scope.
            if test.find_ancestor(exp.Select) is not select:
                continue
            names = read(test)
            if key not in names or len(names) < 2 or not names <= within:
                continue
            if isinstance(test, (exp.EQ, exp.NullSafeEQ)):
                left, right = read(test.this), read(test.expression)
                if left and right and left != right:
                    equal.append(test)
                    tied |= names
                    continue
            other.append((test, names))
        join = select.args["joins"][position]
        on = join.args.get("on")
        for test in on.find_all(exp.Predicate) if on is not None else ():
            if key in (names := read(test)):
                tied |= names
        if join.args.get("using") or (join.args.get("method") or "").upper() == (
            "NATURAL"
        ):
            readers = {name for names in (compared or {}).values() for name in names}
            tied |= readers or within
        untied = [test for test, names in other if names - tied - {key}]
        if (
            untied
            and not measured
            and catalog is not None
            and self._joined_by_key(select, position, catalog, owner)
        ):
            return equal
        return equal + untied

    @staticmethod
    def _joined_by_key(
        select: exp.Select,
        position: int,
        catalog: Catalog,
        owner: Callable[[str], str | None] | None = None,
    ) -> bool:
        """Whether a row meets one row at most of the table joined at *position*.

        Its whole primary key equals columns of the relations before it, of
        its own kind of value: another may equal two keys, as may text of a
        collation that ignores case. Not certain of renamed columns.
        """
        joins = select.args["joins"]
        from_ = select.args.get("from_") or select.args.get("from")
        relations = [from_.this] if from_ is not None else []
        relations += [join.this for join in joins[: position + 1]]
        tables: dict[str, Keyed | None] = {}
        for relation in relations:
            alias = relation.args.get("alias")
            if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
                return False
            tables[relation.alias_or_name.lower()] = (
                catalog(relation) if isinstance(relation, exp.Table) else None
            )
        joined = joins[position].this.alias_or_name.lower()
        table = tables.get(joined)
        if table is None or not table.primary_key:
            return False

        def read(column: exp.Expr) -> tuple[str, str]:
            """The relation of *column*, and the kind of value it holds."""
            if not isinstance(column, exp.Column):
                return "", ""
            name = column.table.lower() or (owner and owner(column.name)) or ""
            keyed = tables.get(name)
            return name, keyed.kind(column.name.lower()) if keyed is not None else ""

        where = select.args.get("where")
        conditions = (
            joins[position].args.get("on"),
            where.this if where is not None else None,
        )
        fixed = set()
        for test in (c for condition in conditions for c in conjuncts(condition)):
            if not isinstance(test, exp.EQ):
                continue
            sides = (test.this.unnest(), test.expression.unnest())
            for own, against in (sides, sides[::-1]):
                (name, kind), (beside, its_kind) = read(own), read(against)
                same = common_kind({kind, its_kind})
                if same and beside and name == joined != beside:
                    fixed.add(own.name.lower())
        return set(table.primary_key) <= fixed

    def note_catalog(self, name: str | None) -> None:
        """Which database -- catalog, project -- the ontology's tables are in.

        A name that states another, ``legacy.main.order_items``, is of none
        of its tables; nor is one that states any, while none is known.
        """
        self._catalog = name.lower() if name else None

    def _declared_table(self, node: exp.Table, dialect: str = "") -> TableSchema | None:
        """The ontology's table *node* names, if it is not one of another schema.

        ``legacy.order_items`` is not the ``main.order_items`` the ontology
        describes, and has none of its keys for certain. A schema the ontology
        does not state is not held against a query that names one. Nor is
        ``legacy.main.order_items`` it, of another database
        (:meth:`note_catalog`).
        """
        if self._schema_cache is None:
            return None
        table = self._schema_cache.tables.get(node.name.lower())
        if table is None or not node.db:
            return table
        declared = table.schema_name.lower() if table.schema_declared else None
        # A schema of several parts, Dremio's folders, may be split over them.
        path = [part.name.lower() for part in node.parts[:-1]]
        if ".".join(path) == declared:
            return table
        if dialect == "duckdb" and path == [self._catalog] and declared == "main":
            return table  # shop.orders: the database's own main schema
        if len(path) > 1 and ".".join(path[:-1]) != self._catalog:
            return None
        return table if declared in (None, path[-1]) else None

    def _read_named_columns(
        self,
        join: exp.Join,
        join_info: dict[str, Any],
        visible: dict[str, str | None],
        compared: dict[str, list[str]],
    ) -> None:
        """What a join by USING or NATURAL compares, as an ON would state it.

        ``JOIN order_items i USING (order_id)`` compares each column it names
        with the column of that name of the one table before it that has one
        -- or, folded into one by an earlier USING, the table it is read
        from; NATURAL names every column the joined table shares with them
        (:func:`src.group_grain.folded`). Recorded as the ON's tables,
        compared pairs and column equalities, so the fan-trap rules judge
        the join like its ON spelling. A column no table before it has, or
        several do, or a joined CTE, states nothing.

        Args:
            join: The join.
            join_info: Its record, completed in place.
            visible: The names and aliases its condition can read
                (:meth:`_visible_references`).
            compared: Each column it compares -> the names or aliases of the
                relations whose column it is compared with.
        """
        node = join.this
        if not isinstance(node, exp.Table) or join_info.get("table_is_cte"):
            return
        joined = visible.get((node.alias or node.name).lower())
        if joined is None:
            return
        tables: list[str] = []
        comparisons = set()
        for name, readers in compared.items():
            for reader in readers:
                table = visible.get(reader)
                if table is None:
                    continue
                if table not in tables:
                    tables.append(table)
                comparisons.add(
                    frozenset({(table.lower(), name), (joined.lower(), name)})
                )
        if not comparisons:
            return
        join_info["named_columns"] = list(compared)
        join_info["on_tables"] = [*tables, joined]
        join_info["on_comparisons"] = frozenset(comparisons)
        join_info["compared_tables"] = [(table, joined) for table in tables]

    @staticmethod
    def _through_folds(
        join_info: dict[str, Any],
        compared: str,
        merged: Merged,
        visible: dict[str, str | None],
    ) -> None:
        """Tie a join to every table folded into a column its condition compares.

        A column a USING or NATURAL join folded into one holds the same value
        in each table folded into it, wherever that table has a row: after
        ``order_meta m JOIN orders o USING (order_id)``, ``ON i.order_id =
        order_id`` -- or ``= m.order_id`` -- compares the lines with the
        orders too, as ``USING (order_id)`` does (:meth:`_read_named_columns`).
        Each equality with the joined table's column is stated once more per
        other such table, which the join's tables and compared pairs gain.

        Args:
            join_info: The join's record, completed in place.
            compared: The key of its column equalities: ``on_comparisons``,
                or ``where_comparisons`` for a comma join.
            merged: The columns folded into one where its condition stands
                (:meth:`src.group_grain.Folds.read_at`).
            visible: The names and aliases its condition can read, resolved
                (:meth:`_visible_references`).
        """
        joined = join_info.get("table") or ""
        if not merged or not joined:
            return
        # (table, column) -> the tables, as named, folded into that column.
        holders: dict[tuple[str, str], list[str]] = {}
        for name, (members, _) in merged.items():
            tables = sorted(
                {t for m in members if (t := visible.get(m))}, key=str.lower
            )
            for table in tables:
                holders[(table.lower(), name)] = tables
        comparisons = set(join_info.get(compared) or ())
        added: list[str] = []
        for pair in list(comparisons):
            if len(pair) != 2:
                continue
            for side in pair:
                (other,) = pair - {side}
                if other[0] != joined.lower() or side not in holders:
                    continue
                for table in holders[side]:
                    if table.lower() in (side[0], other[0]):
                        continue
                    tied = frozenset({(table.lower(), side[1]), other})
                    comparisons.add(tied)
                    if table not in added:
                        added.append(table)
        if not added:
            return
        join_info[compared] = frozenset(comparisons)
        tables = join_info.setdefault("on_tables", [])
        pairs = join_info.setdefault("compared_tables", [])
        for table in added:
            if table not in tables:
                tables.append(table)
            if (table, joined) not in pairs:
                pairs.append((table, joined))

    def _known_columns(
        self, node: exp.Expr, cte_refs: set[int]
    ) -> frozenset[str] | None:
        """The lower-cased columns of *node*, a relation; None if not known.

        Known for a table of the schema, not for a CTE named like one.
        """
        if (
            self._schema_cache is None
            or not isinstance(node, exp.Table)
            or not node.name
            or self._is_cte_reference(node, cte_refs)
        ):
            return None
        schema = self._schema_cache.tables.get(node.name.lower())
        return frozenset(schema.columns) if schema is not None else None

    def _visible_references(
        self,
        select: exp.Select,
        position: int | None,
        cte_refs: set[int],
        dialect: str = "",
    ) -> dict[str, str | None]:
        """The names and aliases a join's ON condition can read, resolved.

        The ``FROM`` relation and the joins up to the one at *position*, the
        way SQL resolves them: in ``FROM orders o JOIN order_items i ON
        order_id = id JOIN users u ...`` the ``id`` is the order's, since
        users is joined later. A SEMI or ANTI join before it only tests for
        its table, whose columns are not read after it -- and whose alias
        may be taken again (``SEMI JOIN users x ... JOIN order_items x``) --
        but in ClickHouse (:func:`only_tests`). With *position* None, what
        ``WHERE`` and the outputs read: every relation but those. Each name reads a table of the schema, or None for a CTE or
        derived table -- rows the query makes, named like a table or not.
        Two readings of one name among them give neither.

        Args:
            select: The SELECT owning the joins.
            position: The join's index among them, or None for WHERE.
            cte_refs: The ids :meth:`_extract_ctes` collected for this query.
            dialect: The sqlglot dialect.
        """
        joins = select.args.get("joins") or []
        from_ = select.args.get("from_") or select.args.get("from")
        nodes = [from_.this] if from_ is not None else []
        last = len(joins) - 1 if position is None else position
        for index, join in enumerate(joins[: last + 1]):
            if only_tests(join, dialect) and (position is None or index < position):
                continue
            nodes.append(join.this)
        visible: dict[str, str | None] = {}
        for node in nodes:
            name = (node.alias_or_name or "").lower()
            if not name:
                continue
            read = (
                node.name
                if isinstance(node, exp.Table)
                and node.name
                and not self._is_cte_reference(node, cte_refs)
                else None
            )
            visible[name] = read if visible.get(name, read) == read else None
        return visible

    def _sole_owner(
        self,
        column: str,
        references: dict[str, str | None],
        dialect: str = "",
        merged: Merged | None = None,
    ) -> str | None:
        """The name or alias an unqualified *column* is read through.

        SQL reads ``order_id`` in ``JOIN order_items i ON order_id = o.id``
        as the column of the one table in scope that has it, and refuses the
        query if two have. The one table of the schema in scope declaring
        it, then; None when none or several do -- but in ClickHouse, which
        reads a name of two from the ``FROM`` relation (:data:`_FROM_FIRST`),
        and a column USING or NATURAL folded those two into, read from the
        one :func:`src.group_grain.folded` says -- in DuckDB though a later
        relation has one of that name (:data:`_USING_FIRST`). After a FULL
        join that column is a COALESCE of the tables folded in, equal to each
        where it has a row: the first stands in, and :meth:`_through_folds`
        ties the others. A CTE's or derived table's
        columns are not known here: one holding the column too makes the
        query ambiguous, so it fails before any count is wrong.

        Args:
            column: The column's name.
            references: The SELECT's names and aliases, resolved
                (:meth:`_visible_references`), the ``FROM`` relation's first.
            dialect: The sqlglot dialect.
            merged: The columns folded into one where it stands
                (:meth:`src.group_grain.Folds.read_at`).
        """
        if self._schema_cache is None:
            return None
        key = column.lower()
        owners = [
            name
            for name, table in references.items()
            if table is not None
            and (schema := self._schema_cache.tables.get(table.lower())) is not None
            and key in schema.columns
        ]
        if merged and key in merged:
            members, readers = merged[key]
            if dialect in _USING_FIRST or (owners and set(owners) <= members):
                # After a FULL join, a COALESCE of the tables folded in:
                # neither's alone, but equal to each where it has a row, so
                # the first stands in and _through_folds ties the others.
                return readers[0]
        if len(owners) > 1 and dialect in _FROM_FIRST:
            return owners[0] if owners[0] == next(iter(references)) else None
        return owners[0] if len(owners) == 1 else None

    @staticmethod
    def _compared_tables(
        condition: exp.Expr,
        select: exp.Select,
        references: dict[str, str | None],
        joined: exp.Expr | None,
        through: bool = False,
        owner: Callable[[str], str | None] | None = None,
        within: set[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Pairs of tables of the schema whose columns *condition* compares.

        Every test comparing two tables' columns pairs their rows, under AND
        or OR alike: ``r.building_id = b.id OR r.backup_building_id = b.id``
        pairs rooms with buildings both ways. A filter naming one table (``AND
        o.floor > 0``) pairs nothing, and a CTE's or a derived table's columns
        are no table's (:meth:`_visible_references`).

        Args:
            condition: An ON condition, or the WHERE a comma join is stated in.
            select: The SELECT owning it; tests in a subquery are the
                subquery's.
            references: This SELECT's names and aliases, resolved.
            joined: The table the join introduces.
            through: Only tests naming *joined*, as WHERE also holds others.
            owner: The name or alias an unqualified column is read through
                (:meth:`_sole_owner`); without it such a column names none.
            within: Only tests whose relations are all among these.

        Returns:
            Each pair once, ``(other table, joined table)`` when the joined
            table is in it.
        """
        key = ""
        if isinstance(joined, exp.Table):
            key = (joined.alias or joined.name).lower()
        joined_table = references.get(key) or ""
        pairs: list[tuple[str, str]] = []
        for test in condition.find_all(exp.Predicate):
            if test.find_ancestor(exp.Select) is not select:
                continue
            names: set[str] = set()
            for column in test.find_all(exp.Column):
                if column.find_ancestor(exp.Select) is not select:
                    continue
                if column.table:
                    names.add(column.table.lower())
                elif owner is not None and (name := owner(column.name)):
                    names.add(name)
            if through and key not in names:
                continue
            if within is not None and not names <= within:
                continue
            tables = {
                table.lower(): table
                for name in names
                if (table := references.get(name)) is not None
            }
            if len(tables) != 2:
                continue
            a, b = sorted(tables.values(), key=str.lower)
            pair = (b, a) if a.lower() == joined_table.lower() else (a, b)
            if pair not in pairs:
                pairs.append(pair)
        return pairs

    def _bridge_suggestion(
        self, measure: str, fanning: str, via: frozenset[str] | None = None
    ) -> str | None:
        """How to sum *measure* across *fanning*, when that is a bridge table.

        Grouped by the bridge's own key to the other side, each measured row
        counts once -- when the bridge's primary key is exactly that key and
        the one the query joins the measured table by (*via*, which the join
        must compare in full: :meth:`_pair_key`). The advice names the
        bridge's column, so it holds however the other side is joined. In
        every other case a pair may repeat -- (student_id, course_id,
        club_id), a join by mentor_id, an OR in the join -- and only
        aggregating first helps.
        """
        if self._schema_cache is None:
            return None
        bridge = self._schema_cache.tables.get(fanning.lower())
        if bridge is None or not bridge.bridge_between:
            return None
        others = [t for t in bridge.bridge_between if t.lower() != measure.lower()]
        candidates = others or list(bridge.bridge_between)
        names = (
            candidates[0]
            if len(candidates) == 1
            else f"{', '.join(candidates[:-1])} and {candidates[-1]}"
        )
        linked = (
            f"{bridge.name} links {measure} to {names} many to many, so each "
            f"{measure} row is repeated once per row it is linked to."
        )
        first = (
            f"aggregate {measure} before joining {bridge.name}, or "
            "COUNT(DISTINCT ...) its key"
        )
        for other in candidates:
            columns = self._pair_key(bridge, measure, other, via)
            if not columns:
                continue
            key = ", ".join(f"{bridge.name}.{column}" for column in columns)
            return (
                f"{linked} Grouped by its key to {other} (GROUP BY {key}), each "
                f"{measure} row counts once per {other}; for a total over "
                f"{measure}, {first}."
            )
        return (
            f"{linked} No grouping keeps each {measure} row once through this "
            f"join, so {first}."
        )

    def _pair_key(
        self,
        bridge: TableSchema,
        one: str,
        other: str,
        via: frozenset[str] | None,
    ) -> tuple[str, ...]:
        """*bridge*'s columns of its key to *other*, if they pair with *via*.

        *via* is the bridge's columns of the key the query joins *one* by.
        Together the two keys must be exactly the bridge's primary key: then a
        row of *one* and a value of the key to *other* match one bridge row at
        most. Empty when the join compares no key in full, or no key to
        *other* completes the pair (a key over more, or another key).
        """
        if self._schema_cache is None or not bridge.primary_keys or via is None:
            return ()
        keys = [
            (rel.to_table.lower(), [child for child, _ in rel.pairs])
            for rel in self._schema_cache.relationships.values()
            if rel.from_table.lower() == bridge.name.lower()
        ]
        if not any(
            to == one.lower() and {c.lower() for c in cols} == via for to, cols in keys
        ):
            return ()
        primary = {k.lower() for k in bridge.primary_keys}
        for to, columns in keys:
            lowered = {c.lower() for c in columns}
            if to == other.lower() and lowered != via and via | lowered == primary:
                return tuple(columns)
        return ()

    def _kept_once(
        self, select: exp.Select, cte_refs: set[int], dialect: str = ""
    ) -> set[str]:
        """Tables of *select* whose rows its GROUP BY keeps once per group.

        See :mod:`src.group_grain`: credits summed per student across a bridge
        to courses count each course once per student.
        """
        if self._schema_cache is None:
            return set()
        return kept_once(select, self._grain_catalog(cte_refs, dialect), dialect)

    def _one_row_per_group(
        self, select: exp.Select, cte_refs: set[int], dialect: str = ""
    ) -> set[str]:
        """Tables of *select* of which each group holds one row.

        See :func:`src.group_grain.one_row_per_group`.
        """
        if self._schema_cache is None:
            return set()
        return one_row_per_group(
            select, self._grain_catalog(cte_refs, dialect), dialect
        )

    def needs_wide_integers(self, connection: object = None) -> bool:
        """Whether *connection* has yet to say which columns are 128-bit integers.

        Args:
            connection: What identifies the connection; a list another one
                gave is no answer for it.
        """
        return self._wide_for != connection

    def note_wide_integers(
        self,
        columns: dict[tuple[str, str, str], str] | None,
        connection: object = None,
    ) -> None:
        """What *connection*'s database says its 128-bit integer columns are.

        A HUGEINT and a UHUGEINT compare as DOUBLE on DuckDB, which merges two
        keys, so a 128-bit integer proves no key -- and an ontology built
        before discovery kept their names calls both INTEGER. A column whose
        table and name are those of a 128-bit integer column in any schema of
        *columns* (by (schema, table, column), as ``wide_integer_columns()``
        returns them) proves no key, whatever the ontology calls it: which
        table a reference reads is DuckDB's to resolve. None when the database could not say: then no
        column the ontology calls INTEGER proves a key on DuckDB, and the
        question stays open for the next query -- unless this connection has
        answered already (a lookup that ran beside it), whose answer stands.

        Args:
            columns: The 128-bit integer columns, or None.
            connection: What identifies the connection they came from.
        """
        if columns is None:
            if self._wide_for != connection:
                self._wide_integers = None
            return
        self._wide_integers = {
            (schema.lower(), table.lower(), column.lower()): sql_type
            for (schema, table, column), sql_type in columns.items()
        }
        self._wide_for = connection

    def _table_keys(self, dialect: str) -> KeysOf:
        """The keys of a table reference, for :mod:`src.relation_rows`."""
        referenced: dict[str, set[frozenset[str]]] = {}
        naming: dict[str, set[str]] = {}
        for rel in (
            self._schema_cache.relationships.values() if self._schema_cache else ()
        ):
            many, one = rel.from_table.lower(), rel.to_table.lower()
            pairs = rel.pairs
            if rel.relationship_type == "one_to_many":
                many, one = one, many
                pairs = tuple((b, a) for a, b in pairs)
            referenced.setdefault(one, set()).add(
                frozenset(b.lower() for _, b in pairs)
            )
            naming.setdefault(many, set()).update(a.lower() for a, _ in pairs)

        narrow = self._narrow_integers(dialect)

        def keys_of(node: exp.Table) -> TableKeys | None:
            table = self._declared_table(node, dialect)
            if table is None:
                return None
            name = node.name.lower()
            primary = frozenset(k.lower() for k in table.primary_keys)
            unique = referenced.get(name, set()) | ({primary} if primary else set())
            return TableKeys(
                tuple(unique),
                primary | frozenset(naming.get(name, set())),
                kinds={n: _sized_kind(c, dialect) for n, c in table.columns.items()},
                small=frozenset(n for n in table.columns if n in narrow),
                present=primary,
            )

        return keys_of

    def _grain_catalog(
        self, cte_refs: set[int], dialect: str = ""
    ) -> Callable[[exp.Table], Keyed | None]:
        """Keys and columns of a table reference, for :mod:`src.group_grain`."""
        wide = self._wide_integers
        # (table, column) of every 128-bit integer column, in any schema:
        # which table a reference reads -- schema, catalog, search path --
        # is DuckDB's to resolve, so a column of that name anywhere counts.
        wide_names = {key[1:] for key in wide or {}}

        def kind(table: str, column: ColumnSchema) -> str:
            if dialect == "duckdb":
                if (table, column.name.lower()) in wide_names:
                    return ""
                # Unconfirmed: INTEGER may be how old reflection named a
                # HUGEINT or a UHUGEINT.
                if wide is None and column.sql_data_type.strip().upper() == "INTEGER":
                    return ""
            return _value_kind(column, dialect)

        def catalog(node: exp.Table) -> Keyed | None:
            if self._is_cte_reference(node, cte_refs):
                return None
            table = self._declared_table(node, dialect)
            if table is None:
                return None
            name = node.name.lower()
            width = self._star_width(table)
            # A name two columns share but for case fixes neither.
            twins = table.case_twins()
            return Keyed(
                tuple(k.lower() for k in table.primary_keys),
                tuple(table.columns),
                tuple(
                    "" if n in twins else kind(name, c)
                    for n, c in table.columns.items()
                ),
                width,
                (
                    None
                    if width is None
                    else tuple(
                        n for n, c in table.columns.items() if c.ordinal is not None
                    )
                ),
            )

        return catalog

    @staticmethod
    def _column_comparisons(
        condition: exp.Expr,
        alias_map: dict[str, str],
        owner: Callable[[str], str | None] | None = None,
    ) -> _Comparisons:
        """Column-to-column equalities a join condition states.

        ``IS NOT DISTINCT FROM`` too: it names the columns as ``=`` does.

        Only what is compared says which relationship a join uses: a filter
        such as ``c.code IS NOT NULL`` next to ``o.customer_id = c.id`` names
        the code column without joining on it. Equalities inside a subquery
        belong to that subquery.

        Args:
            condition: The ON condition.
            alias_map: The scope's alias -> table name map.
            owner: The name or alias an unqualified column is read through
                (:meth:`_sole_owner`); without it such a column compares
                nothing.

        Returns:
            Each equality as a pair of lower-cased (table, column).
        """
        scope = condition.find_ancestor(exp.Select)

        def qualifier(column: exp.Column) -> str:
            if column.table:
                return column.table
            return (owner(column.name) if owner is not None else None) or ""

        def column_ref(column: exp.Column) -> tuple[str, str]:
            name = qualifier(column)
            table = alias_map.get(name.lower(), name)
            return table.lower(), column.name.lower()

        def holds_for_every_row(eq: exp.Expr) -> bool:
            """Whether *eq* is a conjunct: reached through AND only.

            Under OR an equality holds for some matching rows, not all, so it
            does not say which key the join uses.
            """
            node = eq.parent
            while node is not None and node is not condition.parent:
                if not isinstance(node, (exp.And, exp.Paren)):
                    return False
                node = node.parent
            return True

        comparisons = set()
        for eq in condition.find_all(exp.EQ, exp.NullSafeEQ):
            if eq.find_ancestor(exp.Select) is not scope:
                continue
            if not holds_for_every_row(eq):
                continue
            # (c.id) is c.id: parentheses do not change what is compared.
            left, right = eq.this.unnest(), eq.expression.unnest()
            if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                continue
            if not (qualifier(left) and qualifier(right)):
                continue
            pair = frozenset({column_ref(left), column_ref(right)})
            comparisons.add(pair)
        return frozenset(comparisons)

    @staticmethod
    def _condition_tables(
        condition: exp.Expr,
        alias_map: dict[str, str],
        select: exp.Select | None = None,
        owner: Callable[[str], str | None] | None = None,
        references: dict[str, str | None] | None = None,
    ) -> list[str]:
        """Real table names a join condition refers to.

        An unqualified column names the table SQL reads it from: ``o.id =
        order_id`` after ``FROM order_items i`` ties the join to the lines,
        as ``i.order_id`` does -- read as no table's, it let the orders
        each line repeats go unjudged.

        Args:
            condition: An ON clause, or a WHERE predicate acting as one.
            alias_map: The owning scope's alias -> table name map.
            select: The SELECT owning it; a column of a subquery in it is
                the subquery's.
            owner: The name or alias an unqualified column is read through
                (:meth:`_sole_owner`); without it such a column names none.
            references: What each such name or alias reads
                (:meth:`_visible_references`).

        Returns:
            Distinct table names, in the order the condition names them.
        """
        tables: list[str] = []
        for column in condition.find_all(exp.Column):
            if not column.table:
                if (
                    owner is None
                    or references is None
                    or column.find_ancestor(exp.Select) is not select
                    or isinstance(column.this, exp.Star)
                ):
                    continue
                name = owner(column.name)
                found = references.get(name) if name else None
                if found is None:
                    continue
                resolved = found
            else:
                # Columns are qualified by alias far more often than by table
                # name, so resolve through the alias map.
                resolved = alias_map.get(column.table.lower(), column.table)
            if resolved not in tables:
                tables.append(resolved)
        return tables

    def _where_anchors(
        self,
        select: exp.Select,
        position: int,
        alias_map: dict[str, str],
        owner: Callable[[str], str | None] | None = None,
        references: dict[str, str | None] | None = None,
        catalog: Catalog | None = None,
        measured: bool = True,
    ) -> list[str]:
        """Tables the join at *position* is tied to by an equality in WHERE.

        The comma form's counterpart to reading anchors off an ON clause.

        Args:
            select: The SELECT owning the join and the WHERE.
            position: The join's index.
            alias_map: The scope's alias -> table name map.
            owner: The name or alias an unqualified column is read through
                (:meth:`_sole_owner`).
            references: What each such name or alias reads.
            catalog: The keys of the tables (:meth:`_where_ties`).
            measured: Whether the SELECT aggregates the joined table.

        Returns:
            Table names the join attaches to, including the joined table
            itself, matching what an ON clause would have yielded.
        """
        anchors: list[str] = []
        for eq in self._where_ties(select, position, owner, None, catalog, measured):
            for name in self._condition_tables(
                eq, alias_map, select, owner, references
            ):
                if name not in anchors:
                    anchors.append(name)
        return anchors

    def _duplication_sensitive_aggregates(self, select: exp.Select) -> list[Any]:
        """This SELECT's aggregates whose value repeated rows would change.

        MIN and MAX read the same answer off a duplicated set, and so does
        COUNT(DISTINCT ...). SUM, AVG and a plain COUNT do not. ``COUNT(*)``
        counts rows, so it belongs here even though it names no table -- across
        two fan-out joins it returns the product of the two children.

        Args:
            select: The SELECT to inspect.

        Returns:
            Aggregate expressions of this scope that duplication corrupts.
        """
        sensitive = (exp.Sum, exp.Avg, exp.Count)
        return [
            agg
            for agg in self._own_aggregates(select)
            if isinstance(agg, sensitive)
            # sqlglot models DISTINCT as a node wrapping the argument, not as a
            # flag on the call: COUNT(DISTINCT id) is Count(this=Distinct(...)).
            and not is_distinct(agg)
        ]

    @staticmethod
    def _value_columns(expr: exp.Expr | None) -> list[exp.Column]:
        """Columns that contribute to *expr*'s value, not to a condition in it.

        A conditional aggregate reads its measure from the branches, never from
        the test: in ``CASE WHEN a.flag THEN b.amount ELSE 0 END`` the value is
        ``b.amount`` and ``a.flag`` only decides whether it is taken. Treating
        both alike attributed the measure to the wrong table.

        Args:
            expr: Expression to walk, or None.

        Returns:
            The value-producing column references, in source order.
        """
        return value_columns(expr)

    @classmethod
    def _condition_comparisons(cls, agg: exp.Expr) -> list[exp.Column]:
        """Columns an aggregate only tests, rather than reads a value from.

        Includes a trailing ``FILTER (WHERE ...)``, which lives on the parent
        node and is the same construct as a CASE test written another way.

        Args:
            agg: The aggregate call.

        Returns:
            Its condition-only column references.
        """
        value_ids = {id(column) for column in cls._value_columns(agg)}
        columns = [c for c in agg.find_all(exp.Column) if id(c) not in value_ids]

        parent = agg.parent
        if isinstance(parent, exp.Filter):
            where = parent.args.get("expression")
            if isinstance(where, exp.Expression):
                columns += list(where.find_all(exp.Column))

        return columns

    def _counted_tables(
        self,
        select: exp.Select,
        alias_map: dict[str, str],
        first: str | None = None,
        merged: dict[str, list[str]] | None = None,
    ) -> set[str]:
        """Tables a constant-valued conditional aggregate counts rows by.

        ``SUM(CASE WHEN orders.total > 100 THEN 1 ELSE 0 END)`` is COUNT(*)
        over the rows where that holds. It has no measure column, so the
        measure rule cannot see it, yet a join that repeats orders repeats the
        count too -- three for a single qualifying order.

        What it *should* count is not decidable from the SQL. The same shape is
        a ubiquitous correct idiom in a star join: over ``orders JOIN users``,
        ``SUM(CASE WHEN users.segment = 'SMB' THEN 1 ELSE 0 END)`` counts
        orders, which is exactly right, and reads as an inflated count of users
        only if that is what you meant. Both are "count the fine-grained rows
        matching a coarse predicate", so callers get a warning rather than a
        block.

        Only conditions naming a single table qualify. One that also names the
        child counts at the child's grain, which no join corrupts, and an
        unconditional COUNT(*) names nothing at all.

        Args:
            select: The SELECT to inspect.
            alias_map: The alias -> table name map of what its outputs read.
            first: The table a name several declare is read from, if any
                (:meth:`_first_read`).
            merged: The tables a bare name of a column USING or NATURAL
                folded reads (:meth:`_merged_tables`).

        Returns:
            Lower-cased table names such counts are conditioned on.
        """
        counted: set[str] = set()

        for agg in self._duplication_sensitive_aggregates(select):
            if self._value_columns(agg):
                continue
            condition_tables: set[str] = set()
            for column in self._condition_comparisons(agg):
                if column.table:
                    resolved = alias_map.get(column.table.lower())
                    if resolved:
                        condition_tables.add(resolved.lower())
                    continue

                # Unqualified, exactly as the value side handles it: attribute
                # only when a single table in scope declares the name. Reading
                # qualified names alone missed the same risky query written
                # without the prefix.
                read = merged.get(column.name.lower()) if merged else None
                if read:
                    condition_tables.update(read)
                    continue
                owners = self._tables_declaring(column.name, alias_map, first)
                if len(owners) == 1:
                    condition_tables.add(owners[0])

            if len(condition_tables) == 1:
                counted.add(next(iter(condition_tables)))

        return counted

    def _measure_tables(
        self,
        select: exp.Select,
        alias_map: dict[str, str],
        first: str | None = None,
        merged: dict[str, list[str]] | None = None,
    ) -> set[str]:
        """Tables whose columns this SELECT aggregates in a duplication-sensitive way.

        A fan-out join only produces a wrong number when a measure is taken
        from the side it multiplies. ``SUM(sales.amount)`` over a join that
        repeats each sale is wrong; ``SUM(shipments.weight)`` over the same
        join is right, because the repeated rows *are* the shipments.

        Only aggregates that duplication changes are counted. MIN and MAX are
        indifferent to repeated rows, and so is COUNT(DISTINCT ...); SUM, AVG
        and a plain COUNT of a column are not. ``COUNT(*)`` names no table and
        so attributes to none -- counting joined rows is usually the intent.

        Within an aggregate, only the columns that produce its *value* count.
        A column tested in a condition contributes nothing to the total, so
        ``SUM(CASE WHEN orders.total > 100 THEN order_items.quantity ELSE 0
        END)`` measures order_items and merely filters on orders -- reading
        every column under the aggregate blamed orders and blocked a safe
        conditional aggregate, which is the shape the fan-trap guidance itself
        recommends.

        Args:
            select: The SELECT to inspect.
            alias_map: The alias -> table name map of what its outputs read.
            first: The table a name several declare is read from, if any
                (:meth:`_first_read`).
            merged: The tables a bare name of a column USING or NATURAL
                folded reads (:meth:`_merged_tables`): one table, or both
                after a FULL join.

        Returns:
            Lower-cased table names whose columns are summed or averaged.
        """
        tables: set[str] = set()

        for agg in self._duplication_sensitive_aggregates(select):
            for column in self._value_columns(agg):
                if column.table:
                    resolved = alias_map.get(column.table.lower())
                    if resolved:
                        tables.add(resolved.lower())
                    continue

                # Unqualified: attribute it only when exactly one table in
                # scope declares the name. Spreading an ambiguous name over
                # every candidate would blame tables the measure may not come
                # from, and a fan-trap finding blocks the query. A column
                # USING folded is no such name: SQL reads it from one table,
                # or from both after a FULL join.
                read = merged.get(column.name.lower()) if merged else None
                if read:
                    tables.update(read)
                    continue
                owners = self._tables_declaring(column.name, alias_map, first)
                if len(owners) == 1:
                    tables.add(owners[0])

        return tables

    def _distinct_measure_tables(
        self,
        select: exp.Select,
        alias_map: dict[str, str],
        cte_refs: set[int],
        dialect: str = "",
        merged: dict[str, list[str]] | None = None,
    ) -> set[str]:
        """Tables whose values a SUM or AVG of this SELECT adds up DISTINCT.

        ``SUM(DISTINCT o.total)`` reads the same answer however often a join
        repeats an order, which is why it gets written across one. But it
        drops equal values, not repeated rows: two orders of the same total
        count once. Left out are a table's key, whose values are its rows,
        and a table of which each group holds one row anyway, where the two
        agree (:func:`src.group_grain.one_row_per_group`). ``COUNT(DISTINCT
        ...)`` counts values, which is what it says, and a window adds up
        across the groups.

        Args:
            select: The SELECT to inspect.
            alias_map: The alias -> table name map of what its outputs read.
            cte_refs: ids of the table references that name a CTE.
            dialect: The sqlglot dialect.
            merged: The tables a bare name of a column USING or NATURAL
                folded reads (:meth:`_merged_tables`).

        Returns:
            Lower-cased table names.
        """
        if self._schema_cache is None:
            return set()
        tables = self._schema_cache.tables
        first = self._first_read(select, cte_refs, dialect)
        found: set[str] = set()
        for agg in self._own_aggregates(select):
            if not (
                isinstance(agg, (exp.Sum, exp.Avg))
                and is_distinct(agg)
                and agg.find_ancestor(exp.Window) is None
            ):
                continue
            for column in self._value_columns(agg.this):
                if column.table:
                    resolved = alias_map.get(column.table.lower())
                    owners = [resolved.lower()] if resolved else []
                else:
                    owners = (
                        merged.get(column.name.lower()) if merged else None
                    ) or self._tables_declaring(column.name, alias_map, first)
                if len(owners) != 1:
                    continue
                table = tables.get(owners[0])
                key = [k.lower() for k in table.primary_keys] if table else []
                if key != [column.name.lower()]:
                    found.add(owners[0])
        if found:
            found -= self._one_row_per_group(select, cte_refs, dialect)
        return found

    def _row_counted_table(self, select: exp.Select, cte_refs: set[int]) -> str | None:
        """The table a plain ``COUNT(*)`` of *select* is taken to count.

        Its FROM table, when that is a table of the schema and the SELECT
        counts its rows unconditionally -- ``COUNT(*)`` or ``COUNT(1)`` with
        no FILTER (a conditional count has its own rule). ``COUNT(*) OVER
        (...)`` counts no group; a grouped ``COUNT(*)`` that a window reads
        (``RANK() OVER (ORDER BY COUNT(*))``, ``SUM(COUNT(*)) OVER ()``)
        counts the group's rows all the same. None otherwise.
        """
        counts = False
        for agg in self._own_aggregates(select):
            if not isinstance(agg, exp.Count) or isinstance(agg.parent, exp.Filter):
                continue
            if isinstance(agg.parent, exp.Window) and agg.parent.this is agg:
                continue
            if isinstance(agg.this, (exp.Star, exp.Literal)):
                counts = True
        if not counts:
            return None
        from_ = select.args.get("from_") or select.args.get("from")
        node = from_.this if from_ is not None else None
        if not isinstance(node, exp.Table) or not node.name:
            return None
        if self._is_cte_reference(node, cte_refs):
            return None
        return node.name.lower()

    def _group_tables(
        self, select: exp.Select, alias_map: dict[str, str], dialect: str = ""
    ) -> set[str] | None:
        """Tables this SELECT's GROUP BY keys are taken from, lower-cased.

        A key may be a column, an output's position (``GROUP BY 1``) or an
        output's alias; an expression contributes the tables of its columns.
        Only a fan-trap sketch reads this, and one built on a guess shows the
        wrong shape, so anything not certain gives None: ``GROUP BY ALL``, a
        grouping set, a position behind a star (written out by a rewrite or
        not), a qualifier that names no table of the scope, or a bare column
        no single table declares.

        Args:
            select: The SELECT, which has a GROUP BY.
            alias_map: This scope's alias -> table name map.

        Returns:
            The tables, or None when they are not known for certain.
        """
        group = select.args.get("group")
        if group is None:
            return set()
        if group.args.get("all") or any(
            group.args.get(arg) for arg in ("rollup", "cube", "grouping_sets")
        ):
            return None
        outputs = {
            p.alias.lower(): p.this
            for p in select.expressions
            if isinstance(p, exp.Alias) and p.alias
        }
        tables: set[str] = set()
        for key in group.expressions:
            if isinstance(key, _GROUPING_SET_CONSTRUCTS) or unplaced(key):
                return None
            target = output_at(select.expressions, key, dialect)
            if target is None and isinstance(key, exp.Literal) and not key.is_string:
                return None
            # An output alias, unless a column of that name is in scope: the
            # column is what most dialects read then.
            if (
                target is None
                and isinstance(key, exp.Column)
                and not key.table
                and not self._tables_declaring(key.name, alias_map)
            ):
                target = outputs.get(key.name.lower())
            read = self._expression_tables(target or key, alias_map)
            if read is None:
                return None
            tables |= read
        return tables

    def _outer_tables(
        self,
        select: exp.Select,
        alias_map: dict[str, str],
        group_tables: set[str] | None,
        dialect: str = "",
    ) -> set[str] | None:
        """Tables this SELECT reads outside its FROM and WHERE, lower-cased.

        Its outputs -- every aggregate among them, ``MAX`` and ``COUNT(DISTINCT
        ...)`` too, which no fan-out corrupts and ``measure_tables`` therefore
        leaves out -- the grouping keys, ``HAVING``, ``ORDER BY``, ``QUALIFY``
        and the named windows of ``WINDOW``. A fan-trap sketch may move a table into an ``EXISTS``, or
        read it in one leg only, when nothing here needs it elsewhere.

        Args:
            select: The SELECT.
            alias_map: This scope's alias -> table name map.
            group_tables: Its grouping keys' tables (:meth:`_group_tables`).

        Returns:
            The tables, or None when they are not known for certain: unknown
            grouping, a star (``COUNT(*)`` counts the joined rows, whichever
            table they are of), or a column no single table of the scope
            declares -- a subquery's own columns among them.
        """
        if group_tables is None:
            return None
        tables = set(group_tables)
        nodes: list[exp.Expr] = list(select.expressions)
        nodes += [
            select.args[arg] for arg in ("having", "qualify") if select.args.get(arg)
        ]
        # WINDOW w AS (PARTITION BY ...): read wherever OVER w is.
        nodes += list(select.args.get("windows") or [])
        order = select.args.get("order")
        aliases = {
            p.alias.lower() for p in select.expressions if isinstance(p, exp.Alias)
        }
        for key in order.expressions if order is not None else ():
            target = key.this if isinstance(key, exp.Ordered) else key
            # A position or an output's alias reads what that output reads,
            # which is counted already.
            if output_at(select.expressions, target, dialect) is not None:
                continue
            if (
                isinstance(target, exp.Column)
                and not target.table
                and target.name.lower() in aliases
                and not self._tables_declaring(target.name, alias_map)
            ):
                continue
            nodes.append(target)
        for node in nodes:
            read = self._expression_tables(node, alias_map)
            if read is None:
                return None
            tables |= read
        return tables

    def _expression_tables(
        self, node: exp.Expr, alias_map: dict[str, str]
    ) -> set[str] | None:
        """Tables whose columns *node* reads, lower-cased; None if not certain.

        Not certain: a star other than ``t.*``, a qualifier that names no
        table of the scope, or a bare column no single table declares.
        """
        if any(
            not isinstance(star.parent, exp.Column) for star in node.find_all(exp.Star)
        ):
            return None
        tables: set[str] = set()
        for column in node.find_all(exp.Column):
            if column.table:
                resolved = alias_map.get(column.table.lower())
                if not resolved:
                    return None
                tables.add(resolved.lower())
                continue
            owners = self._tables_declaring(column.name, alias_map)
            if len(owners) != 1:
                return None
            tables.add(owners[0])
        return tables

    def _merged_tables(
        self, merged: Merged, alias_map: dict[str, str], dialect: str = ""
    ) -> dict[str, list[str]]:
        """The tables a bare name of a column USING or NATURAL folded reads.

        ``COUNT(order_id)`` over ``orders o LEFT JOIN order_items i USING
        (order_id)`` counts the orders' ``order_id``, which the join repeats:
        a name two tables declare, but folded into one column, which SQL
        reads from the one :func:`src.group_grain.folded` says -- from both
        after a FULL join, their COALESCE. Left out is a name a table not
        folded into it declares too, which makes it ambiguous -- but in
        DuckDB (:data:`_USING_FIRST`).

        Args:
            merged: The columns folded into one after the SELECT's joins
                (:meth:`src.group_grain.Folds.read_at`).
            alias_map: The alias -> table name map of what its outputs read.
            dialect: The sqlglot dialect.

        Returns:
            Lower-cased column -> lower-cased table names.
        """
        found: dict[str, list[str]] = {}
        for name, (members, readers) in merged.items():
            folded_tables = {alias_map[m].lower() for m in members if m in alias_map}
            if dialect not in _USING_FIRST and not (
                set(self._tables_declaring(name, alias_map)) <= folded_tables
            ):
                continue
            tables = sorted({alias_map[r].lower() for r in readers if r in alias_map})
            if tables:
                found[name] = tables
        return found

    def _tables_declaring(
        self, column: str, alias_map: dict[str, str], first: str | None = None
    ) -> list[str]:
        """In-scope tables that declare *column*, lower-cased.

        Args:
            column: Unqualified column name.
            alias_map: This scope's alias -> table name map.
            first: The table a name several declare is read from, if the
                dialect reads it from one (:meth:`_first_read`).

        Returns:
            Distinct lower-cased table names owning the column.
        """
        if self._schema_cache is None:
            return []

        key = column.lower()
        owners = set()
        for table in alias_map.values():
            schema = self._schema_cache.tables.get(table.lower())
            if schema and key in schema.columns:
                owners.add(table.lower())
        if len(owners) > 1 and first in owners:
            return [first]
        return sorted(owners)

    def _first_read(
        self, select: exp.Select, cte_refs: set[int], dialect: str
    ) -> str | None:
        """The table *select* reads a name of two tables from, lower-cased.

        Its ``FROM`` table, in a dialect that reads the name from there
        (:data:`_FROM_FIRST`); None elsewhere, where such a name is refused.
        """
        from_ = select.args.get("from_") or select.args.get("from")
        node = from_.this if from_ is not None else None
        if (
            dialect in _FROM_FIRST
            and isinstance(node, exp.Table)
            and node.name
            and not self._is_cte_reference(node, cte_refs)
        ):
            return node.name.lower()
        return None

    def _resolve_qualifier(
        self,
        select: exp.Select | None,
        qualifier: str,
        at: exp.Expr | None = None,
        dialect: str = "",
    ) -> str | None:
        """Resolve a column's qualifier to the table it names.

        ``FROM sales s`` makes ``s.amount`` a reference to ``sales``. Rules
        that look the qualifier up in the ontology directly found nothing and
        said nothing, so ``SELECT s.bogus FROM sales s`` passed while the
        unaliased spelling was correctly rejected -- and aliased comparisons,
        which is most real SQL, were never type-checked at all.

        Enclosing scopes are searched too, since a correlated subquery may
        qualify with an outer alias. A CTE body ends the search: it cannot see
        the query that declares it.

        Args:
            select: The SELECT the reference appears in.
            qualifier: The alias or table name written before the dot.

        Returns:
            The real table name, or None if the qualifier names something the
            ontology cannot describe (a derived table, an unknown alias).
        """
        source = self._resolve_qualifier_table(select, qualifier, at, dialect)
        return source.name if source is not None and source.name else None

    @staticmethod
    def _hidden_relations(
        select: exp.Select, at: exp.Expr | None, dialect: str = ""
    ) -> list[exp.Expr]:
        """The relations of *select* a name standing at *at* cannot read.

        In a join's ``ON``, the joins after it; inside a joined relation itself
        (a LATERAL subquery, an UNNEST), that relation and the joins after it;
        inside the ``FROM`` relation, every join. A relation a SEMI or ANTI join
        tests for is read in that join's ``ON`` only: DuckDB lets a later join
        take its alias again (``SEMI JOIN users x ... JOIN order_items x``) and
        reads a name in ``WHERE`` past it -- ClickHouse reads it everywhere
        (:func:`only_tests`). Nothing, with *at* None or outside *select*'s
        clauses.
        """
        if at is None:
            return []
        joins = select.args.get("joins") or []
        from_ = select.args.get("from_") or select.args.get("from")
        position: int | None = None
        inside: int | None = None
        child, parent = at, at.parent
        while parent is not None and parent is not select:
            if isinstance(parent, exp.Join):
                index = next((i for i, j in enumerate(joins) if j is parent), None)
                if index is not None and child is parent.args.get("on"):
                    position = index
                elif index is not None and child is parent.this:
                    inside = index
            elif from_ is not None and parent is from_ and child is from_.this:
                return [join.this for join in joins]
            child, parent = parent, parent.parent
        if parent is None:
            return []
        if inside is not None:
            last, position = inside - 1, inside
        else:
            last = len(joins) - 1 if position is None else position
        hidden = []
        for index, join in enumerate(joins):
            tested = only_tests(join, dialect)
            if index > last or (tested and (position is None or index < position)):
                hidden.append(join.this)
        return hidden

    @staticmethod
    def _within(node: exp.Expr, relations: list[exp.Expr]) -> bool:
        """Whether *node* is one of *relations* or lies inside one."""
        current: exp.Expr | None = node
        while current is not None:
            if any(current is relation for relation in relations):
                return True
            current = current.parent
        return False

    def _resolve_qualifier_table(
        self,
        select: exp.Select | None,
        qualifier: str,
        at: exp.Expr | None = None,
        dialect: str = "",
        cache: dict[int, list[exp.Table]] | None = None,
    ) -> exp.Table | None:
        """The table node a column's qualifier names.

        The node rather than the name, because the two answer different
        questions: whether a reference is a CTE is a property of *that*
        reference, and a name alone cannot say -- the same name may be a WITH
        alias in one scope and a real table in another.

        Args:
            select: The SELECT the reference appears in.
            qualifier: The alias or table name written before the dot.
            at: Where the reference stands, so that only the relations it can
                read answer (:meth:`_hidden_relations`).
            dialect: The sqlglot dialect. Without it a table answers to its
                own name beside an alias, too, if no other relation has it.
            cache: The tables of each SELECT looked at so far. For a caller
                that asks for many columns: each walks the whole query else.

        Returns:
            The table node, or None when the qualifier names something else
            (a derived table, an unknown alias).
        """
        key = qualifier.lower()
        node = select
        here = at
        while node is not None:
            hidden = self._hidden_relations(node, here, dialect)
            if isinstance(at, exp.Column):
                same = self._relations_named(node, key, hidden)
                if len(same) > 1:
                    # In the ON of a SEMI join of a name used before: the one
                    # that has the column, as DuckDB reads it.
                    return next(
                        (
                            table
                            for table in same
                            if isinstance(table, exp.Table)
                            and self._has_column(table, at)
                        ),
                        None,
                    )
            relations = [
                relation
                for relation in self._relations_of(node)
                if not (hidden and self._within(relation, hidden))
            ]
            # An alias first, of a table or a derived one, wherever it stands:
            # users is orders in FROM users u JOIN orders users.
            for relation in relations:
                name = self._name_of(relation)
                if name is not None and name.name.lower() == key:
                    if isinstance(relation, exp.Table) and relation.name:
                        return relation
                    return None
            # It hides the name of its table, but on ClickHouse.
            if not dialect or dialect in _READ_HIDDEN_NAMES:
                for relation in relations:
                    if isinstance(relation, exp.Table) and relation.name.lower() == key:
                        return relation
            # A table that stands elsewhere.
            for table in self._tables_of(node, cache):
                if key == table.alias_or_name.lower() and not (
                    hidden and self._within(table, hidden)
                ):
                    return table
            here = node
            node = self._enclosing_select(node)
        return None

    @staticmethod
    def _tables_of(
        select: exp.Select, cache: dict[int, list[exp.Table]] | None
    ) -> Iterable[exp.Table]:
        """The named tables of *select* itself, none of a SELECT inside it.

        With a *cache* the query is walked once for all who ask; without one,
        only as far as the caller reads.
        """
        if cache is not None and id(select) in cache:
            return cache[id(select)]
        tables = (
            table
            for table in select.find_all(exp.Table)
            if table.name and table.find_ancestor(exp.Select) is select
        )
        if cache is None:
            return tables
        cache[id(select)] = list(tables)
        return cache[id(select)]

    def _relations_named(
        self, select: exp.Select, name: str, hidden: list[exp.Expr]
    ) -> list[exp.Expr]:
        """The relations *select* reads as *name*, but for the *hidden* ones."""
        return [
            relation
            for relation in self._relations_of(select)
            if (relation.alias_or_name or "").lower() == name
            and not any(relation is other for other in hidden)
        ]

    def _has_column(self, named: exp.Table, column: exp.Column) -> bool:
        """Whether *named* is a table known to have *column*."""
        if self._schema_cache is None:
            return False
        table = self._schema_cache.tables.get(named.name.lower())
        return table is not None and column.name.lower() in table.columns

    def _build_alias_map(
        self, select: exp.Expr, hidden: list[exp.Expr] | None = None
    ) -> dict[str, str]:
        """Map one SELECT's table aliases (and bare names) to real table names.

        Tables belonging to a nested subquery are excluded: their aliases live
        in that subquery's scope and would otherwise shadow same-named ones
        here.

        Args:
            select: The SELECT whose scope to map.
            hidden: Relations of it to leave out: those a SEMI or ANTI join
                only tests for, which its outputs and ``WHERE`` cannot read
                (:func:`only_tests`).

        Returns:
            Lower-cased alias -> table name. Bare names map to themselves so
            callers can look up unaliased references the same way.
        """
        alias_map: dict[str, str] = {}
        own_names: dict[str, str] = {}
        for table in select.find_all(exp.Table):
            if not table.name:
                continue
            if table.find_ancestor(exp.Select) is not select:
                continue
            if hidden and self._within(table, hidden):
                continue
            alias_map[table.alias_or_name.lower()] = table.name
            own_names[table.name.lower()] = table.name
        # A name another relation goes by is not that of the table it hides.
        if isinstance(select, exp.Select):
            for name in self._relation_names(select, set()):
                own_names.pop(name.name.lower(), None)
        return {**own_names, **alias_map}

    def _extract_aggregations(self, parsed: exp.Expr, result: OBQCResult) -> None:
        """Detect aggregate functions and GROUP BY."""
        # Check for aggregate functions
        agg_types = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
        result.has_aggregation = any(parsed.find_all(*agg_types))

        # Check for GROUP BY
        for select in parsed.find_all(exp.Select):
            if select.args.get("group"):
                result.has_group_by = True
                break

    def _validate_tables(self, result: OBQCResult, dialect: str) -> None:
        """Rule: Check all referenced tables exist in ontology."""
        if self._schema_cache is None:
            return

        # CTE references are already excluded: a WITH alias is defined by the
        # query, not by the ontology.
        for table_name in result.checked_tables:
            # Catalog metadata is not described by the ontology and never will
            # be; demanding it appear there blocks catalog queries outright.
            if table_name in result.catalog_tables:
                continue
            # A view is a real object the ontology deliberately omits, for the
            # same reason: requiring it there would block every view query.
            if table_name.lower() in self._known_views:
                continue
            if table_name.lower() not in self._schema_cache.tables:
                close = self._table_matches(table_name, dialect)
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.TABLE_NOT_FOUND,
                        severity=OBQCSeverity.ERROR,
                        message=f"Table '{table_name}' not found in ontology",
                        location="FROM/JOIN clause",
                        suggestion=did_you_mean(close)
                        or listing(
                            "tables",
                            (
                                sql_name(t.name, dialect)
                                for t in self._schema_cache.tables.values()
                            ),
                        ),
                        related_entities=[table_name],
                        did_you_mean=[m.name for m in close],
                    )
                )

    def _validate_qualifiers(self, result: OBQCResult) -> None:
        """Rule: a column's qualifier names a table or alias the query can see."""
        if self._schema_cache is None:
            return
        for stray in result.stray_qualifiers:
            written, qualifier, column, having, aliases, tested = stray
            in_schema = qualifier.lower() in self._schema_cache.tables
            why = ""
            if aliases:
                why = f": {qualifier} is read as {' and '.join(aliases)} here"
            elif tested:
                why = (
                    f": a SEMI or ANTI JOIN only tests for {qualifier}, and "
                    "returns none of its columns"
                )
            elif in_schema:
                why = (
                    f": {qualifier} is a table of the schema, but not "
                    "in this SELECT's FROM or joins"
                )
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.TABLE_NOT_FOUND,
                    severity=OBQCSeverity.ERROR,
                    message=(
                        f"'{qualifier}' in '{written}' names no table or alias "
                        f"this part of the query reads{why}"
                    ),
                    location="Column reference",
                    suggestion=(
                        did_you_mean([Match(name) for name in having])
                        if having
                        else (
                            f"Join {qualifier}, or qualify {column} by a table "
                            "of the FROM"
                            if in_schema and not aliases
                            else f"Qualify {column} by a table of the FROM"
                        )
                    ),
                    related_entities=[written],
                    did_you_mean=list(having),
                )
            )

    def _validate_columns(self, result: OBQCResult, dialect: str) -> None:
        """Rule: Check all referenced columns exist in their respective tables."""
        if self._schema_cache is None:
            return

        for col_ref, scope, written in result.column_scopes:
            if "." in col_ref:
                parts = col_ref.split(".", 1)
                table_name, col_name = parts[0], parts[1]
                table_key = table_name.lower()
                col_key = col_name.lower()

                # A view's columns come from its definition, not the ontology.
                # When they were derivable, check against them; when they were
                # not, checking anything would invent errors.
                if table_key in self._known_views:
                    view_columns = self._known_views[table_key]
                    if view_columns and col_key not in view_columns:
                        close = self._column_matches(
                            col_name, table_key, written, dialect
                        )
                        result.issues.append(
                            OBQCIssue(
                                issue_type=OBQCIssueType.COLUMN_NOT_FOUND,
                                severity=OBQCSeverity.ERROR,
                                message=(
                                    f"Column '{col_name}' not found in view "
                                    f"'{table_name}'"
                                ),
                                location="Column reference",
                                suggestion=did_you_mean(close)
                                or listing(
                                    "columns",
                                    written.listed
                                    or (
                                        sql_name(c, dialect, exact_case=False)
                                        for c in view_columns
                                    ),
                                ),
                                related_entities=[col_ref],
                                did_you_mean=[m.name for m in close],
                            )
                        )
                    continue

                # A qualifier naming a CTE was already dropped at extraction,
                # at the reference itself, so anything reaching here is a real
                # table.
                if table_key in self._schema_cache.tables:
                    table_schema = self._schema_cache.tables[table_key]
                    if col_key not in table_schema.columns:
                        close = self._column_matches(
                            col_name, table_key, written, dialect
                        )
                        result.issues.append(
                            OBQCIssue(
                                issue_type=OBQCIssueType.COLUMN_NOT_FOUND,
                                severity=OBQCSeverity.ERROR,
                                message=f"Column '{col_name}' not found in table '{table_name}'",
                                location="Column reference",
                                suggestion=did_you_mean(close)
                                or listing(
                                    "columns",
                                    written.listed
                                    or (
                                        sql_name(c.name, dialect)
                                        for c in table_schema.columns.values()
                                    ),
                                ),
                                related_entities=[col_ref],
                                did_you_mean=[m.name for m in close],
                            )
                        )
            else:
                # Unqualified column - check for ambiguity
                col_key = col_ref.lower()

                # Innermost level that provides the name wins; SQL stops there,
                # so tables further out are not candidates and cannot make it
                # ambiguous.
                found_in_tables: list[str] = []

                for level in scope:
                    matches = [
                        table_name
                        for table_name, is_cte in level
                        if not is_cte
                        and self._table_provides_column(table_name.lower(), col_key)
                    ]
                    if matches:
                        found_in_tables = matches
                        break

                # Columns of a catalog table cannot be resolved -- the ontology
                # does not describe them. If the query touches one at all, an
                # unqualified name that matches no user table might still be
                # its column, so there is nothing to report. Only when every
                # table in the query is describable can a missing name be
                # called missing.
                # Unresolved names are judged against every level, since any of
                # them could legitimately have provided the name.
                # A CTE in scope is undescribable for the same reason: its
                # output columns are whatever its select list produced, so an
                # unqualified name that matches no ontology table may well be
                # one of them. Judged per reference: a name that is a CTE here
                # may be a real table in another scope.
                # A view whose columns could not be derived is undescribable in
                # exactly the sense this check means: an unqualified name that
                # matches no ontology table may well be one of its outputs.
                visible = [pair for level in scope for pair in level]
                describable_tables = [
                    name
                    for name, is_cte in visible
                    if not is_cte
                    and name not in result.catalog_tables
                    and not self._view_columns_unknown(name.lower())
                ]
                all_tables_describable = len(describable_tables) == len(visible)

                if (
                    len(found_in_tables) == 0
                    and len(describable_tables) > 0
                    and all_tables_describable
                ):
                    close = self._column_matches(col_ref, None, written, dialect)
                    result.issues.append(
                        OBQCIssue(
                            issue_type=OBQCIssueType.COLUMN_NOT_FOUND,
                            severity=OBQCSeverity.ERROR,
                            message=f"Column '{col_ref}' not found in any referenced table",
                            location="Column reference",
                            suggestion=did_you_mean(close)
                            or listing(
                                "columns",
                                (
                                    reference
                                    for _, reference, _ in self._written_columns(
                                        written.sources, dialect
                                    )
                                ),
                            ),
                            did_you_mean=[m.name for m in close],
                        )
                    )
                elif len(found_in_tables) > 1:
                    result.issues.append(
                        OBQCIssue(
                            issue_type=OBQCIssueType.AMBIGUOUS_COLUMN,
                            severity=OBQCSeverity.WARNING,
                            message=f"Column '{col_ref}' is ambiguous - exists in: {', '.join(found_in_tables)}",
                            location="Column reference",
                            suggestion="Qualify column with table name (e.g., table.column)",
                        )
                    )

    def _flag_cartesian_products(self, parsed: exp.Expr, result: OBQCResult) -> bool:
        """Report SELECTs that combine tables without any join condition.

        Judged per SELECT. Counting tables and joins across the whole query
        made every subquery look like a cross product: "SELECT id FROM users
        WHERE id IN (SELECT user_id FROM orders)" has two tables and no joins
        in total, so it was rejected outright even though each SELECT is
        perfectly ordinary.

        Args:
            parsed: Parsed query.
            result: Result to append issues to.

        Returns:
            True if a cross product was reported.
        """
        found = False

        for select in parsed.find_all(exp.Select):
            tables = [
                t
                for t in select.find_all(exp.Table)
                if t.name and t.find_ancestor(exp.Select) is select
            ]
            if len(tables) < 2:
                continue

            # Every table has to be tied to the rest, so this is a
            # connectivity question rather than a count of conditions. Asking
            # only whether *some* condition existed passed a scope that was
            # partly joined: "FROM orders o, users u, shipments s WHERE
            # o.user_id = u.id" leaves shipments a cross product, and one
            # qualified equality anywhere used to excuse the whole FROM.
            unjoined = self._unjoined_tables(select, tables)
            if not unjoined:
                continue

            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.MISSING_JOIN_CONDITION,
                    severity=OBQCSeverity.ERROR,
                    message=(
                        "Multiple tables without explicit JOIN (Cartesian product): "
                        f"{', '.join(unjoined)} not joined to the rest of the query"
                    ),
                    location="FROM clause",
                    suggestion="Add explicit JOIN ... ON conditions",
                )
            )
            found = True

        return found

    def _validate_measure_aggregation(
        self,
        parsed: exp.Expr,
        result: OBQCResult,
        cte_refs: set[int],
        dialect: str,
    ) -> None:
        """Rule: SUM only what is meaningful to sum.

        Independent of joins, and that is the point: ``SUM(unit_price)``
        returns a number with no meaning even from a single table, and
        nothing in OBQC could see that before. Additivity is a property of
        the column, so a denormalized table holding measures beside
        attributes is judged correctly without any table-level role.

        Severity follows how the classification was reached, which the
        ontology records. A structural finding is certain -- summing a
        primary key or a text column is wrong by construction -- and blocks.
        A name-pattern finding is a heuristic and only warns: a pattern that
        misreads one schema's naming must not refuse to run its queries.

        Only SUM is judged. AVG, MIN and MAX of a unit price are perfectly
        ordinary, and COUNT does not read the value at all.

        Args:
            parsed: Parsed query.
            result: Result to append issues to.
        """
        if self._schema_cache is None:
            return

        for select in parsed.find_all(exp.Select):
            for agg in select.find_all(exp.Sum):
                if agg.find_ancestor(exp.Select) is not select:
                    continue

                for column in self._value_columns(agg):
                    schema = self._resolve_column_schema(
                        column, select, cte_refs, dialect
                    )
                    if schema is None or schema.measure_type is None:
                        continue
                    if schema.measure_type in ("additive", "semi_additive"):
                        continue

                    structural = schema.measure_basis == "structural"
                    label = f"{schema.table_name}.{schema.name}"
                    if schema.measure_type == "attribute":
                        headline = f"SUM({label}) sums a value that is not a measure"
                    else:
                        headline = (
                            f"SUM({label}) sums a non-additive measure; the "
                            "result has no meaning"
                        )

                    result.issues.append(
                        OBQCIssue(
                            issue_type=OBQCIssueType.INVALID_AGGREGATION,
                            severity=(
                                OBQCSeverity.ERROR
                                if structural
                                else OBQCSeverity.WARNING
                            ),
                            message=headline,
                            location="SELECT list",
                            suggestion=(
                                schema.measure_reason
                                or "Aggregate an additive measure instead."
                            )
                            + (
                                ""
                                if structural
                                else " Classified from the column name, so"
                                " override it if this schema means otherwise."
                            ),
                            related_entities=[label],
                        )
                    )

    def _resolve_column_schema(
        self,
        column: exp.Column,
        select: exp.Select,
        cte_refs: set[int],
        dialect: str,
    ) -> ColumnSchema | None:
        """Find the ontology schema for *column* as referenced in *select*.

        Args:
            column: The column reference.
            select: The SELECT providing its scope.

        Returns:
            The ColumnSchema, or None when it cannot be resolved unambiguously.
        """
        if self._schema_cache is None:
            return None

        col_key = (column.name or "").lower()
        if not col_key:
            return None

        qualifier = (column.table or "").lower()
        if qualifier:
            # Resolve the table *node*, not the name: whether a reference is
            # a CTE is a property of that reference. A WITH alias may shadow
            # a real table, and its columns are whatever its select list
            # produced -- not the ontology's, whatever the name matches.
            node = self._resolve_qualifier_table(select, qualifier, column, dialect)
            if node is None or self._is_cte_reference(node, cte_refs):
                return None
            table = self._schema_cache.tables.get((node.name or "").lower())
            return table.columns.get(col_key) if table else None

        # Unqualified. A CTE in scope can legitimately provide this name, and
        # nothing here can know its columns, so the whole scope is
        # unjudgeable rather than resolved against a same-named base table.
        scope_tables = [
            t
            for t in select.find_all(exp.Table)
            if t.name and t.find_ancestor(exp.Select) is select
        ]
        if any(self._is_cte_reference(t, cte_refs) for t in scope_tables):
            return None

        # Only resolvable when exactly one table in scope has the column. An
        # ambiguous name is left alone rather than attributed to a guess,
        # since the finding names the column it accuses.
        matches = [
            table.columns[col_key]
            for name in {(t.name or "").lower() for t in scope_tables}
            if (table := self._schema_cache.tables.get(name)) is not None
            and col_key in table.columns
        ]
        return matches[0] if len(matches) == 1 else None

    def _flag_view_joins(
        self, parsed: exp.Expr, result: OBQCResult, cte_refs: set[int]
    ) -> None:
        """Report SELECTs that join a view to anything else.

        A view is a single entity: it has already applied its own joins and
        grain, and the ontology describes none of that. So none of the
        machinery that makes a join checkable is available for one -- no
        primary key, no foreign keys, no declared cardinality, no place in the
        fan-trap topology. A join to a view is therefore unvalidatable, and an
        unvalidatable join between an aggregate view and a fact table is
        exactly the shape that silently multiplies rows.

        Blocking is the same judgement OBQC already makes for fan-traps:
        refuse the query rather than return numbers nobody can check. Query
        the view on its own, or join the base tables it derives from.

        Judged per SELECT, following the rule in _flag_cartesian_products: a
        view used in one scope must not condemn a join in another.

        Args:
            parsed: Parsed query.
            result: Result to append issues to.
        """
        if not self._known_views:
            return

        for select in parsed.find_all(exp.Select):
            tables = [
                t
                for t in select.find_all(exp.Table)
                if t.name
                and t.find_ancestor(exp.Select) is select
                and id(t) not in cte_refs
            ]
            if len(tables) < 2:
                continue

            views_used = sorted(
                {t.name for t in tables if t.name.lower() in self._known_views}
            )
            if not views_used:
                continue

            others = sorted(
                {t.name for t in tables if t.name.lower() not in self._known_views}
            )
            # A view joined only to other views is equally unvalidatable.
            joined_to = others or views_used[1:]

            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.VIEW_NOT_JOINABLE,
                    severity=OBQCSeverity.ERROR,
                    message=(
                        f"View '{views_used[0]}' cannot be joined: a view is a "
                        f"single entity whose joins and grain are already fixed, "
                        f"and the ontology does not describe them "
                        f"(joined with: {', '.join(joined_to)})"
                    ),
                    location="FROM clause",
                    suggestion=(
                        f"Query '{views_used[0]}' on its own, or join the base "
                        "tables it derives from so the join can be validated."
                    ),
                    related_entities=views_used,
                )
            )

    def _unjoined_tables(
        self, select: exp.Select, tables: list[exp.Table]
    ) -> list[str]:
        """FROM items of *select* that no condition ties to the others.

        The scope's tables are nodes and its join conditions are edges; a query
        is fully joined when they form one connected component. Anything left
        in a separate component is multiplied against the rest.

        Identity is the alias where there is one, so a self-join stays two
        nodes -- collapsing ``FROM orders a, orders b`` to a single "orders"
        would make an unconditioned self-join look connected to itself.

        Args:
            select: The SELECT whose FROM to judge.
            tables: Its own table references.

        Returns:
            Names of the tables in the smaller components, empty if the scope
            is fully joined.
        """
        parent: dict[str, str] = {}

        def find(node: str) -> str:
            parent.setdefault(node, node)
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        def union(a: str, b: str) -> None:
            root_a, root_b = find(a), find(b)
            if root_a != root_b:
                parent[root_a] = root_b

        # Node identity, and the display name to report it under.
        label = {(t.alias or t.name).lower(): t.name for t in tables}
        for key in label:
            find(key)

        def connect_where(where: exp.Expression | None) -> None:
            """Union the qualifiers of each cross-table comparison in WHERE."""
            if where is None:
                return
            for comp in where.find_all(*COMPARISON_TYPES):
                # A comparison inside a nested subquery is that scope's.
                if comp.find_ancestor(exp.Select) is not select:
                    continue
                left, right = comp.this, comp.expression
                if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                    continue
                if left.table and right.table:
                    union(left.table.lower(), right.table.lower())

        # The comma form writes its conditions in WHERE, where they join just
        # as effectively as an ON clause. Any comparison counts, not just
        # equality: "WHERE a.starts < b.ends" relates the two tables too.
        connect_where(select.args.get("where"))

        preceding: list[str] = []
        first = next(iter(label), None)
        if first is not None:
            preceding.append(first)

        for join in select.args.get("joins") or []:
            joined = join.this
            if not isinstance(joined, exp.Table):
                continue
            key = (joined.alias or joined.name).lower()
            find(key)

            on_clause = join.args.get("on")
            if on_clause is not None:
                # An explicit ON is a statement about *this* join, whatever
                # shape the predicate takes. Reading it as pairs of qualified
                # equalities rejected ordinary SQL: "JOIN shipments s ON s.cost
                # > o.total" is a theta join, and "JOIN orders ON users.id =
                # user_id" leaves one side unqualified -- both were reported as
                # Cartesian products and blocked.
                qualifiers = {
                    column.table.lower()
                    for column in on_clause.find_all(exp.Column)
                    if column.table
                }
                others = qualifiers - {key}
                if others:
                    for other in others:
                        union(key, other)
                else:
                    # The ON names nothing else to attach to (a constant
                    # predicate, or only this table's own columns). It is still
                    # an explicit join, so it joins to what came before it.
                    for earlier in preceding:
                        union(key, earlier)
            elif self._join_is_qualified(join):
                # USING and NATURAL name no qualifiers, so there is nothing to
                # read a pair off; they join this item to what came before it.
                for earlier in preceding:
                    union(key, earlier)
            preceding.append(key)

        components: dict[str, list[str]] = {}
        for key, name in label.items():
            components.setdefault(find(key), []).append(name)

        if len(components) < 2:
            return []

        # Report the odd ones out rather than the whole FROM: the largest
        # component is the query, the rest are what fell off it.
        largest = max(components.values(), key=len)
        return sorted(
            name
            for group in components.values()
            if group is not largest
            for name in group
        )

    @staticmethod
    def _join_is_qualified(join: exp.Join) -> bool:
        """Whether *join* states how the two sides line up.

        ON, USING and NATURAL are three spellings of the same thing. Only a
        join with none of them produces a cross product.

        Args:
            join: The JOIN to inspect.

        Returns:
            True if the join carries a condition.
        """
        return bool(
            join.args.get("on")
            or join.args.get("using")
            # sqlglot records NATURAL as the join *method*, not its kind.
            or (join.args.get("method") or "").upper() == "NATURAL"
        )

    def _where_joins_tables(self, select: exp.Select) -> bool:
        """Whether this SELECT's WHERE relates columns of two different tables.

        The pre-SQL-92 comma form writes its join conditions in WHERE, so a
        scope with no ON clause may still be fully joined.

        Qualified names are what make this decidable: two columns qualified by
        different aliases are a cross-table predicate. Unqualified names are
        ignored -- resolving them would take the full scope, and guessing wrong
        would either excuse a real cross product or block a valid query.

        Args:
            select: The SELECT whose WHERE clause to inspect.

        Returns:
            True if some comparison relates columns of two distinct tables.
        """
        where = select.args.get("where")
        if where is None:
            return False

        # The same operators the connectivity rule accepts, so a scope it
        # judges joined is never then asked for a missing ON clause.
        for eq in where.find_all(*COMPARISON_TYPES):
            # A comparison in a nested subquery belongs to that scope.
            if eq.find_ancestor(exp.Select) is not select:
                continue
            # (c.id) is c.id: parentheses do not change what is compared.
            left, right = eq.this.unnest(), eq.expression.unnest()
            if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                continue
            if left.table and right.table and left.table.lower() != right.table.lower():
                return True

        return False

    def _validate_joins(
        self, parsed: exp.Expr, result: OBQCResult, cte_refs: set[int]
    ) -> None:
        """Rule: Validate joins use declared FK relationships."""
        # Runs before the cross-product check returns: a view joined without
        # an ON condition is both, and the view finding is the one that
        # explains why no ON condition could have made it valid.
        self._flag_view_joins(parsed, result, cte_refs)

        if self._flag_cartesian_products(parsed, result):
            # A cross product is reported once per query; the per-join checks
            # below would restate it as a missing ON condition.
            return

        if len(result.parsed_tables) < 2:
            return  # No joins needed for single table

        for join_info in result.parsed_joins:
            join_table = join_info.get("table")
            on_condition = join_info.get("on_condition")

            if not on_condition:
                if join_info.get("has_condition"):
                    # USING / NATURAL / comma-form: joined, just not with an ON.
                    continue
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.MISSING_JOIN_CONDITION,
                        severity=OBQCSeverity.ERROR,
                        message=(
                            f"JOIN with '{join_info.get('label') or join_table}' "
                            "has no ON condition"
                        ),
                        location="JOIN clause",
                        suggestion="Add ON condition based on foreign key relationship",
                    )
                )
                continue

            # A CTE has no declared FK relationships -- it is not in the
            # ontology at all -- so the check below could only ever say "may
            # not match", on every join to a WITH alias.
            if join_info.get("table_is_cte"):
                continue

            # Check if join condition matches a declared relationship
            if not self._is_valid_join_condition(
                join_table, on_condition, result.parsed_tables
            ):
                suggested = self._get_suggested_join(join_table, result.parsed_tables)
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.INVALID_JOIN,
                        severity=OBQCSeverity.WARNING,
                        message="JOIN condition may not match declared FK relationship",
                        location=f"JOIN {join_table}",
                        suggestion=suggested
                        or "Verify join matches foreign key constraint",
                        related_entities=[join_table] if join_table else [],
                    )
                )

    def _validate_table_families(self, result: OBQCResult) -> None:
        """Rule: a join stays within one copy of a schema.

        A database may keep a schema several times under name prefixes, a
        migration's OLD_ and NEW_ tables (oba:tableFamily). OLD_ROOMS joined
        to NEW_BUILDING on building_id runs, and pairs old rooms with new
        buildings: ids renumbered in the migration match the wrong one. Warned
        when either table's family has its own copy of the other table
        (:meth:`FamilyIndex.crosses`). Two copies of one table joined
        (OLD_ROOMS with NEW_ROOMS) compare the copies on purpose and are left
        alone, and so are tables of two families neither of which has the
        other's table.
        """
        if self._schema_cache is None:
            return
        tables = self._schema_cache.tables
        families = FamilyIndex(
            (t.schema_name, t.name, t.family) for t in tables.values() if t.family
        )
        if not families:
            return
        reported: set[frozenset[str]] = set()
        for join_info in result.parsed_joins:
            # Pairs of the schema's tables only, each read in its own SELECT:
            # a CTE named OLD_ROOMS is none of them (_compared_tables).
            for left, right in join_info.get("compared_tables") or ():
                pair = frozenset((left.lower(), right.lower()))
                if len(pair) < 2 or pair in reported:
                    continue
                issue = self._cross_family_join(families, tables, left, right)
                if issue is not None:
                    reported.add(pair)
                    result.issues.append(issue)

    def _validate_personal_data(
        self, parsed: exp.Expr, result: OBQCResult, dialect: str = ""
    ) -> None:
        """Rule: say so when the result holds personal data (oba:personalData).

        Only what the query returns: a column followed from the output through
        derived tables, CTEs, set operations and stars back to its table
        (:func:`~src.result_lineage.result_columns`). One counted, compared or
        filtered on returns nothing of it. A warning, not a refusal: the
        question may need it, and the person asking may see it.
        """
        if self._schema_cache is None or not personal_data_enabled():
            return
        tables = self._schema_cache.tables
        tagged = self._schema_cache.personal_columns
        if not tagged:
            return

        def catalog(node: exp.Table) -> Known | None:
            table = tables.get(node.name.lower())
            if table is None:
                return None
            every = table.all_columns or list(table.columns.values())
            columns = [(table.name, c.name) for c in every]
            # The ontology's own order is no database's: only ordinals say
            # where SELECT * puts each column, and only where the ontology
            # says how many it returns (TableSchema.star_width). A column with
            # no place * leaves out; a name still reads it.
            if self._star_width(table) is None:
                return Known(tuple(columns), ordered=False)
            placed = sorted(
                (c for c in every if c.ordinal is not None),
                key=lambda column: column.ordinal or 0,
            )
            return Known(
                tuple((table.name, c.name) for c in placed),
                ordered=True,
                hidden=tuple((table.name, c.name) for c in every if c.ordinal is None),
            )

        try:
            returned = result_columns(parsed, catalog, dialect)
        except Exception as e:
            # A query sqlglot cannot scope: any tagged column it names, or all
            # of its tables' under a star.
            logger.debug(f"Result lineage unavailable, judged by names: {e}")
            named = {column.name.lower() for column in parsed.find_all(exp.Column)}
            star = any(True for _ in parsed.find_all(exp.Star))
            read = {table.name.lower() for table in parsed.find_all(exp.Table)}
            returned = {
                (table, column)
                for table, column in tagged
                if table.lower() in read and (star or column.lower() in named)
            }
        found = sorted(pair for pair in returned if pair in tagged)
        if not found:
            return
        listed = ", ".join(f"{t}.{c} ({tagged[(t, c)]})" for t, c in found)
        result.issues.append(
            OBQCIssue(
                issue_type=OBQCIssueType.PERSONAL_DATA,
                severity=OBQCSeverity.WARNING,
                message=f"The result includes personal data, by its column names: {listed}",
                location="SELECT",
                suggestion=(
                    "Return it only where the question needs it; "
                    "COUNT(DISTINCT ...) counts people without returning their data"
                ),
                related_entities=[f"{t}.{c}" for t, c in found],
            )
        )

    @staticmethod
    def _cross_family_join(
        families: FamilyIndex, tables: dict[str, TableSchema], left: str, right: str
    ) -> OBQCIssue | None:
        """The warning for joining *left* to *right*, if they are two copies' tables."""
        a = tables.get(left.lower())
        b = tables.get(right.lower())
        if a is None or b is None or a.schema_name.lower() != b.schema_name.lower():
            return None
        copies = families.own_copies(a.schema_name, a.name, b.name)
        if copies is None or not any(copies):
            return None
        own_b, own_a = copies
        instead = []
        if own_b is not None:
            instead.append(f"{a.name} with {own_b}")
        if own_a is not None:
            instead.append(f"{own_a} with {b.name}")
        family_a = families.family(a.schema_name, a.name)
        family_b = families.family(b.schema_name, b.name)
        return OBQCIssue(
            issue_type=OBQCIssueType.CROSS_FAMILY_JOIN,
            severity=OBQCSeverity.WARNING,
            message=(
                f"{a.name} (family {family_a}) is joined to {b.name} (family "
                f"{family_b}), a table of another copy of the schema: the join "
                "runs, but pairs rows of two datasets"
            ),
            location=f"JOIN {right}",
            suggestion=f"Join within one copy: {' or '.join(instead)}",
            related_entities=[a.name, b.name, *(t for t in (own_b, own_a) if t)],
        )

    def _is_valid_join_condition(
        self, join_table: str | None, on_condition: str, all_tables: list[str]
    ) -> bool:
        """Check if join condition matches a declared relationship."""
        if self._schema_cache is None or join_table is None:
            return True  # Can't validate without schema

        on_lower = on_condition.lower()
        join_table_lower = join_table.lower()

        for rel_info in self._schema_cache.relationships.values():
            # Relationship must involve the join table AND the condition must
            # reference both of its FK columns.
            # Every column of a composite key: joining on part of it matches
            # many rows.
            if (
                rel_info.from_table.lower() == join_table_lower
                or rel_info.to_table.lower() == join_table_lower
            ) and all(
                child.lower() in on_lower and parent.lower() in on_lower
                for child, parent in rel_info.pairs
            ):
                return True
        return False

    def _get_suggested_join(
        self, join_table: str | None, all_tables: list[str]
    ) -> str | None:
        """Get suggested join condition from ontology relationships."""
        if self._schema_cache is None or join_table is None:
            return None

        join_table_lower = join_table.lower()
        all_tables_lower = [t.lower() for t in all_tables]

        for rel_info in self._schema_cache.relationships.values():
            if (
                rel_info.from_table.lower() == join_table_lower
                and rel_info.to_table.lower() in all_tables_lower
            ):
                return f"Suggested: {rel_info.join_condition}"
            if (
                rel_info.to_table.lower() == join_table_lower
                and rel_info.from_table.lower() in all_tables_lower
            ):
                return f"Suggested: {rel_info.join_condition}"
        return None

    def _validate_type_compatibility(
        self, parsed: exp.Expr, result: OBQCResult, dialect: str
    ) -> None:
        """Rule: Check type compatibility in comparisons."""
        for comp in parsed.find_all(*COMPARISON_TYPES):
            left = comp.left
            right = comp.right

            # The scope is what makes an alias resolvable, so it travels with
            # the expression: "WHERE s.amount = c.name" is only checkable once
            # s and c are known to be sales and clients.
            scope = comp.find_ancestor(exp.Select)
            left_type = self._infer_type(left, scope, dialect)
            right_type = self._infer_type(right, scope, dialect)

            if (
                left_type
                and right_type
                and not self._types_compatible(left_type, right_type)
                and not self._is_date_literal_comparison(left, right, dialect)
            ):
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.TYPE_MISMATCH,
                        severity=OBQCSeverity.WARNING,
                        message=f"Type mismatch: {self._type_name(left_type)} vs {self._type_name(right_type)}",
                        location="WHERE/ON clause",
                        suggestion="Ensure compared values have compatible types",
                    )
                )

    def _validate_date_formats(
        self,
        parsed: exp.Expr,
        result: OBQCResult,
        cte_refs: set[int],
        dialect: str = "postgres",
        database: str | None = None,
    ) -> None:
        """Rule: dates compared with a column that stores them as text or numbers.

        Two ways such a comparison runs and silently returns the wrong rows:

        - The date is written another way than the column writes it:
          ``order_day = '2015-06-01'`` against ``'20150601'`` matches nothing.
          The suggestion is the value in the column's form, which matches
          stored values exactly (a claimed format reproduces them).
        - A range (``<``, ``>=``, ``BETWEEN``) on a column whose form does not
          sort as dates, ``%d.%m.%Y`` say: ``'01.06.2015'`` sorts after
          ``'31.05.2016'``. Rewriting the value cannot fix that, whatever form
          it is in, so the suggestion converts the column to a date.

        Reported as warnings, since the column's format was inferred from a
        sample.
        """
        from .date_formats import (
            as_datetime,
            example,
            padded,
            read,
            rewrite,
            sorts_chronologically,
            sql_moment,
            to_date_sql,
            whole_number,
        )

        ranges = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)

        def pairs(node: exp.Expr) -> list[tuple[exp.Expr, exp.Expr]]:
            if isinstance(node, exp.Between):
                low, high = node.args.get("low"), node.args.get("high")
                return [(node.this, bound) for bound in (low, high) if bound]
            if isinstance(node, exp.In):
                return [(node.this, item) for item in node.expressions]
            left, right = node.args.get("this"), node.args.get("expression")
            return [(left, right), (right, left)] if left and right else []

        seen: set[str] = set()
        # Once for a column, not once for each value of its IN.
        schemas: dict[int, ColumnSchema | None] = {}
        for node in parsed.find_all(*COMPARISON_TYPES, exp.Between, exp.In):
            for column, literal in pairs(node):
                if not isinstance(column, exp.Column) or not isinstance(
                    literal, exp.Literal
                ):
                    continue
                select = column.find_ancestor(exp.Select)
                if select is None:
                    continue
                if id(column) not in schemas:
                    schemas[id(column)] = self._resolve_column_schema(
                        column, select, cte_refs, dialect
                    )
                schema = schemas[id(column)]
                fmt = schema.date_format if schema else None
                if schema is None or not fmt:
                    continue
                numeric = bool(
                    re.search(r"int|number|numeric|decimal", schema.sql_data_type, re.I)
                )
                value = literal.this
                # A number keeps no leading zeros and may carry a zero
                # fraction: 10101.00 against %y%m%d is 010101, 2001-01-01, as
                # the column's conversion reads it.
                number = whole_number(value) if numeric or literal.is_number else None
                # The column's own reading first, padded and then as written:
                # '01/02/2015' is ambiguous in general, but not in a column
                # written %d/%m/%Y.
                moment = read(fmt, padded(number, fmt)) if number else None
                if moment is None:
                    moment = read(fmt, value)
                in_form = moment is not None
                if moment is None:
                    # Any other reading: 20240101 against %Y%m%d%H%M%S is no
                    # timestamp padded with zeros, but the day 2024-01-01.
                    moment = as_datetime(number or value)
                if not (in_form or moment or TEMPORAL_LITERAL.match(value)):
                    continue  # not a date at all: not this rule's business
                kind = "numbers" if numeric else "text"
                name = f"{schema.table_name}.{schema.name}"
                written_like = f"'{example(fmt)}' ({fmt})"
                if isinstance(node, ranges) and not sorts_chronologically(fmt):
                    converted = to_date_sql(column, fmt, dialect, numeric, database)
                    message = (
                        f"{name} stores dates written like {written_like}, which "
                        f"do not sort in date order as {kind}, so a range "
                        "comparison on it silently returns the wrong rows."
                    )
                    # The bound keeps its time of day: noon is not midnight.
                    bound = sql_moment(moment) if moment else "a DATE value"
                    suggestion = (
                        f"Compare dates: convert the column, {converted}, and "
                        f"compare it with {bound}"
                        if converted
                        else f"Compare dates: convert the column to a date with "
                        f"its format ({fmt}) and compare it with {bound}"
                    )
                elif not in_form:
                    rewritten = rewrite(fmt, number or value)
                    message = (
                        f"{name} stores dates written like {written_like}, so "
                        f"{literal.sql()} never matches it as a date: the "
                        f"comparison runs but compares {kind} and can silently "
                        "return the wrong rows."
                    )
                    if rewritten is None:
                        suggestion = f"Write dates in that form, like '{example(fmt)}'"
                    else:
                        # A number is written without the leading zeros.
                        written = (
                            str(int(rewritten))
                            if numeric and rewritten.isdigit()
                            else f"'{rewritten}'"
                        )
                        suggestion = f"Write the value as {written}"
                else:
                    continue
                if message in seen:
                    continue
                seen.add(message)
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.DATE_FORMAT_MISMATCH,
                        severity=OBQCSeverity.WARNING,
                        message=message,
                        location="WHERE/ON clause",
                        suggestion=suggestion,
                    )
                )

    def _is_date_literal_comparison(
        self, left: exp.Expr, right: exp.Expr, dialect: str
    ) -> bool:
        """Whether this is a temporal value written the only way SQL allows.

        No dialect in common use has a date literal syntax, so a date is
        written as a string and converted: ``order_date >= '2024-01-01'`` is
        idiomatic, not a mismatch.

        Decided from the pair, not from the literal alone. Typing every
        ISO-looking string as temporal fixed date columns but broke string
        ones -- ``email = '2024-01-01'`` is a perfectly ordinary string
        comparison, and was reported as "string vs dateTime".

        Args:
            left: Left operand of the comparison.
            right: Right operand.

        Returns:
            True if one side is a temporal column and the other a string
            literal holding a date or timestamp.
        """
        for column, literal in ((left, right), (right, left)):
            if not isinstance(literal, exp.Literal) or not literal.is_string:
                continue
            if not TEMPORAL_LITERAL.match(literal.this):
                continue
            xsd = self._infer_type(column, column.find_ancestor(exp.Select), dialect)
            if xsd and self._type_name(xsd).lower() in TEMPORAL_XSD_TYPES:
                return True
        return False

    def _infer_type(
        self, expr: exp.Expr, scope: exp.Select | None = None, dialect: str = ""
    ) -> str | None:
        """Infer the XSD type of an expression from ontology.

        Args:
            expr: The expression to type.
            scope: SELECT the expression sits in, used to resolve a column's
                table alias. Without it, only unaliased references type.

        Returns:
            The XSD type URI as a string, or None if it cannot be determined.
        """
        if self._schema_cache is None:
            return None

        if isinstance(expr, exp.Column):
            table = expr.table
            column = expr.name

            if table:
                named = self._resolve_qualifier(scope, table, expr, dialect)
                if (
                    named is None
                    and scope is not None
                    and self._names_derived(scope, table.lower(), expr, dialect)
                ):
                    return None  # Not the table that it is named after.
                table = named or table
                table_key = table.lower()
                col_key = column.lower()
                if table_key in self._schema_cache.tables:
                    cols = self._schema_cache.tables[table_key].columns
                    if col_key in cols:
                        xsd = cols[col_key].xsd_type
                        return str(xsd) if xsd else None
            else:
                # Search all referenced tables for this column
                for table_schema in self._schema_cache.tables.values():
                    if column.lower() in table_schema.columns:
                        xsd = table_schema.columns[column.lower()].xsd_type
                        return str(xsd) if xsd else None

        elif isinstance(expr, exp.Literal):
            if expr.is_int:
                return str(XSD.integer)
            elif expr.is_number:
                return str(XSD.decimal)
            elif expr.is_string:
                return str(XSD.string)

        return None

    def _type_name(self, xsd_uri: str) -> str:
        """Extract readable type name from XSD URI."""
        if "#" in xsd_uri:
            return xsd_uri.split("#")[-1]
        return xsd_uri.split("/")[-1]

    def _types_compatible(self, type1: str, type2: str) -> bool:
        """Check if two XSD types are compatible for comparison."""

        def get_type_category(xsd_uri: str) -> str:
            uri_lower = xsd_uri.lower()
            if any(
                t in uri_lower
                for t in ["integer", "decimal", "float", "double", "byte"]
            ):
                return "numeric"
            elif "string" in uri_lower:
                return "string"
            elif any(t in uri_lower for t in ["date", "time", "datetime"]):
                return "temporal"
            elif "boolean" in uri_lower:
                return "boolean"
            return "unknown"

        cat1 = get_type_category(type1)
        cat2 = get_type_category(type2)

        # Same category or unknown are compatible
        return cat1 == cat2 or cat1 == "unknown" or cat2 == "unknown"

    def _own_aggregates(self, select: exp.Select) -> list[Any]:
        """Aggregate calls belonging to this SELECT's own scope.

        Args:
            select: The SELECT to inspect.

        Returns:
            Aggregate expressions whose nearest enclosing SELECT is *select*.
        """
        agg_types = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
        return [
            agg
            for agg in select.find_all(*agg_types)
            if agg.find_ancestor(exp.Select) is select
        ]

    def _grouping_aggregates(self, select: exp.Select) -> list[Any]:
        """This SELECT's aggregates that collapse rows into groups.

        A windowed aggregate does not: ``SUM(total) OVER (PARTITION BY region)``
        computes a value per row and leaves the row count alone, so it imposes
        no GROUP BY at all. Counting it as one made every other selected column
        look ungrouped, and rejected valid window queries outright.

        Args:
            select: The SELECT to inspect.

        Returns:
            Aggregate expressions of this scope that are not windowed.
        """
        return [
            agg
            for agg in self._own_aggregates(select)
            if agg.find_ancestor(exp.Window) is None
        ]

    def _select_aggregates(self, select: exp.Select) -> bool:
        """Whether this SELECT itself applies an aggregate function.

        Aggregates inside a nested subquery belong to that subquery, not here.
        Windowed aggregates count: they read the joined rows, so duplicated
        rows corrupt them exactly as they corrupt a grouped total.

        Args:
            select: The SELECT to inspect.

        Returns:
            True if an aggregate call sits in this SELECT's own scope.
        """
        return bool(self._own_aggregates(select))

    @staticmethod
    def _group_by_keys(group: exp.Group) -> list[exp.Expression]:
        """Every grouping key of a GROUP BY, including grouping-set constructs.

        A column named anywhere in a grouping set is a legal non-aggregated
        selection: super-aggregate rows null it out rather than making it
        ambiguous, which is what the rule is guarding against. Reading the
        construct as one opaque expression instead saw ``GROUP BY
        ROLLUP(country, client)`` as grouping by nothing at all and reported
        both selected columns as missing from the GROUP BY -- an error, which
        blocked every rollup query.

        Where sqlglot puts those members has moved: through 30.18 they hung off
        separate ``rollup``, ``cube`` and ``grouping_sets`` args, and from 30.19
        they are ``Rollup`` / ``Cube`` / ``GroupingSets`` nodes inside
        ``Group.expressions``. Both are read, because the project's floor is far
        below either.

        Args:
            group: The GROUP BY node.

        Returns:
            The grouping keys, with grouping-set nesting flattened away.
        """
        keys: list[exp.Expression] = []

        # A grouping set nests its members in Paren/Tuple wrappers, and "()"
        # (the grand total) simply contributes none.
        for expression in group.expressions:
            if isinstance(expression, _GROUPING_SET_CONSTRUCTS):
                keys.extend(expression.find_all(exp.Column))
            else:
                keys.append(expression)

        for arg in ("rollup", "cube", "grouping_sets"):
            for construct in group.args.get(arg) or []:
                keys.extend(construct.find_all(exp.Column))

        return keys

    def _validate_aggregation_context(
        self, parsed: exp.Expr, result: OBQCResult, dialect: str = ""
    ) -> None:
        """Rule: Validate GROUP BY completeness for aggregation queries."""
        if not result.has_aggregation:
            return

        for select in parsed.find_all(exp.Select):
            # Aggregation is a property of one SELECT. The query-wide flag above
            # is true if an aggregate appears anywhere, so a subquery's SUM used
            # to make the outer SELECT look like it aggregates -- and every
            # plain column in it was reported as missing from a GROUP BY that
            # the query never needed.
            #
            # Windowed aggregates are excluded: they group nothing, so they
            # cannot be what makes a column need grouping.
            if not self._grouping_aggregates(select):
                continue

            expressions = select.args.get("expressions", [])

            # GROUP BY ALL (DuckDB, Snowflake, Databricks, BigQuery, ClickHouse)
            # groups by every output outside an aggregate: none is ungrouped.
            # Only bare: in older sqlglot a ROLLUP, CUBE or GROUPING SETS sat in
            # an argument of its own beside "all", which then means the SQL
            # set quantifier (GROUP BY ALL ROLLUP(x)), not every output.
            group = select.args.get("group")
            if (
                group is not None
                and group.args.get("all")
                and not group.expressions
                and not any(
                    group.args.get(k) for k in ("rollup", "cube", "grouping_sets")
                )
            ):
                continue

            # Aliases declared by this select, mapped to the column they stand
            # for. GROUP BY may name either, and the two must be treated as the
            # same key: "SELECT user_id AS uid ... GROUP BY uid" groups by
            # user_id, but comparing the alias against the source column name
            # reported user_id as not grouped.
            alias_to_column: dict[str, str] = {}
            for projection in expressions:
                if (
                    isinstance(projection, exp.Alias)
                    and projection.alias
                    and isinstance(projection.this, exp.Column)
                ):
                    source = projection.this
                    qualified = source.name.lower()
                    if source.table:
                        qualified = f"{source.table.lower()}.{qualified}"
                    alias_to_column[projection.alias.lower()] = qualified

            # Get GROUP BY columns
            group_by_cols: set[str] = set()
            if select.args.get("group"):
                for group_expr in self._group_by_keys(select.args["group"]):
                    group_expr = self._grouped_output(group_expr, expressions, dialect)
                    if isinstance(group_expr, exp.Column):
                        gb_col_name = group_expr.name.lower()
                        if group_expr.table:
                            gb_col_name = f"{group_expr.table.lower()}.{gb_col_name}"
                        group_by_cols.add(gb_col_name)

                        # Record the underlying column too, so grouping by an
                        # alias satisfies the check on its source column.
                        #
                        # Only when the name is not itself a real column: a name
                        # that is both an input column and an output alias
                        # resolves to the input column, so "SELECT total AS
                        # user_id ... GROUP BY user_id" groups by orders.user_id
                        # and leaves total ungrouped. Verified against DuckDB,
                        # which rejects exactly that query, and documented for
                        # PostgreSQL.
                        source_col = alias_to_column.get(gb_col_name)
                        if source_col and not self._is_real_column(gb_col_name, result):
                            group_by_cols.add(source_col)
                            group_by_cols.add(source_col.split(".")[-1])

            # Check each SELECT expression
            for expr in expressions:
                col_name: str | None = None
                col_table: str | None = None

                # t.* is left to the database, as a bare * is: whether its
                # columns are grouped depends on keys this check does not read.
                # So is t.* EXCLUDE (...) AS name, which DuckDB reads.
                read = expr.unalias()
                if isinstance(read, exp.Column) and isinstance(read.this, exp.Star):
                    continue
                if isinstance(expr, exp.Column):
                    col_name = expr.name
                    col_table = expr.table
                elif isinstance(expr, exp.Alias) and isinstance(expr.this, exp.Column):
                    col_name = expr.this.name
                    col_table = expr.this.table

                if col_name:
                    # Build qualified name
                    qualified = col_name.lower()
                    if col_table:
                        qualified = f"{col_table.lower()}.{col_name.lower()}"

                    # Check if it's in GROUP BY
                    if (
                        qualified not in group_by_cols
                        and col_name.lower() not in group_by_cols
                    ):
                        # Check if it's inside an aggregate function
                        is_aggregated = self._is_inside_aggregate(expr, select)

                        if not is_aggregated:
                            if not result.has_group_by:
                                result.issues.append(
                                    OBQCIssue(
                                        issue_type=OBQCIssueType.NON_AGGREGATED_COLUMN,
                                        severity=OBQCSeverity.ERROR,
                                        message=f"Column '{col_name}' in SELECT with aggregation but no GROUP BY",
                                        location="SELECT clause",
                                        suggestion=f"Add GROUP BY {col_name} or wrap in aggregate",
                                    )
                                )
                            else:
                                result.issues.append(
                                    OBQCIssue(
                                        issue_type=OBQCIssueType.NON_AGGREGATED_COLUMN,
                                        severity=OBQCSeverity.ERROR,
                                        message=f"Column '{col_name}' not in GROUP BY clause",
                                        location="SELECT clause",
                                        suggestion=f"Add '{col_name}' to GROUP BY or use aggregate",
                                    )
                                )

    @staticmethod
    def _grouped_output(
        key: exp.Expression, expressions: list[exp.Expression], dialect: str = ""
    ) -> exp.Expression:
        """What a positional grouping key stands for: ``GROUP BY 2``, the second output.

        Every dialect OBQC serves reads an integer there as a position, not a
        constant. Read as nothing, it left every selected column ungrouped,
        and ``SELECT id, COUNT(*) ... GROUP BY 1`` was blocked as an error.
        Anything else is returned as it is: a position past the outputs, and
        one behind a star, whose place is open (:func:`output_at`).
        """
        projection = output_at(expressions, key, dialect)
        if projection is None:
            return key
        output = projection.this if isinstance(projection, exp.Alias) else projection
        return output if isinstance(output, exp.Expression) else key

    def _is_inside_aggregate(self, expr: exp.Expression, select: exp.Select) -> bool:
        """Check if expression is inside an aggregate function of this SELECT.

        Aggregates in a nested subquery are that subquery's; counting them here
        made an outer column look aggregated because some inner aggregate
        happened to mention the same name. A windowed aggregate does not excuse
        a column either -- it collapses nothing, so a bare column beside it
        still needs grouping.
        """
        for agg in self._grouping_aggregates(select):
            for col in agg.find_all(exp.Column):
                if (
                    isinstance(expr, exp.Column)
                    and col.name == expr.name
                    and col.table == expr.table
                ):
                    return True
                if (
                    isinstance(expr, exp.Alias)
                    and isinstance(expr.this, exp.Column)
                    and col.name == expr.this.name
                ):
                    return True
        return False

    @staticmethod
    def _fan_out_anchors(join_info: dict[str, Any]) -> list[str]:
        """The tables of the schema a join can repeat rows of, or that can
        repeat the joined table's.

        Those its condition names, but not the joined table itself, nor a
        table named only through a CTE or derived table -- rows the query
        makes, whatever their name; one that keeps a table's rows is judged
        once written into its reader (:mod:`src.derived_inlining`). None at
        all when the joined table is such a relation. Which way a join can repeat rows is
        ``join_info["repeats"]`` (:meth:`_repeated_sides`).
        """
        join_table = (join_info.get("table") or "").lower()
        if not join_table or join_info.get("table_is_cte"):
            return []
        relations = join_info.get("cte_anchors") or set()
        return [
            t
            for t in join_info.get("on_tables", [])
            if t.lower() != join_table and t.lower() not in relations
        ]

    def _never_null_column(
        self, table: exp.Table, column: str, cte_refs: set[int], dialect: str = ""
    ) -> bool:
        """Whether *column* is in *table*'s primary key, and so never NULL.

        Not where a declared key may hold NULL: ClickHouse's sorting key, and
        BigQuery's, which it does not enforce.
        """
        if (
            self._schema_cache is None
            or dialect in ("clickhouse", "bigquery")
            or self._is_cte_reference(table, cte_refs)
        ):
            return False
        known = self._declared_table(table, dialect)
        return known is not None and column.lower() in {
            key.lower() for key in known.primary_keys
        }

    @staticmethod
    def _repeated_sides(
        join: exp.Join,
        select: exp.Select,
        named: dict[str, list[str]] | None = None,
        dialect: str = "",
        required: Required | None = None,
        owner: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, bool]:
        """Whether *join* may repeat the rows before it, and the joined table's.

        An ordinary join, NATURAL included, may repeat both. SEMI, ANTI,
        ClickHouse's ANY and ASOF pair each row before them with one joined
        row at most, so those stay once each -- but several of them may meet
        the same joined row, which ClickHouse's SEMI and ANY show, so the
        joined table's rows may repeat. RIGHT turns that round, and FULL
        keeps both sides open. POSITIONAL pairs rows one to one. An outer
        join of which *select*'s WHERE keeps only the rows it did not match
        (``LEFT JOIN order_items i ... WHERE i.order_id IS NULL``) repeats
        none; *named* is what a USING or NATURAL join compares, and
        *required* says which columns are never NULL, *owner* whose a bare
        name is.
        """
        if keeps_unmatched(select, join, named, dialect, required, owner):
            return False, False
        kind = (join.args.get("kind") or "").upper()
        method = (join.args.get("method") or "").upper()
        side = (join.args.get("side") or "").upper()
        if method == "POSITIONAL":
            return False, False
        if (kind in _PAIRING_KINDS and method not in _BOUNDED_METHODS) or (
            side == "FULL"
        ):
            return True, True
        if side == "RIGHT":
            return True, False
        return False, True

    @staticmethod
    def _relation_named_tables(
        condition: exp.Expr,
        alias_map: dict[str, str],
        references: dict[str, str | None],
    ) -> set[str]:
        """Names *condition* reaches only through a CTE or derived table.

        ``WITH order_items AS (SELECT DISTINCT order_id ...)``, joined as
        ``oi``, puts ``order_items`` among the condition's tables
        (:meth:`_condition_tables`), though no row of the table of that name
        is read. A name also reached through a table of the schema
        (``main.orders o`` beside a CTE called ``orders``) is not returned.

        Args:
            condition: An ON condition, or the WHERE of a comma join.
            alias_map: The owning scope's alias -> table name map.
            references: The scope's names and aliases, resolved
                (:meth:`_visible_references`).

        Returns:
            Lower-cased names.
        """
        relations: set[str] = set()
        tables: set[str] = set()
        scope = condition.find_ancestor(exp.Select)
        for column in condition.find_all(exp.Column):
            if not column.table or column.find_ancestor(exp.Select) is not scope:
                continue
            qualifier = column.table.lower()
            name = alias_map.get(qualifier, column.table).lower()
            if qualifier in references and references[qualifier] is None:
                relations.add(name)
            else:
                tables.add(name)
        return relations - tables

    def _join_fans_out(self, join_table: str, anchor_table: str) -> bool:
        """Whether joining *join_table* onto *anchor_table* multiplies rows.

        See :meth:`_fan_out_relationship`.
        """
        return self._fan_out_relationship(join_table, anchor_table) is not None

    def _join_relationships(
        self,
        table_a: str,
        table_b: str,
        on_comparisons: _Comparisons = frozenset(),
    ) -> list[RelationshipInfo]:
        """The relationships a join between two tables uses.

        Two tables may be related more than one way (``orders.customer_id``
        -> ``customers.id`` and another key onto ``customers.code``), each
        with its own evidence, so the join's own columns decide which. Only
        when it compares no column of any of them -- or its columns are
        unknown, as for a comma join -- do all relationships between the
        tables count.

        Args:
            table_a: One table of the join.
            table_b: The other.
            on_comparisons: Column equalities the join condition states.

        Returns:
            The relationships, possibly empty.
        """
        between = self._relationships_between(table_a, table_b)
        return self._used_relationships(between, on_comparisons) or between

    def _relationships_between(
        self, table_a: str, table_b: str
    ) -> list[RelationshipInfo]:
        """Every relationship between two tables, in either direction."""
        if self._schema_cache is None:
            return []
        pair = {table_a.lower(), table_b.lower()}
        return [
            rel
            for rel in self._schema_cache.relationships.values()
            if {rel.from_table.lower(), rel.to_table.lower()} == pair
        ]

    @staticmethod
    def _used_relationships(
        between: list[RelationshipInfo], on_comparisons: _Comparisons
    ) -> list[RelationshipInfo]:
        """Those of *between* whose every column pair the join compares."""
        return [
            rel
            for rel in between
            if all(
                frozenset(
                    {
                        (rel.from_table.lower(), child.lower()),
                        (rel.to_table.lower(), parent.lower()),
                    }
                )
                in on_comparisons
                for child, parent in rel.pairs
            )
        ]

    def _target_repeats(
        self, rel: RelationshipInfo, on_comparisons: _Comparisons
    ) -> bool:
        """Whether a row may match several rows of the table *rel* references.

        Where the data showed its key to repeat, or the join pairs a row with
        NULL keys (:meth:`_nulls_met`) and its columns may hold NULL: a
        ``UNIQUE`` one may hold several.
        """
        if rel.target_not_unique:
            return True

        def nullable(table: str, column: str) -> bool:
            known = (
                self._schema_cache.tables.get(table.lower())
                if self._schema_cache is not None
                else None
            )
            held = known.columns.get(column.lower()) if known is not None else None
            return (
                known is None
                or held is None
                or (
                    held.is_nullable
                    and column.lower() not in {k.lower() for k in known.primary_keys}
                )
            )

        one = _referenced(rel)
        for child, parent in rel.pairs:
            pair = frozenset(
                {
                    (rel.from_table.lower(), child.lower()),
                    (rel.to_table.lower(), parent.lower()),
                }
            )
            here, there = (child, rel.from_table), (parent, rel.to_table)
            source, target = (there, here) if one == rel.from_table else (here, there)
            if not nullable(target[1], target[0]):
                continue
            if pair | {_null_target(one)} in on_comparisons:
                return True
            if pair | {_NULLS_MATCH} in on_comparisons and nullable(
                source[1], source[0]
            ):
                return True
        return False

    def _fan_out_relationship(
        self,
        join_table: str,
        anchor_table: str,
        on_comparisons: _Comparisons = frozenset(),
    ) -> RelationshipInfo | None:
        """The relationship by which joining *join_table* multiplies rows.

        Found when the ontology puts *join_table* on the "many" side of the
        relationship between the two: one anchor row can match many joined
        rows, so any measure taken from the anchor side is repeated. A
        relationship whose target the data showed to repeat values fans out
        from both ends.

        Args:
            join_table: Table introduced by the JOIN.
            anchor_table: Table its ON condition attaches to.
            on_comparisons: Column equalities the join condition states,
                which pick the relationship the join actually uses.

        Returns:
            The relationship, preferring one declared or checked on the data
            over one only inferred from names. None when the joined table is
            the "one" side (a dimension lookup), or when the two are not
            related in the ontology at all.
        """
        if self._schema_cache is None:
            return None

        joined = join_table.lower()
        anchor = anchor_table.lower()
        assumed: RelationshipInfo | None = None

        between = self._relationships_between(join_table, anchor_table)
        used = self._used_relationships(between, on_comparisons)
        # Parents the join reaches through a key it compares in full and that
        # is not known to repeat: each row then matches at most one parent
        # row, and further equalities in the same ON can only narrow that.
        # "o.customer_id = c.id AND o.customer_code = c.code" multiplies
        # nothing, however often customers.code repeats.
        bounded = {
            rel.to_table.lower()
            for rel in used
            if rel.relationship_type == "many_to_one"
            and not self._target_repeats(rel, on_comparisons)
            # A guessed key cannot outweigh a checked one: if customers.id
            # only looks unique, customers.code repeating still multiplies.
            and not rel.assumed
        }

        for rel in used or between:
            from_t = rel.from_table.lower()
            to_t = rel.to_table.lower()

            # many_to_one is stored from the child: from_table is the many side.
            if rel.relationship_type == "many_to_one":
                many, one = from_t, to_t
            elif rel.relationship_type == "one_to_many":
                many, one = to_t, from_t
            else:
                continue

            if {many, one} != {joined, anchor}:
                continue
            if many != joined and not self._target_repeats(rel, on_comparisons):
                continue
            if many != joined and one in bounded:
                continue
            if not rel.assumed:
                return rel
            assumed = assumed or rel

        return assumed

    def _disjointness_assumed(self, pair: frozenset[str]) -> bool:
        """Whether a disjointness axiom rests on guessed relationships alone.

        The generator declares two tables disjoint when both reference the
        same table, inferred relationships included. The axiom is firm when
        some shared parent is reached from both by relationships that are
        declared or checked. It is a guess when the only shared parents are
        reached through guessed or refuted ones. An axiom that no shared
        parent explains was written by hand, and stands.

        Args:
            pair: The two disjoint tables, lower-cased.

        Returns:
            True if only guesses back it.
        """
        if self._schema_cache is None or len(pair) != 2:
            return False
        firm: dict[str, set[str]] = {table: set() for table in pair}
        guessed: dict[str, set[str]] = {table: set() for table in pair}
        for rel in self._schema_cache.relationships.values():
            child = rel.from_table.lower()
            if child not in pair or rel.relationship_type != "many_to_one":
                continue
            (guessed if rel.assumed else firm)[child].add(rel.to_table.lower())
        for child, parent in self._schema_cache.refuted_links:
            if child in pair:
                guessed[child].add(parent)
        a, b = sorted(pair)
        if firm[a] & firm[b]:
            return False
        return bool((firm[a] | guessed[a]) & (firm[b] | guessed[b]))

    @staticmethod
    def _describe(rel: RelationshipInfo) -> str:
        """A relationship as ``from.column -> to.column``."""
        children = ", ".join(child for child, _ in rel.pairs)
        parents = ", ".join(parent for _, parent in rel.pairs)
        if len(rel.pairs) > 1:
            children, parents = f"({children})", f"({parents})"
        return f"{rel.from_table}.{children} -> {rel.to_table}.{parents}"

    def _note_assumed_keys(self, result: OBQCResult) -> None:
        """Note aggregates that rely on a key only assumed to be unique.

        Without declared keys, relationships come from names: ``customer_id``
        -> ``customers.id`` assumes one customers row per id. A measure joined
        to that "one" side is safe only if so; a history or snapshot table
        holding several rows per id inflates it, and nothing in the ontology
        can tell. Not a finding -- the join is usually right -- but the
        assumption is said aloud, with the check that settles it.

        Args:
            result: Result carrying the extracted joins.
        """
        if self._schema_cache is None:
            return
        noted: set[str] = set()
        for join_info in result.parsed_joins:
            if not join_info.get("scope_sensitive"):
                continue
            join_table = join_info.get("table")
            measures = join_info.get("measure_tables") or set()
            if not join_table or not measures:
                continue
            anchors = {t.lower() for t in self._fan_out_anchors(join_info)}
            on_comparisons = join_info.get("on_comparisons", frozenset())
            used = [
                rel
                for anchor in sorted(anchors)
                for rel in self._join_relationships(join_table, anchor, on_comparisons)
            ]
            for rel in used:
                if not rel.assumed or rel.relationship_type != "many_to_one":
                    continue
                if rel.from_table.lower() not in measures:
                    continue
                described = self._describe(rel)
                if described in noted:
                    continue
                noted.add(described)
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                        severity=OBQCSeverity.INFO,
                        message=(
                            f"Assumes {rel.to_table}.{rel.to_column} is unique: "
                            f"{described} was inferred from column names, not "
                            f"declared or checked. If {rel.to_table} holds "
                            f"several rows per {rel.to_column} (history, "
                            f"snapshots), this join inflates {rel.from_table} "
                            "measures."
                        ),
                        location=f"JOIN {join_table}",
                        suggestion=(
                            f"validate_relationship('{rel.from_table}', "
                            f"'{rel.from_column}') checks it once and records "
                            "the answer."
                        ),
                        related_entities=[rel.from_table, rel.to_table],
                    )
                )

    def _table_name(self, table: str) -> str:
        """*table* as the ontology names it, else as the query wrote it."""
        schema = (
            self._schema_cache.tables.get(table.lower()) if self._schema_cache else None
        )
        return schema.name if schema else table

    @staticmethod
    def _scope_joins(result: OBQCResult, scope_id: Any) -> list[dict[str, Any]]:
        return [j for j in result.parsed_joins if j.get("scope_id") == scope_id]

    def _scope_link(
        self, joins: list[dict[str, Any]], table: str, toward: set[str] | None = None
    ) -> Link | None:
        """The many-to-one join by which *table* reaches another table of the scope.

        What a leg of a sketch starts with on its way to the group keys: an
        order item reaches its customer through its order. Read off the joins
        the query wrote, so the sketch names the key the query already uses.

        Args:
            joins: The scope's joins.
            table: The leg's table.
            toward: Only parents among these, lower-cased; any when None.
        """
        wanted = table.lower()
        for join in joins:
            ends = [join.get("table") or "", *join.get("on_tables", [])]
            if wanted not in (e.lower() for e in ends):
                continue
            for other in ends:
                if not other or other.lower() == wanted:
                    continue
                if toward is not None and other.lower() not in toward:
                    continue
                for rel in self._join_relationships(
                    table, other, join.get("on_comparisons", frozenset())
                ):
                    if (
                        rel.relationship_type == "many_to_one"
                        and rel.from_table.lower() == wanted
                        and rel.to_table.lower() == other.lower()
                        and self._key_only(join, rel)
                    ):
                        return Link(rel.from_table, rel.to_table, rel.pairs)
        return None

    @staticmethod
    def _key_only(join_info: dict[str, Any], rel: RelationshipInfo) -> bool:
        """Whether the join's ON states *rel*'s key and nothing else.

        Only then can a sketch write the join as the key: ``ON oi.order_id =
        o.id OR oi.product_id = o.id`` matches more rows, and ``... AND
        oi.product_id = o.id`` fewer, than ``order_items.order_id =
        orders.id`` alone. A comma join, whose conditions sit in WHERE with
        the filters, is never taken as the key.
        """
        on = join_info.get("on_node")
        if on is None or on.find(exp.NullSafeEQ):
            return False
        on = on.unnest()
        conjuncts = list(on.flatten()) if isinstance(on, exp.And) else [on]
        key = {
            frozenset(
                {
                    (rel.from_table.lower(), child.lower()),
                    (rel.to_table.lower(), parent.lower()),
                }
            )
            for child, parent in rel.pairs
        }
        return (
            len(conjuncts) == len(key)
            and {
                pair
                for pair in join_info.get("on_comparisons", frozenset())
                if len(pair) <= 2
            }
            == key
        )

    def _written_condition(
        self, join_info: dict[str, Any], tables: set[str], dialect: str
    ) -> str | None:
        """The join's ON condition, every column qualified by its table's name.

        The name quoted where *dialect* would otherwise fold it to another
        (:func:`~src.name_suggestions.identifier`), as the FROM of the sketch
        writes it.

        What a semi-join sketch keeps when the ON is more than the key. None
        when that cannot be written faithfully: no ON, a column without a
        qualifier (inside EXISTS it may resolve elsewhere), a qualifier that
        is no table of the scope, a table other than *tables*, or a subquery.
        """
        on: exp.Expr | None = join_info.get("on_node")
        alias_map: dict[str, str] = join_info.get("alias_map") or {}
        if on is None or any(on.find_all(exp.Query)):
            return None
        written = on.copy()
        for column in written.find_all(exp.Column):
            table = alias_map.get(column.table.lower()) if column.table else None
            if table is None or table.lower() not in tables:
                return None
            # Quoted as the key's own path writes it: "OrderItems" in
            # PostgreSQL, a lower-case name in Snowflake.
            column.set("table", identifier(self._table_name(table), dialect))
            for part in ("db", "catalog"):
                column.set(part, None)
        sql: str = written.sql(dialect=dialect)
        return sql

    def _lookups(self, joins: list[dict[str, Any]], start: str) -> set[str]:
        """*start* and every table it reaches through many-to-one joins of the scope.

        Each step gives a row at most one row of the next table, so a leg or a
        semi-join reading *start* can take a group key or a value from any of
        them without repeating a row. A join to the many side is not followed,
        nor one whose target the data showed to repeat, nor one that does not
        compare the key in full through ``AND``.

        Args:
            joins: The scope's joins.
            start: The table a leg or a semi-join reads, any case.

        Returns:
            Lower-cased table names, *start* among them.
        """
        parents: dict[str, set[str]] = {}
        for join in joins:
            ends = sorted(
                {t for t in (join.get("table") or "", *join.get("on_tables", [])) if t},
                key=str.lower,
            )
            for i, a in enumerate(ends):
                for b in ends[i + 1 :]:
                    # Only a key the join compares in full, through AND: under
                    # OR, or in a comma join whose columns are not read, a row
                    # may meet several rows of the other table.
                    for rel in self._used_relationships(
                        self._relationships_between(a, b),
                        join.get("on_comparisons", frozenset()),
                    ):
                        if rel.relationship_type == "many_to_one" and not (
                            self._target_repeats(
                                rel, join.get("on_comparisons", frozenset())
                            )
                        ):
                            parents.setdefault(rel.from_table.lower(), set()).add(
                                rel.to_table.lower()
                            )
        seen = {start.lower()}
        todo = [start.lower()]
        while todo:
            for parent in parents.get(todo.pop(), set()):
                if parent not in seen:
                    seen.add(parent)
                    todo.append(parent)
        return seen

    def _legs_fit(
        self,
        joins: list[dict[str, Any]],
        legs: Iterable[str],
        group_tables: set[str],
        outer_tables: set[str],
    ) -> bool:
        """Whether one leg per table of *legs* can answer the query.

        Every leg must reach every group key through many-to-one joins --
        an orders leg grouped by an item's product would have to join the
        items again, and repeat the order -- and every table the query reads
        outside FROM and WHERE must be reached so by some leg.
        """
        reach = [self._lookups(joins, leg) for leg in legs]
        return all(group_tables <= r for r in reach) and outer_tables <= set().union(
            *reach
        )

    def _across_example(
        self,
        result: OBQCResult,
        join_info: dict[str, Any],
        measure: str,
        fanning: str,
        rel: RelationshipInfo,
        dialect: str,
    ) -> dict[str, str] | None:
        """A sketch of the query that sums *measure* without *fanning* repeating it.

        - Both summed (sales and their returns): one leg each. The returns leg
          reaches the group keys through its sale, by the key the query joins.
          Only when each leg reaches every group key through many-to-one
          joins, and the legs between them every table the query reads
          (:meth:`_legs_fit`).
        - *fanning* only joined, as a filter, by an inner join: a semi-join.
          Only when nothing outside FROM and WHERE reads it -- no output, not
          even a ``MAX`` or ``COUNT(DISTINCT ...)`` of it, no ``COUNT(*)`` --
          and *measure* reaches everything that is read through many-to-one
          joins, since the semi-join takes *fanning* out of the query. The
          EXISTS states the key where the join states only the key, and the
          join's own ON otherwise (:meth:`_written_condition`).
        - Legs only where the join states the key and nothing else
          (:meth:`_key_only`): under ``OR`` a returns leg joined back to its
          sale could meet several.

        None for every other shape, which keeps the prose suggestion alone:
        an outer join to a table it does not measure filters nothing, so
        EXISTS would change the answer, and grouping by *fanning* has no
        shape that keeps the question.
        """
        if not (
            rel.from_table.lower() == fanning.lower()
            and rel.to_table.lower() == measure.lower()
        ):
            # A lookup whose target repeats: no child to read on its own.
            return None
        outer = join_info.get("outer_tables")
        if outer is None:
            return None
        link = Link(rel.from_table, rel.to_table, rel.pairs)
        grouped = bool(join_info.get("grouped"))
        measured = join_info.get("measure_tables") or set()
        joins = self._scope_joins(result, join_info.get("scope_id"))
        group_tables = join_info.get("group_tables") or set()
        if fanning.lower() in measured:
            if not self._key_only(join_info, rel) or not self._legs_fit(
                joins, (measure, fanning), group_tables, outer
            ):
                return None
            sql = union_all_legs(
                [rel.to_table, rel.from_table], {rel.from_table: link}, dialect, grouped
            )
            return {
                "shape": SHAPE_LEGS,
                "sql": f"{sql}\n{only_with(rel.to_table, link, dialect)}",
            }
        if join_info.get("side") or fanning.lower() in outer:
            return None
        if not outer <= self._lookups(joins, measure):
            return None
        # The key alone where the join states only the key; else the join's own
        # predicate, which EXISTS keeps exactly.
        condition = (
            None
            if self._key_only(join_info, rel)
            else self._written_condition(
                join_info, {measure.lower(), fanning.lower()}, dialect
            )
        )
        if condition is None and not self._key_only(join_info, rel):
            return None
        return {
            "shape": SHAPE_SEMI_JOIN,
            "sql": semi_join(rel.to_table, link, dialect, grouped, condition),
        }

    def _legs_example(
        self,
        result: OBQCResult,
        scope_id: Any,
        tables: Iterable[str],
        dialect: str,
    ) -> dict[str, str] | None:
        """One leg per measured table of *tables*, when there are two or more.

        For two facts that share a parent -- items and payments of an order --
        each leg starts with the join to that parent the query wrote. None
        unless the legs can answer the query (:meth:`_legs_fit`): grouped by
        an item's product, a payments leg has no way to the product.
        """
        joins = self._scope_joins(result, scope_id)
        if not joins:
            return None
        measured = joins[0].get("measure_tables") or set()
        legs = sorted({t.lower() for t in tables} & measured)
        if len(legs) < 2:
            return None
        outer = joins[0].get("outer_tables")
        if outer is None or not self._legs_fit(
            joins, legs, joins[0].get("group_tables") or set(), outer
        ):
            return None
        legs_set = set(legs)
        scope = {
            t.lower()
            for j in joins
            for t in (j.get("table") or "", *j.get("on_tables", []))
            if t
        }
        links = {}
        for leg in legs:
            link = self._scope_link(joins, leg, toward=scope - legs_set)
            if link is not None:
                links[link.child] = link
        names = [self._table_name(t) for t in legs]
        links = {self._table_name(child): link for child, link in links.items()}
        return {
            "shape": SHAPE_LEGS,
            "sql": union_all_legs(names, links, dialect, bool(joins[0].get("grouped"))),
        }

    def _across_suggestion(
        self, finding: dict[str, Any], via: frozenset[str] | None
    ) -> str:
        """What to do about a measure repeated by a fan-out, matching its sketch.

        A bridge table's own advice comes first (:meth:`_bridge_suggestion`).
        """
        measure, fanning = finding["measure_table"], finding["fan_out_table"]
        shape = (finding.get("example") or {}).get("shape")
        bridge = self._bridge_suggestion(measure, fanning, via)
        if bridge:
            return bridge + (SKETCH_NOTE if shape else "")
        if shape == SHAPE_SEMI_JOIN:
            return (
                f"{fanning} is joined only to filter {measure}: test it with "
                f"EXISTS instead of joining, so each {measure} row is read once."
                + SKETCH_NOTE
            )
        if shape == SHAPE_LEGS:
            return (
                f"Aggregate {measure} and {fanning} separately and combine them "
                "with UNION ALL, one leg per fact (Composite Fact Layer), or "
                f"pre-aggregate {fanning} per {measure} row in a CTE and join "
                "that." + SKETCH_NOTE
            )
        return (
            f"Pre-aggregate {fanning} in a CTE and join the one row per "
            f"{measure} that produces, or aggregate each fact separately and "
            "combine with UNION ALL (Composite Fact Layer). COUNT(DISTINCT ...) "
            "also reads correctly across a fan-out."
        )

    def _disjoint_example(
        self, result: OBQCResult, pairs: set[frozenset], dialect: str
    ) -> dict[str, str] | None:
        """A legs sketch for the first aggregating SELECT holding a disjoint pair."""
        scopes: dict[Any, set[str]] = {}
        for join in result.parsed_joins:
            if join.get("scope_sensitive"):
                tables = scopes.setdefault(join.get("scope_id"), set())
                tables.update(
                    t.lower()
                    for t in (join.get("table") or "", *join.get("on_tables", []))
                    if t
                )
        for scope_id, tables in scopes.items():
            hits = {t for pair in pairs if pair <= tables for t in pair}
            if hits:
                example = self._legs_example(result, scope_id, hits, dialect)
                if example:
                    return example
        return None

    def _inflated_measures(
        self,
        result: OBQCResult,
        key: str = "measure_tables",
        kind: str = "measure_across_fan_out",
        dialect: str = "postgres",
    ) -> list[dict[str, Any]]:
        """Joins that repeat rows a measure in the same SELECT is taken from.

        The single-child fan trap: ``FROM sales JOIN shipments ON
        shipments.sale_id = sales.id`` with ``SUM(sales.amount)`` returns a
        total inflated by every sale that shipped more than once, and an inner
        join silently drops the ones that never shipped. One fan-out join is
        enough to corrupt the number, so no count threshold applies.

        A measure taken from the *many* side is fine -- ``SUM(shipments.cost)``
        over the same join sums each shipment once -- so what matters is the
        direction between the measure's table and the one joined to it, not
        which table the query happened to put in FROM. ``FROM order_items JOIN
        orders`` summing ``orders.total`` inflates exactly as ``FROM orders
        JOIN order_items`` does: both produce one row per item. Each join is
        therefore judged from both ends.

        Args:
            result: Result carrying the extracted joins.
            key: Which per-scope table set to read -- the measures an
                aggregate takes its value from, or the tables a constant-valued
                conditional aggregate counts by.
            kind: Value for the finding's ``kind`` field.
            dialect: sqlglot dialect a measure finding's sketch is written in.

        Returns:
            One finding per (measure table, fan-out table) pair, deduplicated.
            A measure finding carries ``example`` when a sketch of the fix
            fits its shape (:meth:`_across_example`).
        """
        # One finding per (measure table, fan-out table). The same pair may
        # be joined by different keys in different SELECTs; the firmest
        # evidence is kept, so a guessed branch cannot hide a confirmed one.
        findings: dict[tuple[str, str], dict[str, Any]] = {}

        for join_info in result.parsed_joins:
            if not join_info.get("scope_aggregates"):
                continue

            join_table = join_info.get("table")
            measures = join_info.get(key) or set()
            if not join_table or not measures:
                continue

            anchors = self._fan_out_anchors(join_info)
            before, joined = join_info.get("repeats", (True, True))

            for anchor in anchors:
                # Both ends of the edge: whichever side holds the measure, the
                # other one inflates it if the ontology puts it on the many
                # side -- and if the join can repeat that side's rows.
                for measure_table, other, repeated in (
                    (anchor, join_table, before),
                    (join_table, anchor, joined),
                ):
                    if not repeated or measure_table.lower() not in measures:
                        continue
                    # Grouped so that each of its rows stays one per group.
                    if measure_table.lower() in (join_info.get("kept_once") or ()):
                        continue
                    rel = self._fan_out_relationship(
                        other,
                        measure_table,
                        join_info.get("on_comparisons", frozenset()),
                    )
                    if rel is None:
                        continue

                    pair = (measure_table.lower(), other.lower())
                    if pair in findings and not (
                        findings[pair]["assumed"] and not rel.assumed
                    ):
                        continue
                    # The fan-out table's columns of the key the join compares,
                    # when it compares one in full: which key a bridge with two
                    # to the same table is joined by. Not part of the finding.
                    compared = self._used_relationships(
                        [rel], join_info.get("on_comparisons", frozenset())
                    )
                    via = (
                        frozenset(child.lower() for child, _ in rel.pairs)
                        if compared and rel.from_table.lower() == other.lower()
                        else None
                    )
                    example = (
                        self._across_example(
                            result, join_info, measure_table, other, rel, dialect
                        )
                        if key == "measure_tables"
                        else None
                    )
                    findings[pair] = {
                        "kind": kind,
                        "measure_table": measure_table,
                        "fan_out_table": other,
                        "tables": sorted({measure_table, other}),
                        "relationship": self._describe(rel),
                        # Only naming backs it: reported, never blocking.
                        "assumed": rel.assumed,
                        **({"example": example} if example else {}),
                        "_via": via,
                    }

        return list(findings.values())

    def _flag_distinct_measures(self, result: OBQCResult) -> None:
        """Rule: DISTINCT values added up across a fan-out join (WARNING).

        ``SELECT o.customer_id, SUM(DISTINCT o.total) FROM orders o JOIN
        order_items oi ON oi.order_id = o.id GROUP BY 1`` undoes the repeat of
        each order by value: a customer with two orders of the same total gets
        one of them. The same SQL is right where the distinct values are the
        question, so it warns and never blocks.

        Args:
            result: Result carrying the extracted joins.
        """
        for finding in self._inflated_measures(
            result, key="distinct_measure_tables", kind=KIND_DISTINCT_MEASURE
        ):
            finding.pop("_via", None)
            result.fan_trap_risk = True
            result.fan_trap_findings.append(finding)
            measure, fanning = finding["measure_table"], finding["fan_out_table"]
            inferred = (
                f" This rests on {finding['relationship']}, inferred from column "
                "names and not checked on the data."
                if finding["assumed"]
                else ""
            )
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                    severity=OBQCSeverity.WARNING,
                    message=(
                        f"DISTINCT values of '{measure}' added up across the join "
                        f"to '{fanning}', which the ontology puts on the many side "
                        f"of '{measure}'. DISTINCT drops equal values, not the "
                        f"repeated {measure} rows: two {measure} rows with the "
                        "same value count once." + inferred
                    ),
                    location="Query structure",
                    suggestion=(
                        f"Add up {measure} without DISTINCT, over one row per "
                        f"{measure}: filter with EXISTS instead of joining "
                        f"{fanning}, or aggregate {fanning} by its join key in a "
                        "CTE first. If the distinct values are the question, the "
                        "result is right."
                    ),
                    related_entities=sorted({measure, fanning}),
                )
            )

    def _flag_row_counts(self, result: OBQCResult) -> None:
        """Rule: COUNT(*) over a table whose rows a join repeats (WARNING).

        ``SELECT o.customer_id, COUNT(*) FROM orders o JOIN order_items oi
        ON oi.order_id = o.id ... GROUP BY 1`` counts order lines, not
        orders. COUNT(*) counts its FROM table's rows only where every other
        table is a lookup reached from it by many-to-one joins; a join on the
        way that repeats rows -- orders to their lines, or order lines to
        their order's payments -- makes it count the joined rows. That is the
        intent as often as not (orders per customer), so it warns and never
        blocks, and says what the count counts.

        Not judged: a table the grain analysis proves kept once (a join
        pinned to one row per key), a join that cannot repeat a row (SEMI,
        ANTI, ASOF, POSITIONAL, ClickHouse's ANY), and a CTE or derived
        table, whatever its name. A table is a lookup only where the join
        compares its key in full; a USING or NATURAL join compares no column
        it names, and is not followed.

        Args:
            result: Result carrying the extracted joins.
        """
        by_scope: dict[Any, list[dict[str, Any]]] = {}
        for join_info in result.parsed_joins:
            if join_info.get("row_counted"):
                by_scope.setdefault(join_info.get("scope_id"), []).append(join_info)
        for joins in by_scope.values():
            counted = joins[0]["row_counted"]
            if counted in (joins[0].get("kept_once") or ()):
                continue
            # The pairs of tables each join compares, read per reference: a
            # CTE named like a table of the schema is none of its tables, and
            # a filter on one table (AND o.total > 0) pairs nothing.
            edges = [
                (a.lower(), b.lower(), join_info)
                for join_info in joins
                if join_info.get("pairing")
                for a, b in join_info.get("compared_tables") or ()
            ]
            # The tables at the counted table's grain: it, and its lookups.
            grain = {counted}
            changed = True
            while changed:
                changed = False
                for a, b, join_info in edges:
                    comparisons = self._row_comparisons(join_info)
                    for here, there in ((a, b), (b, a)):
                        if here not in grain or there in grain:
                            continue
                        if self._looks_up(
                            here, there, comparisons
                        ) and not self._fan_out_relationship(there, here, comparisons):
                            grain.add(there)
                            changed = True
            # The joins that repeat its rows, one per table that does.
            repeating: dict[str, tuple[str, dict[str, Any], RelationshipInfo]] = {}
            for a, b, join_info in edges:
                for here, there in ((a, b), (b, a)):
                    if here not in grain or there in grain or there in repeating:
                        continue
                    comparisons = self._row_comparisons(join_info)
                    rel = self._fan_out_relationship(there, here, comparisons)
                    if rel is not None:
                        repeating[there] = (here, join_info, rel)
            for there, (here, join_info, rel) in repeating.items():
                others = [t for t in repeating if t != there]
                self._warn_row_count(
                    result, counted, here, there, join_info, rel, others
                )

    @staticmethod
    def _row_comparisons(join_info: dict[str, Any]) -> _Comparisons:
        """The column equalities a join states: in its ON, or for a comma
        join in the WHERE that holds its condition."""
        if join_info.get("on_node") is not None or join_info.get("named_columns"):
            return join_info.get("on_comparisons") or frozenset()
        return join_info.get("where_comparisons") or frozenset()

    def _looks_up(self, here: str, there: str, comparisons: _Comparisons) -> bool:
        """Whether a join takes each *here* row to one *there* row at most.

        Only where it compares in full a key of *here* that references
        *there*, and *there* is not known to repeat that key's values. Two
        tables related some other way prove nothing: ``orders`` has a key to
        ``addresses`` (the shipping address), yet ``JOIN addresses a ON
        a.user_id = u.id AND a.zip = o.zip`` matches an order with every
        address of its user that shares its zip code.

        Args:
            here: The table at the counted table's grain, lower-cased.
            there: The table the join reaches, lower-cased.
            comparisons: The column equalities the join states.
        """
        for rel in self._used_relationships(
            self._relationships_between(here, there), comparisons
        ):
            if rel.relationship_type == "many_to_one":
                many, one = rel.from_table.lower(), rel.to_table.lower()
            elif rel.relationship_type == "one_to_many":
                many, one = rel.to_table.lower(), rel.from_table.lower()
            else:
                continue
            if (many, one) == (here, there) and not self._target_repeats(
                rel, comparisons
            ):
                return True
        return False

    def _warn_row_count(
        self,
        result: OBQCResult,
        counted: str,
        here: str,
        there: str,
        join_info: dict[str, Any],
        rel: RelationshipInfo,
        others: list[str],
    ) -> None:
        """Report that COUNT(*) over *counted* counts the rows a join repeats.

        Says how many times a row is counted: once per matching row of the
        table the join repeats it by, once where none matches if the join
        keeps it all the same, and each row of that table matching none on
        top if the join keeps those -- and that a second repeating join
        multiplies the two.

        Args:
            result: Result the finding and the warning go to.
            counted: The table COUNT(*) is taken to count, lower-cased.
            here: The table at its grain the join attaches to.
            there: The table whose rows repeat it.
            join_info: The join between the two.
            rel: The relationship that puts *there* on the many side.
            others: The other tables of the query that repeat its rows.
        """
        finding = {
            "kind": KIND_ROW_COUNT,
            "measure_table": counted,
            "fan_out_table": there,
            "tables": sorted({counted, there}),
            "relationship": self._describe(rel),
            "assumed": rel.assumed,
        }
        result.fan_trap_risk = True
        result.fan_trap_findings.append(finding)
        joined = (join_info.get("table") or "").lower()
        side = join_info.get("side") or ""
        # Which side an outer join keeps when it finds no match: the one
        # before it for LEFT, the joined table for RIGHT, both for FULL.
        kept_alone = side == "FULL" or side == ("LEFT" if there == joined else "RIGHT")
        adds_alone = side == "FULL" or side == ("RIGHT" if there == joined else "LEFT")
        per = (
            f"matching {there} row"
            if here == counted
            else f"{there} row of its {here} row"
        )
        times = f"once per {per}" + (", or once if none matches" if kept_alone else "")
        added = (
            f", and adds a row for each {there} row that matches none"
            if adds_alone
            else ""
        )
        again = (
            f" The join{'s' if len(others) > 1 else ''} to "
            f"{', '.join(repr(t) for t in sorted(others))} repeat"
            f"{'' if len(others) > 1 else 's'} it again, so each {counted} row is "
            "counted once per combination of matching rows."
            if others
            else ""
        )
        inferred = (
            f" This rests on {finding['relationship']}, inferred from column names "
            "and not checked on the data."
            if rel.assumed
            else ""
        )
        # EXISTS keeps the rows an inner join keeps; an outer join keeps more.
        exists = (
            f", or filter with EXISTS instead of joining {there}"
            if not added and not kept_alone
            else ""
        )
        result.issues.append(
            OBQCIssue(
                issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                severity=OBQCSeverity.WARNING,
                message=(
                    f"COUNT(*) counts the rows the joins make, not {counted} rows: "
                    f"the join to '{there}', which the ontology puts on the many "
                    f"side of '{here}', repeats each {counted} row {times}{added}."
                    f"{again} Correct if those rows are what you mean to count, "
                    "inflated if not." + inferred
                ),
                location="Query structure",
                suggestion=(
                    f"To count {counted} rows, use COUNT(DISTINCT {counted}.<key>)"
                    f"{exists}."
                ),
                related_entities=sorted({counted, there}),
            )
        )

    #: Said of a fan-trap found once a CTE or derived table is written in.
    INLINED_NOTE = (
        " The join is inside a CTE or derived table, and the query reading it "
        "aggregates the repeated rows."
    )

    #: Said where a relation may have one row per row joined, for all that is known.
    OPEN_NOTE = (
        " It may be right: nothing says whether {columns} can have more than one "
        "value per row joined. If it can, join by it too, or aggregate without it."
    )

    def _detect_fan_trap_inlined(
        self, parsed: exp.Expr, result: OBQCResult, dialect: str, blocking: bool
    ) -> None:
        """Rule: a fan-out inside a CTE or derived table, aggregated outside it.

        ``WITH x AS (SELECT o.total FROM orders o JOIN order_items oi ON ...)
        SELECT SUM(total) FROM x`` sums each order once per item, yet neither
        SELECT alone shows it: the CTE aggregates nothing, the outer query
        joins nothing. The fan-trap rules therefore judge the query once more
        with every CTE and derived table that keeps its rows written into its
        reader (:mod:`src.derived_inlining`), and once per branch of a UNION
        ALL read as a relation. What they find there that the query as
        written did not show is reported like any fan-trap, and says where the
        join is.

        A relation that groups, de-duplicates, numbers its rows by a window or
        limits them is written in only where the join does not fix one row of
        it (:mod:`src.relation_rows`), so the pre-aggregation and the
        ``ROW_NUMBER() ... = 1`` that undo a fan-out still pass. Where only a
        column no key names is open, it warns. A query sqlglot cannot rewrite
        is judged as written only.
        """
        if self._schema_cache is None or not worth_inlining(parsed):
            return
        reported = self._reported_fan_traps(result)
        notes = {i.message for i in result.issues}
        schema, visible = self._inline_schema()
        if _STAR_CHANGED.get():
            visible = {}  # every star a guess (_changes_star)
        for table in parsed.find_all(exp.Table):
            if table.catalog and self._declared_table(table, dialect) is None:
                table.meta[ELSEWHERE] = True
        for variant in inlined(
            parsed,
            dialect,
            schema,
            visible,
            self._kinds_read(dialect),
            partial(self._never_null_column, cte_refs=set(), dialect=dialect),
            self._table_keys(dialect),
            self._narrow_integers(dialect),
        ):
            scratch = OBQCResult(is_valid=True)
            # Columns no key says have several values per row joined: a warning.
            unsure: list[str] = variant.meta.get(OPEN) or []
            refs: set[int] = set()
            self._extract_ctes(variant, scratch, refs)
            self._extract_tables(variant, scratch, refs)
            self._extract_joins(variant, scratch, refs, dialect)
            self._detect_fan_trap(
                scratch, blocking=blocking and not unsure, dialect=dialect
            )
            fan_traps = [
                i
                for i in scratch.issues
                if i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
            ]
            findings_issues = [i for i in fan_traps if i.severity != OBQCSeverity.INFO]
            if len(findings_issues) != len(scratch.fan_trap_findings):
                logger.debug("Fan-trap findings and issues do not pair; skipped")
                continue
            marked = marks_repeats(variant)
            pairs = list(zip(scratch.fan_trap_findings, findings_issues, strict=True))
            pairs += self._doubled_tables(variant, blocking and not unsure)
            for finding, issue in pairs:
                if marked and finding.pop("example", None) is not None:
                    # The sketch would carry the rewrite's marker, no query of
                    # the caller's -- and the suggestion no pointer to it.
                    issue.suggestion = (issue.suggestion or "").replace(SKETCH_NOTE, "")
                if finding["kind"] == KIND_ROW_COUNT:
                    # COUNT(*) is taken to count its FROM table, and writing a
                    # relation in may put another table there: "FROM
                    # order_items i JOIN (SELECT * FROM orders) o" reads
                    # "FROM orders JOIN order_items i" once written in.
                    continue
                key = self._finding_key(finding)
                before = reported.get(key)
                if before is not None and not (
                    before[0].get("assumed") and not finding.get("assumed")
                ):
                    continue
                issue.message += self.INLINED_NOTE
                if unsure:
                    finding["assumed"] = True
                    issue.message += self.OPEN_NOTE.format(columns=", ".join(unsure))
                issue.location = "Inside a CTE or derived table"
                if before is None:
                    result.fan_trap_findings.append(finding)
                    result.issues.append(issue)
                else:
                    # Firmer evidence for the same tables: it replaces the
                    # guess, which warned where this blocks.
                    self._replace_fan_trap(result, before, (finding, issue))
                reported[key] = (finding, issue)
                result.fan_trap_risk = True
                if (
                    not blocking
                    and not finding.get("assumed")
                    and finding["kind"] not in WARNING_ONLY_KINDS
                ):
                    result.fan_trap_overridden = True
            for note in fan_traps:
                if note.severity == OBQCSeverity.INFO and note.message not in notes:
                    notes.add(note.message)
                    result.issues.append(note)

    @staticmethod
    def _doubled_tables(
        variant: exp.Expr, blocking: bool
    ) -> list[tuple[dict[str, Any], OBQCIssue]]:
        """A finding for each table a UNION of itself repeats the rows of."""
        found = []
        for table in variant.meta.get(DOUBLED) or []:
            finding = {
                "kind": KIND_MEASURE_ACROSS_FAN_OUT,
                "measure_table": table,
                "fan_out_table": table,
                "tables": [table],
                "relationship": f"a UNION returning each {table} row more than once",
                "assumed": False,
            }
            issue = OBQCIssue(
                issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                severity=OBQCSeverity.ERROR if blocking else OBQCSeverity.WARNING,
                message=(
                    f"Fan-trap: aggregating '{table}' across the join to a UNION "
                    f"that returns each {table} row more than once, so the total "
                    "is inflated."
                ),
                location="Query structure",
                suggestion=(
                    f"Join one query of the UNION only, or aggregate {table} "
                    "before joining."
                ),
                related_entities=[table],
            )
            found.append((finding, issue))
        return found

    @staticmethod
    def _reported_fan_traps(
        result: OBQCResult,
    ) -> dict[tuple[Any, ...], tuple[dict[str, Any], OBQCIssue | None]]:
        """Each fan-trap finding so far, by :meth:`_finding_key`, with its issue.

        The rules add one issue per finding, in the same order, so the two
        pair up; where they do not, a finding's issue is unknown (None).
        """
        issues = [
            i
            for i in result.issues
            if i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
            and i.severity != OBQCSeverity.INFO
        ]
        paired = len(issues) == len(result.fan_trap_findings)
        return {
            OBQCValidator._finding_key(finding): (
                finding,
                issues[n] if paired else None,
            )
            for n, finding in enumerate(result.fan_trap_findings)
        }

    @staticmethod
    def _replace_fan_trap(
        result: OBQCResult,
        before: tuple[dict[str, Any], OBQCIssue | None],
        after: tuple[dict[str, Any], OBQCIssue],
    ) -> None:
        """Put *after*'s finding and issue where *before*'s were."""
        findings = result.fan_trap_findings
        at = next(n for n, f in enumerate(findings) if f is before[0])
        findings[at] = after[0]
        old_issue = before[1]
        spot = next(
            (n for n, i in enumerate(result.issues) if i is old_issue),
            None,
        )
        if spot is None:
            result.issues.append(after[1])
        else:
            result.issues[spot] = after[1]

    @staticmethod
    def _finding_key(finding: dict[str, Any]) -> tuple[Any, ...]:
        """What makes two fan-trap findings the same one."""
        return (
            finding.get("kind"),
            str(finding.get("measure_table", "")).lower(),
            str(finding.get("fan_out_table", "")).lower(),
            tuple(sorted(str(t).lower() for t in finding.get("tables", []))),
        )

    @staticmethod
    def _changes_star(parsed: exp.Expr, dialect: str) -> bool:
        """Whether *parsed* changes what ``*`` returns, for itself.

        ClickHouse's ``asterisk_include_materialized_columns`` and
        ``asterisk_include_alias_columns`` put computed columns into ``*``,
        and a query's SETTINGS clause sets them for that query, whatever
        discovery found the connection's to be.
        """
        if dialect != "clickhouse":
            return False
        return any(
            identifier.name.lower().startswith("asterisk_")
            for query in parsed.find_all(exp.Query)
            for setting in query.args.get("settings") or []
            for identifier in setting.find_all(exp.Identifier)
        )

    @staticmethod
    def _star_width(table: TableSchema) -> int | None:
        """How many columns ``*`` returns from *table* in the query judged.

        As the ontology says (:meth:`TableSchema.star_width`), unless the
        query changes it for itself (:meth:`_changes_star`).
        """
        return None if _STAR_CHANGED.get() else table.star_width()

    def _inline_schema(self) -> tuple[Schema, Visible]:
        """The ontology's tables as sqlglot reads a schema, built once per ontology.

        Only the names matter -- to resolve an unqualified column or a star
        inside a relation -- so every column is typed alike, and listed where
        the ontology places it. What a star returns is known where the
        ontology says how many columns (:meth:`TableSchema.star_width`): the
        ones it places. A star over another table is written out as every
        column, but no grouping key by position behind it is taken to name
        the output it lands on (:data:`src.derived_inlining.Visible`).
        """
        cache = self._schema_cache
        if cache is None:
            return {}, {}
        if self._inline_schema_for is not cache:
            schema: dict[str, dict[str, dict[str, str]]] = {}
            visible: dict[str, dict[str, list[str]]] = {}
            for table in cache.tables.values():
                db = table.schema_name or "public"
                ordered = sorted(
                    table.columns.values(),
                    key=lambda column: (column.ordinal is None, column.ordinal or 0),
                )
                schema.setdefault(db, {})[table.name] = {
                    column.name: "text" for column in ordered
                }
                # Two columns of a name but for case are one here: what *
                # returns is not known by name.
                if table.star_width() is not None and not table.case_twins():
                    visible.setdefault(db, {})[table.name] = [
                        column.name for column in ordered if column.ordinal is not None
                    ]
            self._inline_schema_cached = (schema, visible)
            self._inline_schema_for = cache
        return self._inline_schema_cached

    def _kinds_read(self, dialect: str) -> dict[str, dict[str, dict[str, str]]]:
        """:meth:`_inline_kinds`, but none for DuckDB's 128-bit integers.

        A union of two of them may be a DOUBLE; which columns are, beyond the
        ontology's types, :meth:`note_wide_integers` says.
        """
        kinds = self._inline_kinds()
        wide = self._wide_integers
        cache = self._schema_cache
        if dialect != "duckdb" or wide == {} or cache is None:
            return kinds
        named = {key[1:] for key in wide or {}}

        def kind(table: str, column: str, known: str) -> str:
            held = cache.tables[table.lower()].columns[column.lower()]
            unsure = wide is None and held.sql_data_type.strip().upper() == "INTEGER"
            return "" if unsure or (table.lower(), column.lower()) in named else known

        return {
            db: {
                table: {c: kind(table, c, known) for c, known in columns.items()}
                for table, columns in tables.items()
            }
            for db, tables in kinds.items()
        }

    def _narrow_integers(self, dialect: str) -> frozenset[str]:
        """The names whose columns all hold integers of 32 bits at most."""
        cache = self._schema_cache
        if cache is None or dialect in _WIDE_INTEGERS:
            return frozenset()
        narrow: dict[str, bool] = {}
        for table in cache.tables.values():
            for name, column in table.columns.items():
                written = (column.sql_data_type or "").strip().lower()
                narrow[name.lower()] = narrow.get(name.lower(), True) and (
                    column.sql_type_declared and written in _NARROW_INTEGERS
                )
        return frozenset(name for name, held in narrow.items() if held)

    def _inline_kinds(self) -> dict[str, dict[str, dict[str, str]]]:
        """The kind of value each column of the ontology's tables holds.

        For a column two joined columns fold into (src.derived_inlining):
        one of an integer and a float is a float, which may make two keys
        one value. Built once per ontology.
        """
        cache = self._schema_cache
        if cache is None:
            return {}
        if self._inline_kinds_for is not cache:
            kinds: dict[str, dict[str, dict[str, str]]] = {}
            for table in cache.tables.values():
                kinds.setdefault(table.schema_name or "public", {})[table.name] = {
                    column.name: _value_kind(column)
                    for column in table.columns.values()
                }
            self._inline_kinds_cached = kinds
            self._inline_kinds_for = cache
        return self._inline_kinds_cached

    def _detect_fan_trap(
        self, result: OBQCResult, blocking: bool = True, dialect: str = "postgres"
    ) -> None:
        """Rule: Detect fan-trap patterns.

        Three findings, strongest first:

        1. **Measure across a fan-out join.** The ontology says the joined
           table is on the "many" side of the table a measure is taken from,
           so every row of that measure is repeated and the total is inflated.
           This holds for a *single* join -- ``sales JOIN shipments`` summing
           ``sales.amount`` reports a wrong number with no second fact table in
           sight, and used to pass in silence because the count heuristic below
           needed two fan-outs before it said anything.
        2. **Disjoint sibling facts**, from the ontology's own
           ``owl:disjointWith`` axioms: the canonical fan-trap shape.
        3. **Two or more fan-out joins** in one aggregating SELECT, the
           heuristic fallback for ontologies with no disjointness axioms.

        Args:
            result: Result to record findings on.
            blocking: Whether a finding blocks the query (ERROR) or merely
                annotates it (WARNING).
            dialect: sqlglot dialect the sketches of a fix are written in.
        """
        severity = OBQCSeverity.ERROR if blocking else OBQCSeverity.WARNING

        def record(finding: dict[str, Any], blocks: bool = True) -> None:
            """Note a finding of a kind that blocks unless allow_fan_out was set.

            ``blocks`` is False for a finding resting on a relationship only
            inferred from names, which never blocks, so allow_fan_out did not
            override anything.
            """
            result.fan_trap_risk = True
            result.fan_trap_findings.append(finding)
            if not blocking and blocks:
                result.fan_trap_overridden = True

        def assumption(rel: str) -> str:
            return (
                f" This rests on {rel}, inferred from column names and not "
                "checked on the data, so it is reported without blocking."
            )

        # Only joins whose own SELECT aggregates can inflate a total. The
        # query-wide flag is true if an aggregate appears anywhere, so an
        # unrelated subquery's COUNT(*) used to raise a fan-trap warning about
        # outer joins that aggregate nothing.
        # Only joins in a SELECT whose aggregates duplication can corrupt. A
        # scope aggregating solely with MAX, MIN or COUNT(DISTINCT ...) reads
        # the same answer however many times its rows are repeated, so no join
        # shape makes it wrong -- and blocking it contradicted the rule that
        # those aggregates survive a fan-out.
        if len(result.parsed_tables) < 2 or self._schema_cache is None:
            return

        # Before the scopes below are narrowed: a SELECT that adds up DISTINCT
        # values only is no scope duplication corrupts, which is the point.
        self._flag_distinct_measures(result)

        aggregating_joins = [j for j in result.parsed_joins if j.get("scope_sensitive")]
        if not aggregating_joins:
            return

        self._note_assumed_keys(result)

        # --- Measure multiplied by a fan-out join ----------------------------
        #
        # The most direct evidence there is: a table is summed, and a join in
        # the same SELECT repeats its rows. One such join is enough.
        inflated = self._inflated_measures(result, dialect=dialect)
        if inflated:
            for finding in inflated:
                via = finding.pop("_via", None)
                assumed = finding["assumed"]
                record(finding, blocks=not assumed)
                measure = anchor = finding["measure_table"]
                fanning = finding["fan_out_table"]
                result.issues.append(
                    OBQCIssue(
                        issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                        severity=OBQCSeverity.WARNING if assumed else severity,
                        message=(
                            f"Fan-trap: aggregating '{measure}' across the join to "
                            f"'{fanning}', which the ontology puts on the many side of "
                            f"'{anchor}'. Each {anchor} row is repeated once per "
                            f"matching {fanning} row, so the total is inflated."
                            + (assumption(finding["relationship"]) if assumed else "")
                        ),
                        location="Query structure",
                        suggestion=self._across_suggestion(finding, via),
                        related_entities=sorted({measure, fanning, anchor}),
                    )
                )
            # A finding that only warns settles nothing: a check below may
            # still block the same query on firmer evidence.
            if any(not finding["assumed"] for finding in inflated):
                return

        # --- Axiom-grounded path: disjoint sibling facts in one SELECT --------
        #
        # Scoped like the heuristic below. Reading the disjoint pair off every
        # table named in the query flagged a fact that only appears inside a
        # semi-join filter: "... FROM customers JOIN orders ... WHERE EXISTS
        # (SELECT 1 FROM returns ...)" aggregates orders alone, and returns
        # cannot multiply its rows from inside the subquery.
        disjoint_hits: set[frozenset] = set()
        for scope in result.aggregating_scopes:
            queried = {t.lower() for t in scope}
            disjoint_hits |= {pair for pair in self._disjoint_pairs if pair <= queried}
        if disjoint_hits:
            involved = sorted({t for pair in disjoint_hits for t in pair})
            # Blocks when one pair's axiom stands on firm ground; generated
            # from guessed relationships alone, it is a guess as well.
            assumed = all(self._disjointness_assumed(pair) for pair in disjoint_hits)
            example = self._disjoint_example(result, disjoint_hits, dialect)
            record(
                {
                    "kind": KIND_DISJOINT_FACTS,
                    "tables": involved,
                    "assumed": assumed,
                    **({"example": example} if example else {}),
                },
                blocks=not assumed,
            )
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                    severity=OBQCSeverity.WARNING if assumed else severity,
                    message=(
                        "Potential fan-trap: query aggregates across tables the ontology "
                        f"declares disjoint (sibling facts sharing a dimension): "
                        f"{', '.join(involved)}"
                        + (assumption("relationships") if assumed else "")
                    ),
                    location="Query structure",
                    suggestion=(
                        "These facts are at different grains sharing a common dimension. "
                        "Aggregate each fact separately and combine with UNION ALL "
                        "(Composite Fact Layer), or pre-aggregate in CTEs before joining."
                        + (SKETCH_NOTE if example else "")
                    ),
                    related_entities=involved,
                )
            )
            if not assumed:
                return

        # --- Heuristic fallback: count fan-out joins (no disjointness axioms)
        #
        # A join multiplies rows only when the table being joined sits on the
        # "many" side *of that join*. The direction is what matters, and it is
        # only meaningful relative to the table the join attaches to.
        #
        # The previous version asked whether the joined table was on the many
        # side of any relationship anywhere in the schema, and counted once per
        # matching relationship rather than once per join. A dimension table
        # with its own foreign keys therefore scored a fan-out for merely
        # existing: "sales JOIN clients JOIN countries" -- many sales to one
        # client to one country, where no row is ever duplicated -- was warned
        # about because clients happens to reference countries.
        # Counted within each aggregating SELECT, not pooled across them. Rows
        # are multiplied by joins in the same query, so two subqueries that
        # fan out once each are two safe aggregations -- summing them reported
        # a fan-trap that exists in neither.
        # (joined table, whether only naming says it fans out) per join.
        fan_outs_by_scope: dict[Any, list[tuple[str, bool]]] = {}

        # Only joins sitting in an aggregating SELECT; a subquery's joins
        # cannot multiply rows the outer query aggregates.
        for join_info in aggregating_joins:
            join_table = join_info.get("table")
            if not join_table:
                continue
            # Every measure grouped so that its rows stay one per group: the
            # joins repeat nothing it adds up.
            measures = join_info.get("measure_tables") or set()
            if measures and measures <= (join_info.get("kept_once") or set()):
                continue

            anchors = self._fan_out_anchors(join_info)
            if not anchors or not join_info.get("repeats", (True, True))[0]:
                # No ON condition to anchor against (CROSS JOIN, or a
                # condition naming no other table), or a join that keeps
                # the rows before it once each; nothing to judge.
                continue

            on_comparisons = join_info.get("on_comparisons", frozenset())
            rels = [
                self._fan_out_relationship(join_table, a, on_comparisons)
                for a in anchors
            ]
            found = [r for r in rels if r is not None]
            if found:
                scope_id = join_info.get("scope_id")
                fan_outs_by_scope.setdefault(scope_id, []).append(
                    (join_table, all(r.assumed for r in found))
                )

        # Ambiguous counts, reported but never blocking -- see _counted_tables
        # for why the same shape is both a bug and a common correct idiom.
        counts = self._inflated_measures(
            result, key="counted_tables", kind=KIND_CONDITIONAL_ROW_COUNT
        )
        for finding in counts:
            finding.pop("_via", None)
            result.fan_trap_risk = True
            result.fan_trap_findings.append(finding)
            counted, fanning = finding["measure_table"], finding["fan_out_table"]
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                    severity=OBQCSeverity.WARNING,
                    message=(
                        f"Conditional count over '{counted}', whose rows the join to "
                        f"'{fanning}' repeats. This counts {fanning} rows matching a "
                        f"{counted} condition, not {counted} rows -- correct if that "
                        "is what you meant, inflated if it is not."
                    ),
                    location="Query structure",
                    suggestion=(
                        f"To count {counted} rows, use COUNT(DISTINCT {counted}.<key>) "
                        f"or filter with EXISTS instead of joining {fanning}."
                    ),
                    related_entities=sorted({counted, fanning}),
                )
            )

        self._flag_row_counts(result)

        # Each scope is judged on its own evidence: a SELECT blocks when at
        # least two of its fan-outs are not mere guesses. The one reported is
        # a blocking scope if there is one, then the one with most fan-outs --
        # so a guessed scope with more joins cannot hide a confirmed one.
        def scope_blocks(fan_outs: list[tuple[str, bool]]) -> bool:
            return sum(1 for _, is_assumed in fan_outs if not is_assumed) >= 2

        worst_id, worst_scope = max(
            fan_outs_by_scope.items(),
            key=lambda item: (scope_blocks(item[1]), len(item[1])),
            default=(None, []),
        )
        one_to_many_count = len(worst_scope)
        involved_tables = [table for table, _ in worst_scope]
        assumed = not scope_blocks(worst_scope)

        if one_to_many_count >= 2:
            example = self._legs_example(result, worst_id, involved_tables, dialect)
            record(
                {
                    "kind": KIND_MULTIPLE_FAN_OUT_JOINS,
                    "tables": sorted(set(involved_tables)),
                    "join_count": one_to_many_count,
                    "assumed": assumed,
                    **({"example": example} if example else {}),
                },
                blocks=not assumed,
            )
            result.issues.append(
                OBQCIssue(
                    issue_type=OBQCIssueType.FAN_TRAP_DETECTED,
                    severity=OBQCSeverity.WARNING if assumed else severity,
                    message=(
                        f"Potential fan-trap: {one_to_many_count} one-to-many "
                        "joins with aggregation"
                        + (assumption("relationships") if assumed else "")
                    ),
                    location="Query structure",
                    suggestion=(
                        "Use UNION ALL pattern for separate aggregations per fact table, "
                        "or use CTEs to pre-aggregate before joining."
                        + (SKETCH_NOTE if example else "")
                    ),
                    related_entities=list(set(involved_tables)),
                )
            )
