# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Bridge tables, and totals grouped so that a fan-out repeats nothing.

A bridge links tables many to many (student_courses between students and
courses). Joining through one repeats rows of both sides, so OBQC blocks a
total over either side -- rightly for the total, wrongly for credits summed
per student, which counts each course once per student. The rule now asks
whether the grouping keeps each measured row once per group, from declared
keys and join equalities, and the fan-trap suggestion names the key to group
by.
"""

import dataclasses
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import sqlglot
from fastmcp import Client
from rdflib import Literal
from rdflib.namespace import RDFS

import src.main as main_module
import src.server_state as state_module
from src import derived_inlining
from src.bridge_tables import MAX_LISTED_BRIDGES, find_bridges, listed_bridges
from src.database_manager import ColumnInfo, TableInfo
from src.group_grain import Folds, Keyed, folded, kept_once, unplaced
from src.handlers import connection as connection_handler
from src.main import mcp
from src.obqc_validator import OBQCIssueType, OBQCValidator
from src.ontology_generator import OntologyGenerator
from src.server_state import ServerState


def _col(name: str, data_type: str = "INTEGER", pk: bool = False) -> ColumnInfo:
    return ColumnInfo(name, data_type, True, pk, name.endswith("_id"))


def _fk(column: str, table: str, constraint: str | None = None) -> dict[str, Any]:
    key: dict[str, Any] = {
        "column": column,
        "referenced_table": table,
        "referenced_column": "id",
    }
    if constraint:
        key["constraint_name"] = constraint
    return key


def _table(
    name: str,
    columns: list[str],
    pk: list[str] | None = None,
    fks: list[dict[str, Any]] | None = None,
    types: dict[str, str] | None = None,
) -> TableInfo:
    keys = ["id"] if pk is None else pk
    return TableInfo(
        name,
        "main",
        [_col(c, (types or {}).get(c, "INTEGER"), c in keys) for c in columns],
        keys,
        fks or [],
    )


STUDENTS = _table(
    "students", ["id", "full_name", "tuition"], types={"full_name": "VARCHAR"}
)
COURSES = _table("courses", ["id", "title", "credits"], types={"title": "VARCHAR"})
ENROLLED = _table(
    "student_courses",
    ["student_id", "course_id"],
    pk=["student_id", "course_id"],
    fks=[_fk("student_id", "students"), _fk("course_id", "courses")],
)
CLUBS = _table("clubs", ["id", "fee"])
# A bridge without a key on the pair: a student may be listed twice.
MEMBERS = _table(
    "student_clubs",
    ["student_id", "club_id"],
    pk=[],
    fks=[_fk("student_id", "students"), _fk("club_id", "clubs")],
)
ORDERS = _table("orders", ["id", "total"])
ITEMS = _table(
    "order_items", ["id", "order_id", "qty"], fks=[_fk("order_id", "orders")]
)
SCHOOL = [STUDENTS, COURSES, ENROLLED, CLUBS, MEMBERS, ORDERS, ITEMS]

# --- Which tables are bridges --------------------------------------------------------


def _bridges(tables: list[TableInfo], **kwargs: Any) -> dict[str, Any]:
    return {
        b.table: (b.connects, b.pairs_unique, b.inferred)
        for b in find_bridges(tables, **kwargs)
    }


def test_a_table_of_keys_only_is_a_bridge() -> None:
    assert _bridges(SCHOOL) == {
        "student_courses": (("students", "courses"), True, False),
        "student_clubs": (("students", "clubs"), False, False),
    }


def test_a_surrogate_key_and_bookkeeping_columns_do_not_count() -> None:
    table = _table(
        "tags_posts",
        ["id", "tag_id", "post_id", "created_at", "etl_batch_id"],
        fks=[_fk("tag_id", "tags"), _fk("post_id", "posts")],
    )
    # The surrogate key says nothing of the pair: it may repeat.
    assert _bridges([table]) == {"tags_posts": (("tags", "posts"), False, False)}


def test_a_table_linking_one_table_to_itself_is_a_bridge() -> None:
    table = _table(
        "also_bought",
        ["product_id", "also_product_id"],
        pk=["product_id", "also_product_id"],
        fks=[_fk("product_id", "products"), _fk("also_product_id", "products")],
    )
    assert _bridges([table]) == {"also_bought": (("products",), True, False)}


@pytest.mark.parametrize(
    "table",
    [
        # Holds a grade of its own: an entity, not a link.
        _table(
            "enrollments",
            ["student_id", "course_id", "grade"],
            pk=["student_id", "course_id"],
            fks=[_fk("student_id", "students"), _fk("course_id", "courses")],
        ),
        # A fact with a measure.
        _table(
            "sales",
            ["id", "customer_id", "product_id", "amount"],
            fks=[_fk("customer_id", "customers"), _fk("product_id", "products")],
        ),
        # One key only.
        _table("order_items", ["id", "order_id"], fks=[_fk("order_id", "orders")]),
        # One composite key is one key.
        _table(
            "shipment_lines",
            ["order_id", "line_no"],
            pk=["order_id", "line_no"],
            fks=[
                _fk("order_id", "order_lines", "fk_line"),
                _fk("line_no", "order_lines", "fk_line"),
            ],
        ),
    ],
)
def test_other_tables_are_no_bridges(table: TableInfo) -> None:
    assert _bridges([table]) == {}


def test_keys_inferred_from_names_make_a_bridge_too() -> None:
    table = _table(
        "student_courses", ["student_id", "course_id"], pk=["student_id", "course_id"]
    )
    assert _bridges([table]) == {}
    inferred = [
        ("student_courses", "student_id", "students"),
        ("student_courses", "course_id", "courses"),
    ]
    assert _bridges([table], inferred=inferred) == {
        "student_courses": (("students", "courses"), True, True)
    }


def test_discovery_lists_a_few_bridges_and_counts_the_rest() -> None:
    section = listed_bridges(find_bridges(SCHOOL))
    assert section["bridge_tables"] == [
        {
            "table": "student_courses",
            "connects": ["students", "courses"],
            "pairs_unique": True,
        },
        {
            "table": "student_clubs",
            "connects": ["students", "clubs"],
            "pairs_unique": False,
        },
    ]
    assert "bridge_tables_note" in section
    assert listed_bridges([]) == {}
    many = [
        _table(
            f"links_{i:02d}",
            ["a_id", "b_id"],
            pk=[],
            fks=[_fk("a_id", "a"), _fk("b_id", "b")],
        )
        for i in range(30)
    ]
    section = listed_bridges(find_bridges(many))
    assert len(section["bridge_tables"]) == MAX_LISTED_BRIDGES
    assert section["more_bridge_tables"] == 30 - MAX_LISTED_BRIDGES


# --- The ontology --------------------------------------------------------------------


def _ontology(tables: list[TableInfo]) -> OntologyGenerator:
    generator = OntologyGenerator(base_uri="http://example.com/ontology/")
    generator.generate_from_schema(tables)
    return generator


def test_the_ontology_records_what_each_bridge_links() -> None:
    generator = _ontology(SCHOOL)
    graph = generator.graph
    linked = {
        str(graph.value(s, generator.oba_ns.tableName)): sorted(
            str(o) for o in graph.objects(s, generator.oba_ns.bridgeBetween)
        )
        for s in set(graph.subjects(generator.oba_ns.bridgeBetween, None))
    }
    assert linked == {
        "student_courses": ["courses", "students"],
        "student_clubs": ["clubs", "students"],
    }


def test_a_bridge_of_inferred_keys_is_recorded() -> None:
    tables = [
        STUDENTS,
        COURSES,
        _table(
            "student_courses",
            ["student_id", "course_id"],
            pk=["student_id", "course_id"],
        ),
    ]
    generator = _ontology(tables)
    assert {
        str(o) for o in generator.graph.objects(None, generator.oba_ns.bridgeBetween)
    } == {"students", "courses"}


def test_an_ontology_with_bridges_conforms_to_the_shapes() -> None:
    from src.shacl_validator import shacl_available, validate_ontology

    if not shacl_available():
        pytest.skip("pyshacl not installed")
    ttl = OntologyGenerator(
        base_uri="http://example.com/ontology/"
    ).generate_from_schema(SCHOOL)
    report = validate_ontology(ttl)
    assert report["conforms"], report.get("report")


# --- OBQC: totals per key of the other side ------------------------------------------


@pytest.fixture(scope="module")
def school() -> OBQCValidator:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(SCHOOL).graph, "http://example.com/ontology/")
    return validator


THROUGH = (
    "FROM students s JOIN student_courses sc ON sc.student_id = s.id "
    "JOIN courses c ON c.id = sc.course_id "
)


def _fan_traps(validator: OBQCValidator, sql: str) -> list[Any]:
    return [
        i
        for i in validator.validate(sql, dialect="duckdb").issues
        if i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED
    ]


@pytest.mark.parametrize(
    "sql",
    [
        # Each course once per student, each student once per course.
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY s.id",
        "SELECT s.id, s.full_name, SUM(c.credits) "
        + THROUGH
        + "GROUP BY s.id, s.full_name",
        "SELECT c.id, SUM(s.tuition) " + THROUGH + "GROUP BY c.id",
        "SELECT sc.course_id, SUM(s.tuition) " + THROUGH + "GROUP BY sc.course_id",
        # One course, fixed by WHERE.
        "SELECT c.title, SUM(s.tuition) " + THROUGH + "WHERE c.id = 3 GROUP BY c.title",
        # GROUP BY ALL groups by the outputs: plain columns and stars.
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.id AS sid, (s.full_name), SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.*, SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id GROUP BY ALL",
        # Grouped at the child's grain: one order per item.
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id GROUP BY oi.id",
        # An order without items is one row, still one per group.
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "LEFT JOIN order_items oi ON oi.order_id = o.id GROUP BY oi.id",
    ],
)
def test_a_total_grouped_so_that_nothing_repeats_passes(
    school: OBQCValidator, sql: str
) -> None:
    assert _fan_traps(school, sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        # Totals over one side: each row once per row linked to it.
        "SELECT SUM(s.tuition) " + THROUGH,
        "SELECT s.id, SUM(s.tuition) " + THROUGH + "GROUP BY s.id",
        # Grouped by what two rows may share.
        "SELECT s.full_name, SUM(c.credits) " + THROUGH + "GROUP BY s.full_name",
        "SELECT c.title, SUM(s.tuition) " + THROUGH + "GROUP BY c.title",
        # Groups that add up across others.
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ROLLUP (s.id)",
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL ROLLUP (s.id)",
        # GROUP BY ALL over outputs that fix no key: what two rows may share,
        # an expression, a star that leaves the key out.
        "SELECT s.full_name, SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.id + 0 AS sid, SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.* EXCLUDE (id), SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.* REPLACE (0 AS id), SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        # A window sums across the groups GROUP BY ALL makes, too.
        "SELECT s.id, SUM(c.credits), SUM(SUM(c.credits)) OVER () "
        + THROUGH
        + "GROUP BY ALL",
        # A second fan-out the grouping does not fix.
        "SELECT s.id, SUM(c.credits) "
        + THROUGH
        + "JOIN student_clubs k ON k.student_id = s.id GROUP BY s.id",
        # No key on the pair: a membership may be listed twice.
        "SELECT s.id, SUM(cl.fee) FROM students s "
        "JOIN student_clubs k ON k.student_id = s.id "
        "JOIN clubs cl ON cl.id = k.club_id GROUP BY s.id",
        # An OR alternative holds for some rows, not all.
        "SELECT s.id, SUM(c.credits) FROM students s "
        "JOIN student_courses sc ON sc.student_id = s.id "
        "JOIN courses c ON c.id = sc.course_id OR c.id = 0 GROUP BY s.id",
        # USING by a column students lacks compares nothing.
        "SELECT s.id, SUM(c.credits) FROM students s "
        "JOIN student_courses sc USING (student_id) "
        "JOIN courses c ON c.id = sc.course_id GROUP BY s.id",
        "SELECT o.id, SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id GROUP BY o.id",
        # A window sums across the groups: one order, two items, twice.
        "SELECT oi.id, o.total, SUM(o.total) OVER () AS t FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id GROUP BY oi.id, o.total",
        # The rows an ANTI join keeps fail its condition: oi.id = 1 fixes nothing.
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id "
        "ANTI JOIN orders x ON x.id = oi.order_id AND oi.id = 1 GROUP BY oi.order_id",
        # Renamed columns: this oi.id is the quantity, no key at all.
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "JOIN order_items AS oi(qty, order_id, id) ON oi.order_id = o.id "
        "GROUP BY oi.id",
    ],
)
def test_a_total_that_repeats_rows_is_still_blocked(
    school: OBQCValidator, sql: str
) -> None:
    assert _fan_traps(school, sql)
    assert not school.validate(sql, dialect="duckdb").is_valid


def test_the_suggestion_names_the_key_to_group_by(school: OBQCValidator) -> None:
    (finding,) = _fan_traps(
        school, "SELECT c.title, SUM(s.tuition) " + THROUGH + "GROUP BY c.title"
    )
    assert "student_courses links students to courses many to many" in (
        finding.suggestion or ""
    )
    assert "GROUP BY student_courses.course_id" in (finding.suggestion or "")
    # Without a key on the pair, grouping cannot fix it: aggregate first.
    (finding,) = _fan_traps(
        school,
        "SELECT cl.id, SUM(s.tuition) FROM students s "
        "JOIN student_clubs k ON k.student_id = s.id "
        "JOIN clubs cl ON cl.id = k.club_id GROUP BY cl.id",
    )
    assert "No grouping keeps each" in (finding.suggestion or "")
    assert "GROUP BY" not in (finding.suggestion or "")


def test_a_bridge_of_three_keys_has_no_pair_key_unless_its_key_is_a_pair() -> None:
    def three(primary: list[str]) -> TableInfo:
        return _table(
            "enrolments",
            ["student_id", "course_id", "club_id"],
            pk=primary,
            fks=[
                _fk("student_id", "students"),
                _fk("course_id", "courses"),
                _fk("club_id", "clubs"),
            ],
        )

    def suggestion(table: TableInfo, by: str) -> str:
        validator = OBQCValidator()
        validator.load_ontology(
            _ontology([STUDENTS, COURSES, CLUBS, table]).graph,
            "http://example.com/ontology/",
        )
        (finding,) = _fan_traps(
            validator,
            "SELECT cl.id, SUM(s.tuition) FROM students s "
            f"JOIN enrolments e ON e.student_id = s.id JOIN {by} GROUP BY cl.id",
        )
        return finding.suggestion or ""

    # Keyed by all three: a student comes once per course in a club.
    every = three(["student_id", "course_id", "club_id"])
    assert _bridges([every])["enrolments"][1] is False
    assert "No grouping keeps each" in suggestion(
        every, "clubs cl ON cl.id = e.club_id"
    )
    # Keyed by the student and the course: per course, not per club.
    pair = three(["student_id", "course_id"])
    assert "GROUP BY enrolments.course_id" in suggestion(
        pair, "clubs cl ON cl.id = e.club_id"
    )


def test_the_advice_follows_the_key_the_query_joins_by() -> None:
    # Two keys to students: the student's own, in the pair key, and the
    # mentor's, beside it. Joined by mentor_id, two students sharing a mentor
    # count the mentor twice per course: grouping by course is no help.
    mentored = _table(
        "student_courses",
        ["student_id", "course_id", "mentor_id"],
        pk=["student_id", "course_id"],
        fks=[
            _fk("student_id", "students"),
            _fk("course_id", "courses"),
            _fk("mentor_id", "students"),
        ],
    )
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([STUDENTS, COURSES, mentored]).graph, "http://example.com/ontology/"
    )
    sql = (
        "SELECT c.id, SUM(s.tuition) FROM students s "
        "JOIN student_courses sc ON sc.{} = s.id "
        "JOIN courses c ON c.id = sc.course_id GROUP BY c.id"
    )
    (finding,) = _fan_traps(validator, sql.format("mentor_id"))
    assert "No grouping keeps each" in (finding.suggestion or "")
    assert "GROUP BY" not in (finding.suggestion or "")
    result = validator.validate(sql.format("mentor_id"), dialect="duckdb")
    assert all("_via" not in f for f in result.fan_trap_findings)
    # By student_id the grouping keeps each student once per course.
    assert _fan_traps(validator, sql.format("student_id")) == []


def test_the_advice_needs_a_key_the_join_compares_in_full(
    school: OBQCValidator,
) -> None:
    # OR s.id = 0: student 0 joins every enrolment, so no grouping helps.
    (finding,) = _fan_traps(
        school,
        "SELECT c.id, SUM(s.tuition) FROM students s "
        "JOIN student_courses sc ON sc.student_id = s.id OR s.id = 0 "
        "JOIN courses c ON c.id = sc.course_id GROUP BY c.id",
    )
    assert "No grouping keeps each" in (finding.suggestion or "")
    assert "GROUP BY" not in (finding.suggestion or "")


def test_the_advice_names_the_bridges_own_column() -> None:
    # Two keys to courses, the pair key by course_id. Joined by the alternate,
    # courses.id would count a student once per shared alternate; the
    # bridge's course_id is right however courses is joined.
    alternate = _table(
        "enrollments",
        ["student_id", "course_id", "alternate_course_id"],
        pk=["student_id", "course_id"],
        fks=[
            _fk("student_id", "students"),
            _fk("course_id", "courses"),
            _fk("alternate_course_id", "courses"),
        ],
    )
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([STUDENTS, COURSES, alternate]).graph, "http://example.com/ontology/"
    )
    joined = (
        "FROM students s JOIN enrollments e ON e.student_id = s.id "
        "JOIN courses c ON c.id = e.alternate_course_id "
    )
    (finding,) = _fan_traps(
        validator, "SELECT c.id, SUM(s.tuition) " + joined + "GROUP BY c.id"
    )
    assert "GROUP BY enrollments.course_id" in (finding.suggestion or "")
    # Followed, the advice passes.
    assert (
        _fan_traps(
            validator,
            "SELECT e.course_id, SUM(s.tuition) " + joined + "GROUP BY e.course_id",
        )
        == []
    )


def test_a_key_longer_than_the_pair_is_no_pair_key() -> None:
    # (student_id, course_id, version): a pair once per version. Grouping by
    # the course does not help, so the suggestion does not offer it.
    versioned = _table(
        "student_courses",
        ["student_id", "course_id", "version"],
        pk=["student_id", "course_id", "version"],
        fks=[_fk("student_id", "students"), _fk("course_id", "courses")],
    )
    assert _bridges([versioned]) == {
        "student_courses": (("students", "courses"), False, False)
    }
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([STUDENTS, COURSES, versioned]).graph, "http://example.com/ontology/"
    )
    sql = "SELECT c.id, SUM(s.tuition) " + THROUGH + "GROUP BY c.id"
    (finding,) = _fan_traps(validator, sql)
    assert "No grouping keeps each" in (finding.suggestion or "")
    assert "GROUP BY" not in (finding.suggestion or "")


# --- The rule on its own -------------------------------------------------------------


def _kind(data_type: str) -> str:
    return "text" if data_type.upper().startswith("VARCHAR") else "exact"


def _catalog(node: Any, stars_known: bool = True) -> Keyed | None:
    table = {t.name: t for t in SCHOOL}.get(node.name)
    if table is None:
        return None
    columns = tuple(c.name.lower() for c in table.columns)
    return Keyed(
        tuple(k.lower() for k in table.primary_keys),
        columns,
        tuple(_kind(c.data_type) for c in table.columns),
        len(columns) if stars_known else None,
        columns if stars_known else None,
    )


def _kept(sql: str, dialect: str = "duckdb", stars_known: bool = True) -> set[str]:
    select = sqlglot.parse_one(sql, dialect=dialect)
    assert isinstance(select, sqlglot.exp.Select)
    return kept_once(select, lambda node: _catalog(node, stars_known))


def test_an_outer_join_carries_what_is_known_toward_its_nulls_only() -> None:
    # The equality written either way round.
    assert "orders" in _kept(
        "SELECT oi.id, SUM(o.total) FROM orders o "
        "LEFT JOIN order_items oi ON o.id = oi.order_id GROUP BY oi.id"
    )
    # RIGHT JOIN keeps the bridge: from its course_id to the course.
    right = (
        "SELECT sc.course_id, SUM(s.tuition) FROM courses c "
        "RIGHT JOIN student_courses sc ON sc.course_id = c.id "
        "JOIN students s ON s.id = sc.student_id GROUP BY {}"
    )
    assert "students" in _kept(right.format("sc.course_id"))
    # Grouped by the course, the enrolments of courses that do not exist meet
    # in one NULL group, where a student may come twice.
    assert "students" not in _kept(
        right.format("c.id").replace("sc.course_id,", "c.id,")
    )


@pytest.mark.parametrize(
    ("sql", "kept"),
    [
        # A row meets one row of these at most, or is only tested.
        (
            "SELECT s.id, SUM(c.credits) "
            + THROUGH
            + "ANTI JOIN clubs k ON k.id = s.id GROUP BY s.id",
            {"courses", "student_courses"},
        ),
        (
            "SELECT s.id, SUM(c.credits) "
            + THROUGH
            + "SEMI JOIN clubs k ON k.id = s.id GROUP BY s.id",
            {"courses", "student_courses"},
        ),
        # But several rows before it may meet one row of its own: a course.
        (
            "SELECT s.id, SUM(c.credits) FROM students s "
            "JOIN student_courses sc ON sc.student_id = s.id "
            "ASOF JOIN courses c ON c.id = sc.course_id AND c.credits >= 0 "
            "GROUP BY s.id",
            {"student_courses"},
        ),
    ],
)
def test_a_join_of_one_match_repeats_nothing_before_it(
    sql: str, kept: set[str]
) -> None:
    assert _kept(sql) == kept


def test_a_window_reading_no_measured_table_changes_nothing() -> None:
    assert "courses" in _kept(
        "SELECT s.id, SUM(c.credits), ROW_NUMBER() OVER (ORDER BY s.id) "
        + THROUGH
        + "GROUP BY s.id"
    )
    assert "courses" not in _kept(
        "SELECT s.id, SUM(c.credits), SUM(SUM(c.credits)) OVER () "
        + THROUGH
        + "GROUP BY s.id"
    )


def test_a_grouping_key_may_be_a_position_or_an_output_name() -> None:
    assert "courses" in _kept("SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY 1")
    assert "courses" in _kept(
        "SELECT s.id AS sid, SUM(c.credits) " + THROUGH + "GROUP BY sid"
    )
    # Behind a star a position's place is open: here 2 is the orders'
    # total, not oi.id.
    for star in ("o.*", "(o.*)", "((o.*))"):
        assert "orders" not in _kept(
            f"SELECT {star}, oi.id AS x, SUM(o.total) FROM orders o "
            "JOIN order_items oi ON oi.order_id = o.id GROUP BY o.id, o.total, 2"
        ), star
    # An expression fixes no column.
    assert "courses" not in _kept(
        "SELECT s.id + 0, SUM(c.credits) " + THROUGH + "GROUP BY s.id + 0"
    )


@pytest.mark.parametrize(
    "sql",
    [
        # A FULL join carries nothing either way.
        "SELECT s.id, SUM(c.credits) FROM students s "
        "FULL JOIN student_courses sc ON sc.student_id = s.id "
        "FULL JOIN courses c ON c.id = sc.course_id GROUP BY s.id",
        # A CTE, a derived table, a table the catalog lacks.
        "WITH x AS (SELECT * FROM courses) SELECT s.id, SUM(x.credits) "
        "FROM students s JOIN student_courses sc ON sc.student_id = s.id "
        "JOIN x ON x.id = sc.course_id GROUP BY s.id",
        "SELECT s.id, SUM(d.credits) FROM students s "
        "JOIN student_courses sc ON sc.student_id = s.id "
        "JOIN (SELECT * FROM courses) d ON d.id = sc.course_id GROUP BY s.id",
        "SELECT s.id, SUM(u.n) FROM students s JOIN unknown_t u ON u.id = s.id "
        "GROUP BY s.id",
        # Joins that match rows by other rules than every row's equality.
        "SELECT s.id, SUM(c.credits) FROM students s "
        "JOIN student_courses sc ON sc.student_id = s.id "
        "ASOF RIGHT JOIN courses c ON c.id = sc.course_id AND c.credits >= 0 "
        "GROUP BY s.id",
        "SELECT s.id, SUM(c.credits) FROM students s POSITIONAL JOIN courses c "
        "GROUP BY s.id",
    ],
)
def test_what_is_not_certain_keeps_nothing(sql: str) -> None:
    assert _kept(sql) == set()


def test_without_group_by_every_row_is_one_group() -> None:
    """An aggregate with no GROUP BY: a table's own key has to fix the rest."""
    # A bridge row is one student and one course: no join repeats it. A
    # course is repeated once per student taking it.
    assert _kept("SELECT SUM(c.credits) " + THROUGH) == {"student_courses"}
    # One order line, by its key: its order is counted once.
    assert "orders" in _kept(
        "SELECT SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id WHERE oi.id = 5"
    )
    # Any other filter keeps several lines per order.
    assert "orders" not in _kept(
        "SELECT SUM(o.total) FROM orders o "
        "JOIN order_items oi ON oi.order_id = o.id WHERE oi.qty = 5"
    )
    # No aggregate, no groups; nor a window aggregate, which keeps every row.
    assert (
        _kept(
            "SELECT SUM(o.total) OVER () FROM orders o "
            "JOIN order_items oi ON oi.order_id = o.id WHERE oi.id = 5"
        )
        == set()
    )
    assert (
        _kept(
            "SELECT o.total FROM orders o JOIN order_items oi "
            "ON oi.order_id = o.id WHERE oi.id = 5"
        )
        == set()
    )


@pytest.mark.parametrize(
    ("condition", "outer_join"),
    [
        # The latest line of each order, by a correlated subquery.
        (
            "oi.id = (SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = o.id)",
            True,
        ),
        # ... reading the line's own join column, written the other way round.
        # An outer join's condition carries values from the side it keeps
        # only, so there it is not judged.
        (
            "(SELECT MAX(i2.id) FROM order_items i2 "
            "WHERE i2.order_id = oi.order_id) = oi.id",
            False,
        ),
        # One line for the whole query.
        ("oi.id = (SELECT MIN(id) FROM order_items)", True),
    ],
)
def test_a_scalar_subquery_fixes_one_row_per_value_it_reads(
    condition: str, outer_join: bool
) -> None:
    joins = [
        f"JOIN order_items oi ON oi.order_id = o.id WHERE {condition}",
        f"JOIN order_items oi ON oi.order_id = o.id AND {condition}",
    ]
    if outer_join:
        joins.append(f"LEFT JOIN order_items oi ON oi.order_id = o.id AND {condition}")
    for where in joins:
        assert "orders" in _kept(f"SELECT SUM(o.total) FROM orders o {where}"), where
        assert "orders" in _kept(
            f"SELECT o.id, SUM(o.total) FROM orders o {where} GROUP BY o.id"
        ), where


@pytest.mark.parametrize(
    "condition",
    [
        # Two outer columns: one value per pair, which the key does not fix.
        "oi.id = (SELECT MAX(i2.id) FROM order_items i2 "
        "WHERE i2.order_id = o.id AND i2.qty = oi.qty)",
        # A column without a qualifier that no table of the subquery has.
        "oi.id = (SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = total)",
        # A table the catalog lacks: its columns are unknown.
        "oi.id = (SELECT MAX(id) FROM unknown_t WHERE order_id = o.id)",
        # A qualifier that names no table in sight.
        "oi.id = (SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = z.id)",
        # Not an equality with one value.
        "oi.id IN (SELECT MAX(i2.id) FROM order_items i2 GROUP BY i2.order_id)",
        # A column that is no key.
        "oi.qty = (SELECT MAX(i2.qty) FROM order_items i2 WHERE i2.order_id = o.id)",
    ],
)
def test_a_subquery_that_is_not_one_value_per_key_fixes_nothing(
    condition: str,
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o "
        f"JOIN order_items oi ON oi.order_id = o.id WHERE {condition}"
    )
    assert "orders" not in _kept(sql)


def test_an_outer_join_fixes_a_row_on_its_preserved_side_by_nothing() -> None:
    # The condition is on orders, which the LEFT JOIN keeps whatever it says.
    sql = (
        "SELECT SUM(o.total) FROM orders o LEFT JOIN order_items oi "
        "ON oi.order_id = o.id AND o.id = (SELECT MAX(id) FROM orders)"
    )
    assert "orders" not in _kept(sql)


def test_a_key_naming_no_table_of_the_select_fixes_nothing() -> None:
    # Only the bridge itself is kept: the finest grain, which no join repeats.
    assert _kept("SELECT SUM(c.credits) " + THROUGH + "GROUP BY x.id") == {
        "student_courses"
    }


def test_group_by_all_keys_are_its_plain_outputs() -> None:
    """Every dialect with GROUP BY ALL groups by the unaggregated outputs."""
    every = "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL"
    for dialect in ("duckdb", "snowflake", "databricks", "bigquery", "clickhouse"):
        assert "courses" in _kept(every, dialect=dialect), dialect
    # A bare star stands for every table's columns, where they are known --
    # and for none where they are not: it may leave out a key.
    star = "SELECT *, SUM(c.credits) " + THROUGH + "GROUP BY ALL"
    assert "courses" in _kept(star)
    assert "courses" not in _kept(star, stars_known=False)
    # ALL before keys is the set quantifier, not every output.
    assert (
        _kept("SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL s.id") == set()
    )
    # No output fixes a key: only the bridge, the finest grain, which no join
    # repeats -- as when an explicit key fixes nothing.
    for outputs in ("", "s.id + 0, "):
        assert _kept(f"SELECT {outputs}SUM(c.credits) " + THROUGH + "GROUP BY ALL") == {
            "student_courses"
        }


def _blocked_on_clickhouse(validator: OBQCValidator, sql: str) -> bool:
    result = validator.validate(sql, dialect="clickhouse")
    return not result.is_valid and any(
        i.issue_type == OBQCIssueType.FAN_TRAP_DETECTED for i in result.issues
    )


@pytest.mark.parametrize(
    "sql",
    [
        # ClickHouse's totals row sums over all students: Math counts twice.
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL WITH TOTALS",
        "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY s.id WITH TOTALS",
    ],
)
def test_with_totals_adds_a_row_over_every_group(
    school: OBQCValidator, sql: str
) -> None:
    assert _kept(sql, dialect="clickhouse") == set()
    assert _blocked_on_clickhouse(school, sql)


@pytest.mark.parametrize(
    "sql",
    [
        # ClickHouse reads student_id as the alias -- an aggregate, one group
        # -- before the bridge's column.
        "SELECT MAX(s.id) AS student_id, student_id AS sid, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL",
        "SELECT MAX(s.id) AS student_id, student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY 2",
        # Grouped by name there, by the bridge's column elsewhere.
        "SELECT s.full_name AS student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY student_id",
    ],
)
def test_a_name_that_is_also_an_alias_must_keep_rows_once_read_either_way(
    school: OBQCValidator, sql: str
) -> None:
    assert "courses" not in _kept(sql, dialect="clickhouse")
    assert _blocked_on_clickhouse(school, sql)


@pytest.mark.parametrize(
    "sql",
    [
        # A scalar WITH alias is read before the bridge's column: a constant.
        "WITH 0 AS student_id SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL",
        "WITH 0 AS student_id SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY student_id",
        # ... and reaches subqueries.
        "WITH 0 AS student_id SELECT * FROM (SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL)",
        # An equality over an alias's name compares the alias: 0 = 0 here.
        "SELECT 0 AS student_id, SUM(c.credits) "
        + THROUGH
        + "WHERE student_id = 0 GROUP BY ALL",
        "SELECT s.full_name AS student_id, SUM(c.credits) "
        + THROUGH
        + "WHERE student_id = 1 GROUP BY s.full_name",
    ],
)
def test_scalar_aliases_and_equalities_read_names_both_ways(
    school: OBQCValidator, sql: str
) -> None:
    inner = sqlglot.parse_one(sql, dialect="clickhouse")
    (select,) = [s for s in inner.find_all(sqlglot.exp.Select) if s.args.get("group")]
    assert "courses" not in kept_once(select, _catalog)
    assert _blocked_on_clickhouse(school, sql)


def test_a_scalar_alias_is_seen_only_where_its_with_reaches() -> None:
    # Inside the subquery's WITH only: the outer student_id is the bridge's.
    outer = (
        "SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "WHERE s.id IN (WITH 1 AS student_id SELECT student_id FROM student_courses) "
        "GROUP BY student_id"
    )
    assert "courses" in _kept(outer, dialect="clickhouse")
    # A WITH reaches its own query, the queries inside it, and a CTE's body.
    for sql in (
        "SELECT * FROM (WITH 0 AS student_id SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL)",
        "WITH 0 AS student_id, t AS (SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL) SELECT * FROM t",
        "WITH 0 AS student_id SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL UNION ALL SELECT 1, 2",
    ):
        select = next(
            s
            for s in sqlglot.parse_one(sql, dialect="clickhouse").find_all(
                sqlglot.exp.Select
            )
            if s.args.get("group")
        )
        assert "courses" not in kept_once(select, _catalog), sql


def test_the_query_around_a_subquery_with_its_own_with_passes(
    school: OBQCValidator,
) -> None:
    sql = (
        "SELECT student_id, SUM(c.credits) "
        + THROUGH
        + "WHERE s.id IN (WITH 1 AS student_id SELECT student_id FROM student_courses) "
        "GROUP BY student_id"
    )
    assert not _blocked_on_clickhouse(school, sql)


def test_a_row_generator_multiplies_rows_before_grouping(
    school: OBQCValidator,
) -> None:
    # Every row twice, so each course twice per student: sums double.
    sql = (
        "SELECT s.id, SUM(c.credits) "
        + THROUGH
        + "WHERE arrayJoin([1, 2]) > 0 GROUP BY s.id"
    )
    assert _kept(sql, dialect="clickhouse") == set()
    assert _blocked_on_clickhouse(school, sql)
    # A generator inside a subquery multiplies that subquery's rows only.
    sql = (
        "SELECT s.id, SUM(c.credits) "
        + THROUGH
        + "WHERE s.id IN (SELECT arrayJoin([1, 2])) GROUP BY s.id"
    )
    assert "courses" in _kept(sql, dialect="clickhouse")


def test_an_alias_naming_nothing_the_query_reads_changes_nothing() -> None:
    for sql in (
        "WITH 0 AS zero SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY ALL",
        "SELECT s.id, SUM(c.credits) AS credits_total "
        + THROUGH
        + "WHERE sc.student_id = 1 GROUP BY s.full_name",
    ):
        assert "courses" in _kept(sql, dialect="clickhouse"), sql


def test_a_name_read_either_way_as_the_same_student_passes(
    school: OBQCValidator,
) -> None:
    # The bridge's student_id or s.id: equal by the join, one student either way.
    for sql in (
        "SELECT s.id AS student_id, SUM(c.credits) " + THROUGH + "GROUP BY student_id",
        "SELECT s.id AS student_id, student_id AS sid, SUM(c.credits) "
        + THROUGH
        + "GROUP BY ALL",
    ):
        for dialect in ("clickhouse", "duckdb"):
            assert "courses" in _kept(sql, dialect=dialect), (sql, dialect)
        assert not _blocked_on_clickhouse(school, sql), sql


def test_mysqls_with_rollup_adds_groups_too() -> None:
    sql = "SELECT s.id, SUM(c.credits) " + THROUGH + "GROUP BY s.id WITH ROLLUP"
    assert _kept(sql, dialect="mysql") == set()


# --- Through the tools ---------------------------------------------------------------


@pytest.fixture
def school_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    import duckdb

    path = tmp_path / "school.duckdb"
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE students (id INTEGER PRIMARY KEY, full_name VARCHAR, "
        "tuition INTEGER)"
    )
    con.execute(
        "CREATE TABLE courses (id INTEGER PRIMARY KEY, title VARCHAR, credits INTEGER)"
    )
    con.execute(
        "CREATE TABLE student_courses (student_id INTEGER REFERENCES students(id), "
        "course_id INTEGER REFERENCES courses(id), PRIMARY KEY (student_id, course_id))"
    )
    con.execute("INSERT INTO students VALUES (1, 'Ada', 100), (2, 'Bo', 200)")
    con.execute("INSERT INTO courses VALUES (10, 'Math', 5), (11, 'Art', 3)")
    con.execute("INSERT INTO student_courses VALUES (1, 10), (1, 11), (2, 10)")
    con.close()
    fresh = ServerState()
    monkeypatch.setattr(state_module, "_server_state", fresh)
    monkeypatch.setattr(main_module, "_server_state", fresh)
    for module in ("src.paths", "src.handlers.ontology_validation"):
        monkeypatch.setattr(f"{module}.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "detect_workspace", lambda _cid: None)
    monkeypatch.setenv("AUTO_GRAPHRAG", "false")
    monkeypatch.delenv("OBA_DATABASES", raising=False)
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    yield tmp_path
    fresh.cleanup()


def _data(result: Any) -> Any:
    return result.data if not isinstance(result.data, str) else json.loads(result.data)


async def test_through_the_tools(school_db: Path) -> None:
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        text = (
            connected.data
            if isinstance(connected.data, str)
            else json.dumps(connected.data)
        )
        match = re.search(r"(ob_[a-z0-9]{6})", text)
        assert match
        on = {"connection": match.group(1)}

        found = _data(
            await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        )
        assert found["bridge_tables"] == [
            {
                "table": "student_courses",
                "connects": ["students", "courses"],
                "pairs_unique": True,
            }
        ]
        await client.call_tool("generate_ontology", {**on, "schema_name": "main"})

        async def run(sql: str) -> Any:
            return _data(
                await client.call_tool(
                    "execute_sql_query",
                    {**on, "checklist_completed": True, "sql_query": sql},
                )
            )

        through = (
            "FROM main.students s JOIN main.student_courses sc ON sc.student_id = s.id "
            "JOIN main.courses c ON c.id = sc.course_id "
        )
        per_student = await run(
            "SELECT s.id, SUM(c.credits) AS credits " + through + "GROUP BY s.id "
            "ORDER BY s.id"
        )
        assert per_student["success"] is True, per_student
        # Ada takes Math and Art, Bo takes Math: right, not inflated.
        assert [row["credits"] for row in per_student["data"]] == [8, 5]
        # The same, grouped by every output.
        every_output = await run(
            "SELECT s.id, SUM(c.credits) AS credits " + through + "GROUP BY ALL "
            "ORDER BY s.id"
        )
        assert every_output["success"] is True, every_output
        assert [row["credits"] for row in every_output["data"]] == [8, 5]
        by_name = await run(
            "SELECT s.full_name, SUM(c.credits) AS credits " + through + "GROUP BY ALL"
        )
        assert by_name["success"] is False  # two students may share a name

        total = await run("SELECT SUM(s.tuition) AS t " + through)
        assert total["success"] is False  # Ada's tuition would count twice
        assert any("GROUP BY" in issue for issue in total["obqc_issues"])


def test_a_table_without_a_key_is_never_one_row_per_group() -> None:
    from src.group_grain import one_row_per_group

    def parse(sql: str) -> Any:
        return sqlglot.parse_one(sql, dialect="duckdb")

    # student_clubs has no key: grouped by its columns, a row may still repeat.
    sql = (
        "SELECT m.student_id, m.club_id, SUM(DISTINCT k.fee) FROM student_clubs m "
        "JOIN clubs k ON k.id = m.club_id GROUP BY m.student_id, m.club_id"
    )
    assert one_row_per_group(parse(sql), _catalog) == {"clubs"}
    # ... but it cannot make a grouped order more than one row.
    sql = (
        "SELECT s.id, SUM(DISTINCT s.tuition) FROM students s "
        "JOIN student_clubs m ON m.student_id = s.id GROUP BY s.id"
    )
    assert one_row_per_group(parse(sql), _catalog) == {"students"}
    # And kept_once still settles nothing where a table has no key.
    assert _kept(sql) == set()


# --- Review of the scalar-subquery rule ------------------------------------------


def test_an_aliased_table_is_named_by_its_alias_inside_the_subquery() -> None:
    """``order_items`` inside ``FROM order_items i2`` is the outer table.

    Taken for the inner one, the subquery looked as if it read one outer
    column, and an order repeated once per quantity was taken as kept once.
    """
    sql = (
        "SELECT SUM(o.total) FROM orders o "
        "JOIN order_items ON order_items.order_id = o.id "
        "WHERE order_items.id = (SELECT MAX(i2.id) FROM order_items i2 "
        "WHERE i2.order_id = o.id AND i2.qty = order_items.qty)"
    )
    assert "orders" not in _kept(sql)


def test_an_inner_alias_shadows_the_outer_one() -> None:
    # Inside the subquery "o" is its own order_items: one outer column read.
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        "ON oi.order_id = o.id WHERE oi.id = (SELECT MAX(o.id) "
        "FROM order_items o WHERE o.order_id = oi.order_id)"
    )
    assert "orders" in _kept(sql)


def test_an_outer_column_read_two_queries_down_counts() -> None:
    # Two outer columns, one of them read from a nested subquery.
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        "ON oi.order_id = o.id WHERE oi.id = (SELECT MAX(i2.id) "
        "FROM order_items i2 WHERE i2.order_id = o.id AND i2.qty = "
        "(SELECT MAX(i3.qty) FROM order_items i3 WHERE i3.id = oi.qty))"
    )
    assert "orders" not in _kept(sql)


TEXT_KEYS = {
    "orders": Keyed(("id",), ("id", "total"), ("exact", "exact")),
    # A key held as text: '1' and '01' are two keys, and equal to 1 both.
    "order_items": Keyed(
        ("id",), ("id", "order_id", "qty"), ("text", "exact", "exact")
    ),
}


def _kept_text_keys(sql: str) -> set[str]:
    select = sqlglot.parse_one(sql, dialect="duckdb")
    assert isinstance(select, sqlglot.exp.Select)
    return kept_once(select, lambda node: TEXT_KEYS.get(node.name))


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("'5'", True),
        ("5", False),
        ("(SELECT 1)", False),
        ("(SELECT '1')", True),
        ("(SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = o.id)", True),
        ("(SELECT MAX(i2.qty) FROM order_items i2 WHERE i2.order_id = o.id)", False),
    ],
)
def test_a_key_is_fixed_only_by_a_value_of_its_own_kind(value: str, kept: bool) -> None:
    """A comparison that casts the key can match several keys to one value."""
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        f"ON oi.order_id = o.id WHERE oi.id = {value}"
    )
    assert ("orders" in _kept_text_keys(sql)) is kept


def test_a_column_of_unknown_kind_is_fixed_by_nothing() -> None:
    unknown = {
        "orders": Keyed(("id",), ("id", "total")),
        "order_items": Keyed(("id",), ("id", "order_id")),
    }
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        "ON oi.order_id = o.id WHERE oi.id = 5"
    )
    select = sqlglot.parse_one(sql, dialect="duckdb")
    assert "orders" not in kept_once(select, lambda node: unknown.get(node.name))


@pytest.mark.parametrize(
    "condition",
    [
        "oi.id = (SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = o.id)",
        "oi.id = 5",
    ],
)
def test_a_right_join_fixes_its_other_side_as_a_left_join_does(condition: str) -> None:
    for sql in (
        "SELECT SUM(o.total) FROM orders o LEFT JOIN order_items oi "
        f"ON oi.order_id = o.id AND {condition}",
        "SELECT SUM(o.total) FROM order_items oi RIGHT JOIN orders o "
        f"ON oi.order_id = o.id AND {condition}",
    ):
        assert "orders" in _kept(sql), sql
    # On the side a RIGHT JOIN keeps, the condition narrows nothing.
    sql = (
        "SELECT SUM(o.total) FROM order_items oi RIGHT JOIN orders o "
        "ON oi.order_id = o.id AND o.id = (SELECT MAX(id) FROM orders)"
    )
    assert "orders" not in _kept(sql)


def test_a_filter_written_into_its_join_still_pins_one_row(
    school: OBQCValidator,
) -> None:
    """Across a LEFT JOIN the relation is written in, its filter in the ON."""
    pinned = (
        "SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN (SELECT * FROM order_items WHERE id = 5) i ON i.order_id = o.id"
    )
    assert school.validate(pinned, dialect="duckdb").is_valid
    # Filtered on another column, each order is repeated once per line.
    filtered = pinned.replace("WHERE id = 5", "WHERE qty > 5")
    assert not school.validate(filtered, dialect="duckdb").is_valid


@pytest.mark.parametrize(
    "inner",
    [
        # A line correlated to itself, under the name the reader gives orders.
        "SELECT * FROM order_items o WHERE o.id = "
        "(SELECT MAX(x.id) FROM order_items x WHERE x.order_id = o.id)",
        # ... and with a subquery relation under the reader's name for lines.
        "SELECT * FROM order_items z WHERE z.id = "
        "(SELECT MAX(i.id) FROM order_items i WHERE i.order_id = z.id)",
    ],
)
def test_a_correlated_filter_written_in_reads_its_own_table(
    school: OBQCValidator, inner: str
) -> None:
    """Read as the reader's o.id, the filter looked like one line per order."""
    sql = (
        f"WITH order_items AS ({inner}) SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id"
    )
    assert not school.validate(sql, dialect="duckdb").is_valid


@pytest.mark.parametrize(
    "inner",
    [
        # id is the lines' qty here: the column list renames by position.
        "SELECT t.order_id FROM order_items AS t(real_id, order_id, id) "
        "WHERE t.id = 10",
        # The WHERE after a SEMI join reads the enclosing r, the line.
        "SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
        "FROM order_items x SEMI JOIN orders r ON r.id = x.order_id "
        "WHERE x.qty = r.qty)",
        # A LATERAL relation and an UNNEST read the r before them, the line.
        "SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
        "FROM order_items x JOIN LATERAL (SELECT r.qty AS qty) r "
        "ON x.qty = r.qty)",
        "SELECT * FROM order_items r WHERE r.id = (SELECT MAX(x.id) "
        "FROM order_items x JOIN UNNEST([r.qty]) AS r(qty) ON x.qty = r.qty)",
    ],
)
def test_a_filter_written_in_keeps_what_its_names_read(
    school: OBQCValidator, inner: str
) -> None:
    """Neither filter fixes one line per order; written in, both seemed to."""
    sql = (
        f"WITH order_items AS ({inner}) SELECT SUM(o.total) FROM orders o "
        "LEFT JOIN order_items i ON i.order_id = o.id"
    )
    assert not school.validate(sql, dialect="duckdb").is_valid


@pytest.mark.parametrize("join", ["LEFT JOIN", "JOIN"])
def test_a_relation_that_repeats_its_rows_proves_nothing_by_its_filter(
    school: OBQCValidator, join: str
) -> None:
    """UNNEST in an output returns the one line twice: each order twice."""
    sql = (
        "WITH order_items AS (SELECT order_id, UNNEST([1, 2]) AS tag "
        "FROM order_items WHERE id = 1) SELECT SUM(o.total) FROM orders o "
        f"{join} order_items i ON i.order_id = o.id"
    )
    assert not school.validate(sql, dialect="duckdb").is_valid


PINNED = "FROM orders o JOIN order_items oi ON oi.order_id = o.id WHERE oi.id = 5"


@pytest.mark.parametrize(
    ("sql", "dialect"),
    [
        # Summed once, then emitted twice (ProjectSet above Aggregate).
        (f"SELECT SUM(o.total), generate_series(1, 2) {PINNED}", "postgres"),
        (f"SELECT SUM(o.total), UNNEST([1, 2]) {PINNED}", "duckdb"),
        (
            f"SELECT o.id, SUM(o.total), arrayJoin([1, 2]) {PINNED} GROUP BY o.id",
            "clickhouse",
        ),
        # Read after the aggregate, by HAVING, ORDER BY or another output.
        (
            f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} HAVING a = 1",
            "clickhouse",
        ),
        (
            f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} ORDER BY a",
            "clickhouse",
        ),
        (
            f"SELECT arrayJoin([1, 1]) AS a, a + 1 AS b, SUM(o.total) {PINNED}",
            "clickhouse",
        ),
        # A position before it, or past a star after it, is another output.
        (
            f"SELECT o.id, arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY 1",
            "clickhouse",
        ),
        (
            f"SELECT arrayJoin([1, 1]) AS a, o.*, SUM(o.total) {PINNED} "
            "GROUP BY o.id, 3",
            "clickhouse",
        ),
        # Another output, counted from the end or by a sign.
        (
            f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY -1",
            "clickhouse",
        ),
        (
            f"SELECT o.id, arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY +1",
            "clickhouse",
        ),
    ],
)
def test_a_generator_in_an_output_runs_after_the_aggregate(
    sql: str, dialect: str
) -> None:
    assert "orders" in _kept(sql, dialect=dialect)


@pytest.mark.parametrize(
    "sql",
    [
        # Inside an aggregate, every row of the query twice (6, not 3).
        f"SELECT SUM(o.total), SUM(arrayJoin([1, 2])) {PINNED}",
        # Grouped by its output: [1, 1] puts each row twice in one group.
        f"SELECT SUM(o.total) {PINNED} GROUP BY arrayJoin([1, 1])",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY a",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY 1",
        f"SELECT SUM(o.total) {PINNED} AND arrayJoin([1, 2]) > 0",
        # Read by its alias anywhere before the aggregate (ClickHouse 25.8:
        # 600 for 300): in any grouping key, through another alias, in
        # WHERE, inside an aggregate.
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY (a)",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY (1)",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY a + 0",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY (a, 1)",
        f"SELECT arrayJoin([1, 1]) AS a, a + 1 AS b, SUM(o.total) {PINNED} "
        "GROUP BY b",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} AND a = 1",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total * a) {PINNED}",
        # Behind a star, which ClickHouse expands first, any later position
        # may be it: 200 for 100.
        f"SELECT *, arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY o.id, 6",
        f"SELECT o.*, arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} "
        "GROUP BY o.id, 3",
        # So does a pattern, of every table or one, matching any number of
        # columns: o.COLUMNS('id|total') returns two, which puts the
        # generator at 3 (ClickHouse 25.8: 200 for 100).
        f"SELECT COLUMNS('id|total'), arrayJoin([1, 1]) AS a, SUM(o.total) "
        f"{PINNED} GROUP BY o.id, o.total, 3",
        f"SELECT o.COLUMNS('id|total'), arrayJoin([1, 1]) AS a, SUM(o.total) "
        f"{PINNED} GROUP BY o.id, o.total, 3",
        # Its position however written: signed, in hex or binary, or from
        # the end (ClickHouse 25.8: 200 for 100).
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY +1",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY (+1)",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY 0x1",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY 0b1",
        f"SELECT arrayJoin([1, 1]) AS a, SUM(o.total) {PINNED} GROUP BY -2",
    ],
)
def test_a_generator_the_aggregate_reads_repeats_its_rows(sql: str) -> None:
    assert _kept(sql, dialect="clickhouse") == set()


# --- Review round 2: exact numbers, renamed columns, unknown kinds ---------------

BIG_KEYS = {
    "orders": Keyed(("id",), ("id", "total"), ("exact", "exact")),
    # 9007199254740992 and 9007199254740993 are two keys and one double.
    "order_items": Keyed(
        ("id",), ("id", "order_id", "w"), ("exact", "exact", "approx")
    ),
}


def _kept_big_keys(sql: str, dialect: str = "duckdb") -> set[str]:
    select = sqlglot.parse_one(sql, dialect=dialect)
    assert isinstance(select, sqlglot.exp.Select)
    return kept_once(select, lambda node: BIG_KEYS.get(node.name), dialect)


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("9007199254740992", True),
        ("9007199254740992.0", True),
        ("9007199254740992e0", False),
        ("(SELECT MAX(i2.w) FROM order_items i2 WHERE i2.order_id = o.id)", False),
        ("(SELECT MAX(i2.id) FROM order_items i2 WHERE i2.order_id = o.id)", True),
    ],
)
def test_an_exact_key_is_fixed_by_no_approximate_number(value: str, kept: bool) -> None:
    """A double compares a BIGINT key by rounding it: two keys, one value."""
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        f"ON i.order_id = o.id WHERE i.id = {value}"
    )
    assert ("orders" in _kept_big_keys(sql)) is kept


def test_a_renamed_column_has_no_known_kind() -> None:
    """``AS x(qty, order_id, id)`` swaps names: x.id reads the number qty.

    Read by its name, x.id looked like the text key, and a number compared
    with a text key passed as fixing it.
    """
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        "ON oi.order_id = o.id WHERE oi.id = (SELECT MAX(x.id) "
        "FROM order_items AS x(qty, order_id, id) WHERE x.order_id = o.id)"
    )
    assert "orders" not in _kept_text_keys(sql)


def test_a_join_carries_nothing_between_columns_of_unknown_kind() -> None:
    """A line's key is (order_id, line_no): the join alone says which order."""
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items oi "
        "ON oi.order_id = o.id WHERE oi.line_no = 1"
    )
    select = sqlglot.parse_one(sql, dialect="duckdb")
    lines = Keyed(("order_id", "line_no"), ("order_id", "line_no"), ("exact", "exact"))
    for order_id_kind, kept in (("exact", True), ("", False), ("text", False)):
        catalog = {
            "orders": Keyed(("id",), ("id", "total"), (order_id_kind, "exact")),
            "order_items": lines,
        }
        found = kept_once(select, lambda node, c=catalog: c.get(node.name))
        assert ("orders" in found) is kept, order_id_kind


@pytest.mark.parametrize(
    ("value", "dialect", "kept"),
    [
        # 40 digits: DuckDB reads it as a double, which rounds two keys to one.
        ("9007199254740992.000000000000000000000000", "duckdb", False),
        ("9007199254740992.0", "duckdb", True),
        ("5.0", "postgres", True),
        # BigQuery and ClickHouse read a decimal point as a double.
        ("5.0", "bigquery", False),
        ("5.0", "clickhouse", False),
        # Not known how Dremio (written as Trino) reads it.
        ("5.0", "trino", False),
        # An integer of 19 digits may be read otherwise somewhere.
        ("9007199254740992000", "duckdb", False),
        ("9007199254740992", "bigquery", True),
    ],
)
def test_a_literal_is_exact_only_where_the_dialect_reads_it_so(
    value: str, dialect: str, kept: bool
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        f"ON i.order_id = o.id WHERE i.id = {value}"
    )
    assert ("orders" in _kept_big_keys(sql, dialect)) is kept


@pytest.mark.parametrize(
    ("sql_type", "kind"),
    [
        ("DOUBLE", "approx"),
        ("double precision", "approx"),
        ("Nullable(Float64)", "approx"),
        ("LowCardinality(Nullable(String))", "text"),
        ("NUMBER(12,2)", "exact(10,2)"),
        ("NUMBER(18,0)", "exact"),
        ("NUMBER(38, 0)", "exact(38,0)"),
        ("Decimal64(4)", "exact(14,4)"),
        ("Nullable(Decimal(38, 2))", "exact(36,2)"),
        ("INT(11)", "exact"),
        ("bigint unsigned", "exact"),
        ("character varying(50)", "text"),
        # A timestamp has no kind: a time zone can merge two of them.
        ("TIMESTAMP_NTZ(9)", ""),
        ("TIMESTAMP WITH TIME ZONE", ""),
        ("DateTime('Europe/Berlin')", ""),
        ("DATE", "date"),
        ("UUID", "uuid"),
        # A 128- or 256-bit integer proves no key.
        ("HUGEINT", ""),
        ("UHUGEINT", ""),
        ("Int256", ""),
        ("UBIGINT", "exact"),
        ("enum('a','b')", ""),
    ],
)
def test_a_column_kind_comes_from_its_sql_type(sql_type: str, kind: str) -> None:
    from src.obqc_validator import _sql_kind

    assert _sql_kind(sql_type) == kind


def test_a_double_named_like_a_count_is_an_approximate_number(
    tmp_path: Path,
) -> None:
    """The ontology writes ``last_item_number DOUBLE`` as xsd:integer.

    Compared with BIGINT keys it rounds 9007199254740992 and ...993 to one
    value: an order of 100 summed as 200. Read by its SQL type, the join
    fixes no line, and the total is blocked.
    """
    import duckdb

    from src.database_manager import DatabaseManager

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER, "
        "last_item_number DOUBLE)"
    )
    con.execute(
        "CREATE TABLE order_items (id BIGINT PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute("INSERT INTO orders VALUES (1, 100, 9007199254740992)")
    con.execute(
        "INSERT INTO order_items VALUES (9007199254740992, 1), (9007199254740993, 1)"
    )
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        "ON i.order_id = o.id AND i.id = o.last_item_number"
    )
    assert con.execute(sql).fetchone() == (200,)
    con.close()

    manager = DatabaseManager()
    assert manager.connect_duckdb(path)
    try:
        names = sorted(manager.get_tables("main"))
        tables = manager.analyze_tables(names, "main")
    finally:
        manager.disconnect()
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([tables[n] for n in names]).graph, "http://example.com/ontology/"
    )
    assert not validator.validate(sql, dialect="duckdb").is_valid


# --- Review round 4: undeclared SQL types, time zones ------------------------------


def _duckdb_ontology(path: str) -> Any:
    from src.database_manager import DatabaseManager

    manager = DatabaseManager()
    assert manager.connect_duckdb(path)
    try:
        names = sorted(manager.get_tables("main"))
        tables = manager.analyze_tables(names, "main")
    finally:
        manager.disconnect()
    return _ontology([tables[n] for n in names])


def test_a_column_without_a_stated_sql_type_takes_its_xsd_kind(
    tmp_path: Path,
) -> None:
    """An ontology may leave oba:sqlDataType out; OBQC then reads VARCHAR.

    That placeholder made the integer qty look like the text key it was
    compared with, and '1' and '01' both matched: an order of 100 summed as
    200. Without a stated SQL type, the XSD type (xsd:integer) gives the kind.
    """
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER)")
    con.execute(
        "CREATE TABLE order_items (id VARCHAR PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id), qty INTEGER)"
    )
    con.execute("INSERT INTO orders VALUES (1, 100)")
    con.execute("INSERT INTO order_items VALUES ('1', 1, 1), ('01', 1, 1)")
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i ON i.order_id = o.id "
        "WHERE i.id = (SELECT MAX(x.qty) FROM order_items x WHERE x.order_id = o.id)"
    )
    assert con.execute(sql).fetchone() == (200,)
    con.close()

    generator = _duckdb_ontology(path)
    graph, oba = generator.graph, generator.oba_ns
    (qty,) = [
        s
        for s in graph.subjects(oba.columnName, Literal("qty"))
        if str(graph.value(s, oba.tableName)) == "order_items"
    ]
    graph.remove((qty, oba.sqlDataType, None))
    validator = OBQCValidator()
    validator.load_ontology(graph, "http://example.com/ontology/")
    assert not validator.validate(sql, dialect="duckdb").is_valid


def test_a_timestamp_proves_no_key_across_time_zones(tmp_path: Path) -> None:
    """02:30 and 03:30 on 29 March 2026 in Berlin are one instant.

    A key of local timestamps compared with one that has a time zone may
    match two keys to one value; no timestamp fixes a key.
    """
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute("SET TimeZone = 'Europe/Berlin'")
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER, "
        "placed_at TIMESTAMPTZ)"
    )
    con.execute(
        "CREATE TABLE order_items (placed TIMESTAMP PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute(
        "INSERT INTO orders VALUES (1, 100, TIMESTAMPTZ '2026-03-29 03:30:00+02')"
    )
    con.execute(
        "INSERT INTO order_items VALUES "
        "(TIMESTAMP '2026-03-29 02:30:00', 1), (TIMESTAMP '2026-03-29 03:30:00', 1)"
    )
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        "ON i.order_id = o.id AND i.placed = o.placed_at"
    )
    assert con.execute(sql).fetchone() == (200,)
    con.close()

    validator = OBQCValidator()
    validator.load_ontology(
        _duckdb_ontology(path).graph, "http://example.com/ontology/"
    )
    assert not validator.validate(sql, dialect="duckdb").is_valid


@pytest.mark.parametrize(
    "condition",
    [
        "i.id = 'a'",
        "i.id = (SELECT MAX(x.id) FROM order_items x WHERE x.order_id = o.id "
        "AND x.id = 'a')",
        "i.id = o.last_code",
    ],
)
def test_duckdb_text_proves_no_key(tmp_path: Path, condition: str) -> None:
    """'a' and 'A' are two keys of a NOCASE column, and both equal 'a'.

    DuckDB checks the key byte for byte and compares by the collation, and
    its catalog says VARCHAR either way: on DuckDB text fixes no key.
    """
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER, "
        "last_code VARCHAR)"
    )
    con.execute(
        "CREATE TABLE order_items (id VARCHAR COLLATE NOCASE PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute("INSERT INTO orders VALUES (1, 100, 'a')")
    con.execute("INSERT INTO order_items VALUES ('a', 1), ('A', 1)")
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        f"ON i.order_id = o.id WHERE {condition}"
    )
    assert con.execute(sql).fetchone() == (200,)
    con.close()

    validator = OBQCValidator()
    validator.load_ontology(
        _duckdb_ontology(path).graph, "http://example.com/ontology/"
    )
    assert not validator.validate(sql, dialect="duckdb").is_valid


def test_text_proves_a_key_where_the_index_compares_alike(tmp_path: Path) -> None:
    """PostgreSQL and MySQL keep a key unique under the column's own equality."""
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER)")
    con.execute(
        "CREATE TABLE order_items (id VARCHAR PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.close()
    validator = OBQCValidator()
    validator.load_ontology(
        _duckdb_ontology(path).graph, "http://example.com/ontology/"
    )
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        "ON i.order_id = o.id WHERE i.id = 'a'"
    )
    assert validator.validate(sql, dialect="postgresql").is_valid
    assert not validator.validate(sql, dialect="duckdb").is_valid


def test_a_collated_grouping_key_fixes_nothing(tmp_path: Path) -> None:
    """GROUP BY a NOCASE column puts 'a' and 'A' in one group.

    The subquery tells them apart by encode(): one line per code, two per
    group, and the order counted twice. Neither the grouping key nor the
    outer text the subquery reads fixes a line.
    """
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER)")
    con.execute(
        "CREATE TABLE order_items (id INTEGER PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id), code VARCHAR COLLATE NOCASE)"
    )
    con.execute("INSERT INTO orders VALUES (1, 100)")
    con.execute("INSERT INTO order_items VALUES (1, 1, 'a'), (2, 1, 'A')")
    sql = (
        "SELECT i.code, SUM(o.total) FROM orders o JOIN order_items i "
        "ON i.order_id = o.id WHERE i.id = (SELECT MAX(i2.id) FROM order_items i2 "
        "WHERE encode(i2.code) = encode(i.code)) GROUP BY i.code"
    )
    assert [row[1] for row in con.execute(sql).fetchall()] == [200]
    con.close()

    validator = OBQCValidator()
    validator.load_ontology(
        _duckdb_ontology(path).graph, "http://example.com/ontology/"
    )
    for dialect in ("duckdb", "postgresql"):
        assert not validator.validate(sql, dialect=dialect).is_valid, dialect


@pytest.mark.parametrize(
    "condition",
    [
        "i.id = o.last_item",
        "i.id = (SELECT MAX(x.last_item) FROM orders x WHERE x.id = o.id)",
    ],
)
def test_signed_and_unsigned_128_bit_keys_meet_as_doubles(
    tmp_path: Path, condition: str
) -> None:
    """A HUGEINT and a UHUGEINT compare as DOUBLE: two keys, one value.

    Discovery used to report both as INTEGER; it reads DuckDB's own names.
    """
    import duckdb

    path = str(tmp_path / "shop.duckdb")
    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER, "
        "last_item UHUGEINT)"
    )
    con.execute(
        "CREATE TABLE order_items (id HUGEINT PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute("INSERT INTO orders VALUES (1, 100, 9007199254740992)")
    con.execute(
        "INSERT INTO order_items VALUES (9007199254740992, 1), (9007199254740993, 1)"
    )
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_items i "
        f"ON i.order_id = o.id WHERE {condition}"
    )
    assert con.execute(sql).fetchone() == (200,)
    con.close()

    generator = _duckdb_ontology(path)
    types = {
        str(t) for t in generator.graph.objects(None, generator.oba_ns.sqlDataType)
    }
    assert {"HUGEINT", "UHUGEINT"} <= types
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    assert not validator.validate(sql, dialect="duckdb").is_valid


def test_duckdb_discovery_renames_only_the_128_bit_integers(tmp_path: Path) -> None:
    """Other DuckDB names read to the ontology's type rules as other things.

    STRUCT and MAP as composite columns whose extracted numbers could not be
    summed, arrays as additive numbers, UTINYINT as xsd:byte, too narrow
    for 255. Those keep the names reflection gives them.
    """
    import duckdb
    from rdflib.namespace import XSD

    path = str(tmp_path / "readings.duckdb")
    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE readings (id INTEGER PRIMARY KEY, quantity STRUCT(n INTEGER), "
        "metrics MAP(VARCHAR, INTEGER), counts INTEGER[], pair DOUBLE[2], "
        "small UTINYINT, big HUGEINT)"
    )
    con.close()
    generator = _duckdb_ontology(path)
    graph, oba = generator.graph, generator.oba_ns

    def column(name: str) -> Any:
        (subject,) = graph.subjects(oba.columnName, Literal(name))
        return subject

    assert str(graph.value(column("big"), oba.sqlDataType)) == "HUGEINT"
    for array in ("counts", "pair"):
        assert str(graph.value(column(array), oba.measureType)) != "additive", array
    assert graph.value(column("small"), RDFS.range) != XSD.byte

    validator = OBQCValidator()
    validator.load_ontology(graph, "http://example.com/ontology/")
    for sql in (
        "SELECT SUM(struct_extract(quantity, 'n')) FROM readings",
        "SELECT SUM(metrics['units']) FROM readings",
    ):
        assert validator.validate(sql, dialect="duckdb").is_valid, sql


# --- Ontologies from before discovery kept the 128-bit integers' names -----------

WIDE_SQL = (
    "SELECT SUM(o.total) FROM main.orders o JOIN main.order_items i "
    "ON i.order_id = o.id WHERE i.id = o.last_item"
)


def _wide_shop(path: str) -> None:
    import duckdb

    con = duckdb.connect(path)
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, total INTEGER, "
        "last_item UHUGEINT)"
    )
    con.execute(
        "CREATE TABLE order_items (id HUGEINT PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute("INSERT INTO orders VALUES (1, 100, 9007199254740992)")
    con.execute(
        "INSERT INTO order_items VALUES (9007199254740992, 1), (9007199254740993, 1)"
    )
    # A key that is a plain INTEGER: one payment fixes one order.
    con.execute(
        "CREATE TABLE payments (id INTEGER PRIMARY KEY, "
        "order_id INTEGER REFERENCES orders(id))"
    )
    con.execute("INSERT INTO payments VALUES (1, 1), (2, 1)")
    # Another schema with a table of the same name, its key the other type.
    con.execute("CREATE SCHEMA z_archive")
    con.execute(
        "CREATE TABLE z_archive.order_items (id UHUGEINT PRIMARY KEY, order_id INTEGER)"
    )
    assert con.execute(WIDE_SQL).fetchone() == (200,)
    con.close()


PAYMENT_SQL = (
    "SELECT SUM(o.total) FROM main.orders o JOIN main.payments p "
    "ON p.order_id = o.id WHERE p.id = 1"
)


def _as_before(generator: OntologyGenerator) -> Any:
    """The ontology as discovery wrote it before: 128-bit integers as INTEGER."""
    graph, oba = generator.graph, generator.oba_ns
    for subject, sql_type in list(graph.subject_objects(oba.sqlDataType)):
        if str(sql_type) in ("HUGEINT", "UHUGEINT"):
            graph.set((subject, oba.sqlDataType, Literal("INTEGER")))
    return graph


def test_an_ontology_from_before_is_checked_against_the_database(
    tmp_path: Path,
) -> None:
    from src.database_manager import DatabaseManager

    path = str(tmp_path / "shop.duckdb")
    _wide_shop(path)
    graph = _as_before(_duckdb_ontology(path))

    manager = DatabaseManager()
    assert manager.connect_duckdb(path)
    try:
        columns = manager.wide_integer_columns()
    finally:
        manager.disconnect()
    assert columns == {
        ("main", "orders", "last_item"): "UHUGEINT",
        ("main", "order_items", "id"): "HUGEINT",
        ("z_archive", "order_items", "id"): "UHUGEINT",
    }

    # Told by the database, the INTEGER of the ontology is no longer trusted.
    told = OBQCValidator()
    told.load_ontology(graph, "http://example.com/ontology/")
    assert told.needs_wide_integers()
    told.note_wide_integers(columns)
    assert not told.needs_wide_integers()
    assert not told.validate(WIDE_SQL, dialect="duckdb").is_valid

    # The database could not say: nothing the ontology calls INTEGER proves a
    # key on DuckDB, and it is asked again next time.
    unsure = OBQCValidator()
    unsure.load_ontology(graph, "http://example.com/ontology/")
    unsure.note_wide_integers(None)
    assert unsure.needs_wide_integers()
    assert not unsure.validate(WIDE_SQL, dialect="duckdb").is_valid


@pytest.fixture
def wide_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    path = tmp_path / "shop.duckdb"
    _wide_shop(str(path))
    fresh = ServerState()
    monkeypatch.setattr(state_module, "_server_state", fresh)
    monkeypatch.setattr(main_module, "_server_state", fresh)
    for module in ("src.paths", "src.handlers.ontology_validation"):
        monkeypatch.setattr(f"{module}.OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(connection_handler, "detect_workspace", lambda _cid: None)
    monkeypatch.setenv("AUTO_GRAPHRAG", "false")
    monkeypatch.delenv("OBA_DATABASES", raising=False)
    monkeypatch.delenv("MOTHERDUCK_TOKEN", raising=False)
    monkeypatch.setenv("DUCKDB_DATABASE_PATH", str(path))
    # load_my_ontology keeps an upload in <project root>/import: here, not in
    # the checkout.
    monkeypatch.setattr("src.handlers.ontology_io.PROJECT_ROOT", tmp_path)
    yield path
    fresh.cleanup()


async def test_an_ontology_from_before_is_checked_through_the_tools(
    wide_db: Path,
) -> None:
    """Loaded as it was written before, the ontology calls both keys INTEGER.

    execute_sql_query asks the database which columns are 128-bit integers
    before OBQC judges the query, and refuses the doubled total.
    """
    legacy = _as_before(_duckdb_ontology(str(wide_db))).serialize(format="turtle")
    async with Client(mcp) as client:
        connected = await client.call_tool("connect_database", {"db_type": "duckdb"})
        text = (
            connected.data
            if isinstance(connected.data, str)
            else json.dumps(connected.data)
        )
        match = re.search(r"(ob_[a-z0-9]{6})", text)
        assert match
        on = {"connection": match.group(1)}
        await client.call_tool("discover_schema", {**on, "schema_name": "main"})
        loaded = _data(
            await client.call_tool(
                "load_my_ontology",
                {**on, "ontology_content": legacy, "file_name": "before.ttl"},
            )
        )
        assert loaded["success"] is True and loaded["activated"] is True, loaded
        result = _data(
            await client.call_tool(
                "execute_sql_query",
                {**on, "checklist_completed": True, "sql_query": WIDE_SQL},
            )
        )
        assert result["success"] is False, result
        assert "fan" in json.dumps(result).lower(), result


def _legacy_validator(path: str) -> OBQCValidator:
    validator = OBQCValidator()
    validator.load_ontology(
        _as_before(_duckdb_ontology(path)), "http://example.com/ontology/"
    )
    return validator


def test_a_same_named_column_of_another_schema_changes_nothing(
    tmp_path: Path,
) -> None:
    """z_archive.order_items.id is a UHUGEINT; main's is a HUGEINT.

    Read by table and column alone, the archive's type stood for main's,
    and which won depended on the catalog's row order.
    """
    path = str(tmp_path / "shop.duckdb")
    _wide_shop(path)
    columns = {
        ("main", "orders", "last_item"): "UHUGEINT",
        ("main", "order_items", "id"): "HUGEINT",
        ("z_archive", "order_items", "id"): "UHUGEINT",
    }
    for order in (list(columns.items()), list(reversed(columns.items()))):
        validator = _legacy_validator(path)
        validator.note_wide_integers(dict(order), "c1")
        assert not validator.validate(WIDE_SQL, dialect="duckdb").is_valid


def test_a_failed_lookup_leaves_a_connections_answer_standing(
    tmp_path: Path,
) -> None:
    """Two first queries asked at once; the second asking failed."""
    path = str(tmp_path / "shop.duckdb")
    _wide_shop(path)
    columns = {("main", "order_items", "id"): "HUGEINT"}
    validator = _legacy_validator(path)
    validator.note_wide_integers(columns, "c1")
    validator.note_wide_integers(None, "c1")
    assert not validator.needs_wide_integers("c1")
    # The plain INTEGER key still fixes one payment, as the answer allows.
    assert validator.validate(PAYMENT_SQL, dialect="duckdb").is_valid
    # Another connection's failure is no answer for it: nothing INTEGER counts.
    validator.note_wide_integers(None, "c2")
    assert validator.needs_wide_integers("c2")
    assert not validator.validate(PAYMENT_SQL, dialect="duckdb").is_valid


def test_a_lookup_that_outlives_its_connection_is_dropped() -> None:
    """The session moved to another database while the lookup ran."""
    import asyncio
    from types import SimpleNamespace

    from src.handlers.connection_scope import pin_connection
    from src.handlers.query import _obqc_validator

    session = SimpleNamespace(connection_id="first", runtime=object())
    validator = OBQCValidator()

    class Services:
        def provides(self, name: str) -> bool:
            return False

        def get_session_obqc_validator(self, ctx: Any) -> OBQCValidator:
            return validator

        def get_session_data(self, ctx: Any) -> Any:
            return session

    class Manager:
        connection_info = {"type": "duckdb"}
        asked = 0

        def wide_integer_columns(self) -> dict[tuple[str, str, str], str]:
            Manager.asked += 1
            if switch:
                session.connection_id = "second"
            return {("main", "order_items", "id"): "HUGEINT"}

    switch = True
    pinned = pin_connection(session)
    asyncio.run(_obqc_validator(None, Services(), Manager(), pinned))
    assert validator.needs_wide_integers("first")
    assert validator.needs_wide_integers("second")

    # Asked again on the connection it stayed on, the answer is kept, once.
    switch = False
    pinned = pin_connection(session)
    asyncio.run(_obqc_validator(None, Services(), Manager(), pinned))
    asyncio.run(_obqc_validator(None, Services(), Manager(), pinned))
    assert not validator.needs_wide_integers("second")
    assert Manager.asked == 2


@pytest.mark.parametrize(
    "orders",
    [
        # shop is the database: DuckDB reads shop.orders as catalog.table.
        "shop.orders",
        "shop.main.orders",
        "orders",
    ],
)
def test_a_128_bit_column_proves_nothing_however_the_table_is_named(
    tmp_path: Path, orders: str
) -> None:
    path = str(tmp_path / "shop.duckdb")
    _wide_shop(path)
    items = orders.replace("orders", "order_items")
    sql = (
        f"SELECT SUM(o.total) FROM {orders} o JOIN {items} i "
        "ON i.order_id = o.id WHERE i.id = o.last_item"
    )
    import duckdb

    con = duckdb.connect(path)
    assert con.execute(sql).fetchone() == (200,)
    con.close()
    validator = _legacy_validator(path)
    validator.note_wide_integers(
        {
            ("main", "orders", "last_item"): "UHUGEINT",
            ("main", "order_items", "id"): "HUGEINT",
            ("z_archive", "order_items", "id"): "UHUGEINT",
        },
        "c1",
    )
    assert not validator.validate(sql, dialect="duckdb").is_valid


def test_an_unqualified_table_on_another_search_path_proves_nothing(
    tmp_path: Path,
) -> None:
    """With the archive first on the search path, order_items is its table."""
    path = str(tmp_path / "shop.duckdb")
    _wide_shop(path)
    validator = _legacy_validator(path)
    validator.note_wide_integers({("z_archive", "order_items", "id"): "UHUGEINT"}, "c1")
    sql = (
        "SELECT SUM(o.total) FROM main.orders o JOIN order_items i "
        "ON i.order_id = o.id WHERE i.id = 1"
    )
    assert not validator.validate(sql, dialect="duckdb").is_valid


# --- COUNT(*) across a fan-out -----------------------------------------------------

USERS = _table("users", ["id"])
ADDRESSES = _table("addresses", ["id", "user_id", "zip"], fks=[_fk("user_id", "users")])
# An order belongs to a user and ships to one address -- a key to addresses
# that a join by the user's addresses does not use.
SHOP = [
    USERS,
    ADDRESSES,
    _table(
        "orders",
        ["id", "user_id", "shipping_address_id", "zip", "total"],
        fks=[_fk("user_id", "users"), _fk("shipping_address_id", "addresses")],
    ),
    ITEMS,
    # Lines without a key of their own: "id" in a join to them is the order's.
    _table(
        "order_lines",
        ["order_id", "qty", "ref"],
        pk=[],
        fks=[_fk("order_id", "orders")],
    ),
    # Related to nothing, with a column of the same name as the lines' ref.
    _table("audits", ["id", "ref"]),
]


@pytest.fixture(scope="module")
def shop() -> OBQCValidator:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(SHOP).graph, "http://example.com/ontology/")
    return validator


def _row_counts(validator: OBQCValidator, sql: str) -> list[str]:
    result = validator.validate(sql, dialect="duckdb")
    return [
        f["fan_out_table"]
        for f in result.fan_trap_findings
        if f["kind"] == "row_count_across_fan_out"
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id "
        "JOIN addresses a ON a.user_id = u.id AND o.total > 0",
        "SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id "
        "JOIN addresses a ON a.user_id = u.id WHERE o.total > 0",
        # Compared by another column than the key orders has to addresses.
        "SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id "
        "JOIN addresses a ON a.user_id = u.id AND a.zip = o.zip",
        "SELECT COUNT(*) FROM orders o, users u, addresses a "
        "WHERE u.id = o.user_id AND a.user_id = u.id AND o.total > 0",
    ],
)
def test_a_key_the_join_does_not_compare_makes_no_lookup(
    shop: OBQCValidator, sql: str
) -> None:
    """An order counted once per address of its user, whatever else is named.

    The key orders has to addresses made the join to addresses look like a
    lookup as soon as its condition named orders at all.
    """
    assert _row_counts(shop, sql) == ["addresses"]


def test_the_key_the_join_compares_makes_a_lookup(shop: OBQCValidator) -> None:
    for sql in (
        "SELECT COUNT(*) FROM orders o "
        "JOIN addresses a ON a.id = o.shipping_address_id AND o.total > 0",
        "SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id "
        "JOIN addresses a ON a.id = o.shipping_address_id",
    ):
        assert _row_counts(shop, sql) == [], sql


def test_a_cte_does_not_hide_the_table_it_is_named_after(shop: OBQCValidator) -> None:
    """main.orders is counted across its lines, beside a CTE called orders."""
    cte = "WITH orders AS (SELECT id FROM main.orders WHERE total > 0) "
    joins = (
        "SELECT COUNT(*) FROM main.orders o "
        "JOIN order_items i ON i.order_id = o.id JOIN {} c ON c.id = o.id"
    )
    assert _row_counts(shop, cte + joins.format("orders")) == ["order_items"]
    # The same query with the CTE renamed.
    renamed = cte.replace("WITH orders", "WITH big")
    assert _row_counts(shop, renamed + joins.format("big")) == ["order_items"]


@pytest.mark.parametrize(
    "condition",
    ["l.order_id = o.id", "order_id = o.id", "o.id = order_id", "order_id = id"],
)
def test_an_unqualified_join_column_is_read_as_its_one_table(
    shop: OBQCValidator, condition: str
) -> None:
    """``order_id`` is the lines' column, the only table in scope that has it.

    Three lines of two orders were counted as three orders without a word
    unless every column of the join was qualified.
    """
    alias = "" if condition == "order_id = id" else " o"
    lines = "" if condition == "order_id = id" else " l"
    sql = f"SELECT COUNT(*) FROM orders{alias} JOIN order_lines{lines} ON {condition}"
    assert _row_counts(shop, sql) == ["order_lines"]


def test_an_unqualified_key_makes_a_lookup(shop: OBQCValidator) -> None:
    """Each line through its order to every address of the order's user."""
    sql = (
        "SELECT COUNT(*) FROM order_lines l JOIN orders o ON o.id = order_id "
        "JOIN users u ON u.id = o.user_id JOIN addresses a ON a.user_id = u.id"
    )
    assert _row_counts(shop, sql) == ["addresses"]


@pytest.mark.parametrize(
    "sql",
    [
        # users is joined later: the first ON reads orders.id alone.
        "SELECT COUNT(*) FROM orders o JOIN order_lines l ON order_id = id "
        "JOIN users u ON u.id = o.user_id",
        # A SEMI join only tests for audits: its columns are not read after.
        "SELECT COUNT(*) FROM orders o SEMI JOIN audits x ON x.ref = o.id "
        "JOIN order_lines l ON ref = o.id",
    ],
)
def test_an_unqualified_column_is_read_among_the_relations_its_join_sees(
    shop: OBQCValidator, sql: str
) -> None:
    assert _row_counts(shop, sql) == ["order_lines"]


@pytest.mark.parametrize("condition", ["order_id = o.id", "x.order_id = o.id"])
def test_an_alias_a_semi_join_used_can_be_taken_again(
    shop: OBQCValidator, condition: str
) -> None:
    """After a SEMI join its alias is free: x is the order lines here."""
    sql = (
        "SELECT COUNT(*) FROM orders o SEMI JOIN users x ON x.id = o.user_id "
        f"JOIN order_items x ON {condition}"
    )
    assert _row_counts(shop, sql) == ["order_items"]


def _column_issues(
    validator: OBQCValidator, sql: str, dialect: str = "duckdb"
) -> list[str]:
    return [
        issue.message
        for issue in validator.validate(sql, dialect=dialect).issues
        if issue.issue_type
        in (OBQCIssueType.COLUMN_NOT_FOUND, OBQCIssueType.AMBIGUOUS_COLUMN)
    ]


@pytest.mark.parametrize(
    "sql",
    [
        # x is taken again after the SEMI join: x.order_id is the lines'.
        "SELECT COUNT(*) FROM orders o SEMI JOIN users x ON x.id = o.user_id "
        "JOIN order_items x ON x.order_id = o.id",
        # A table a SEMI join only tested for is not read after it.
        "SELECT COUNT(*) FROM orders o SEMI JOIN order_items x "
        "ON x.order_id = o.id JOIN order_lines l ON order_id = o.id",
        "SELECT COUNT(*) FROM orders o SEMI JOIN order_items x "
        "ON x.order_id = o.id JOIN order_lines l ON l.order_id = o.id "
        "WHERE order_id > 0",
        # users is joined after the ON that reads id.
        "SELECT COUNT(*) FROM orders o JOIN order_lines l ON order_id = id "
        "JOIN users u ON u.id = o.user_id",
    ],
)
def test_a_column_is_checked_against_the_relations_it_can_read(
    shop: OBQCValidator, sql: str
) -> None:
    assert _column_issues(shop, sql) == []


def test_a_column_two_readable_tables_have_is_still_ambiguous(
    shop: OBQCValidator,
) -> None:
    sql = (
        "SELECT COUNT(*) FROM order_items i "
        "JOIN order_lines l ON l.order_id = i.order_id WHERE order_id > 0"
    )
    assert _column_issues(shop, sql) == [
        "Column 'order_id' is ambiguous - exists in: order_items, order_lines"
    ]
    # And an unknown column of a reused alias is still unknown.
    reused = (
        "SELECT COUNT(*) FROM orders o SEMI JOIN users x ON x.id = o.user_id "
        "JOIN order_items x ON x.nope = o.id"
    )
    assert _column_issues(shop, reused) == [
        "Column 'nope' not found in table 'order_items'"
    ]


# --- Joins by USING and NATURAL ------------------------------------------------------


def _named_fk(column: str, table: str) -> dict[str, Any]:
    return {"column": column, "referenced_table": table, "referenced_column": column}


NAMED = [
    _table("customers", ["customer_id", "name"], pk=["customer_id"]),
    _table(
        "orders",
        ["order_id", "customer_id", "total"],
        pk=["order_id"],
        fks=[_named_fk("customer_id", "customers")],
    ),
    _table(
        "order_items",
        ["item_id", "order_id", "qty"],
        pk=["item_id"],
        fks=[_named_fk("order_id", "orders")],
    ),
    # A total of its own, as orders has.
    _table(
        "shipments",
        ["shipment_id", "order_id", "total"],
        pk=["shipment_id"],
        fks=[_named_fk("order_id", "orders")],
    ),
    # One row per order, by no declared relationship.
    _table("order_meta", ["order_id", "note"], pk=["order_id"]),
]


@pytest.fixture(scope="module")
def named() -> OBQCValidator:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    return validator


def _kinds(validator: OBQCValidator, sql: str) -> tuple[bool, list[str]]:
    result = validator.validate(sql, dialect="duckdb")
    return result.is_valid, [f["kind"] for f in result.fan_trap_findings]


@pytest.mark.parametrize(
    "joined",
    [
        "JOIN order_items i ON i.order_id = o.order_id",
        "JOIN order_items i USING (order_id)",
        "NATURAL JOIN order_items i",
    ],
)
def test_a_join_by_named_columns_is_judged_like_its_on(
    named: OBQCValidator, joined: str
) -> None:
    """Each order once per line, however the join names its column."""
    assert _kinds(named, f"SELECT SUM(o.total) FROM orders o {joined}") == (
        False,
        ["measure_across_fan_out"],
    )
    assert _kinds(named, f"SELECT COUNT(*) FROM orders o {joined}") == (
        True,
        ["row_count_across_fan_out"],
    )


@pytest.mark.parametrize(
    "joined",
    ["JOIN orders o USING (order_id)", "NATURAL JOIN orders o"],
)
def test_a_join_by_named_columns_to_a_lookup_repeats_nothing(
    named: OBQCValidator, joined: str
) -> None:
    assert _kinds(named, f"SELECT SUM(i.qty) FROM order_items i {joined}") == (
        True,
        [],
    )
    assert _kinds(named, f"SELECT COUNT(*) FROM order_items i {joined}") == (
        True,
        [],
    )


@pytest.mark.parametrize(
    "joined",
    [
        "JOIN order_items i ON i.order_id = o.order_id",
        "JOIN order_items i USING (order_id)",
        "NATURAL JOIN order_items i",
    ],
)
def test_a_key_a_join_by_named_columns_compares_fixes_a_row_like_its_on(
    named: OBQCValidator, joined: str
) -> None:
    """One line, and so one order: 100, not a total over the lines."""
    for sql in (
        f"SELECT SUM(o.total) FROM orders o {joined} WHERE i.item_id = 1",
        f"SELECT i.item_id, SUM(o.total) FROM orders o {joined} GROUP BY i.item_id",
    ):
        assert _kinds(named, sql) == (True, [])


@pytest.mark.parametrize(
    ("joins", "spelled"),
    [
        (
            "JOIN order_items i USING (order_id) JOIN shipments s USING (order_id)",
            "JOIN order_items i ON i.order_id = o.order_id "
            "JOIN shipments s ON s.order_id = o.order_id",
        ),
        # The column a RIGHT join folds is the joined table's -- and the
        # orders', where an order matched.
        (
            "RIGHT JOIN order_items i USING (order_id) "
            "JOIN shipments s USING (order_id)",
            "RIGHT JOIN order_items i ON i.order_id = o.order_id "
            "JOIN shipments s ON s.order_id = i.order_id "
            "AND s.order_id = o.order_id",
        ),
    ],
)
def test_a_join_by_a_column_folded_before_is_judged_like_its_on(
    named: OBQCValidator, joins: str, spelled: str
) -> None:
    """order_id of two tables, folded into one, still ties shipments to orders.

    Read as no table's, the shipments join went unjudged: with one line
    fixed, only it repeats the order (700 for 600). Like an ON stating every
    equality the folded column carries.
    """
    for tail in ("", " WHERE i.item_id = 1"):
        found = _kinds(named, f"SELECT SUM(o.total) FROM orders o {joins}{tail}")
        assert found == _kinds(
            named, f"SELECT SUM(o.total) FROM orders o {spelled}{tail}"
        )
        assert not found[0]


@pytest.mark.parametrize(
    "joins",
    [
        "JOIN orders o USING (order_id) LEFT JOIN order_items i USING (order_id)",
        "NATURAL JOIN orders o NATURAL LEFT JOIN order_items i",
    ],
)
def test_a_column_folded_first_into_an_unrelated_table_is_still_the_others(
    named: OBQCValidator, joins: str
) -> None:
    """Read from order_meta, order_id is the orders' too: 700 for 600.

    The lines were tied to order_meta alone, which no relationship joins,
    and the query passed -- with orders first it was blocked.
    """
    sql = f"SELECT SUM(o.total) FROM order_meta m {joins}"
    assert _kinds(named, sql) == (False, ["measure_across_fan_out"])


@pytest.mark.parametrize(
    "joins",
    [
        "orders o LEFT JOIN order_items i USING (order_id)",
        "orders o NATURAL LEFT JOIN order_items i",
        # Read from both, their COALESCE.
        "orders o FULL JOIN order_items i USING (order_id)",
        # Read from the joined orders.
        "order_items i RIGHT JOIN orders o USING (order_id)",
    ],
)
def test_a_bare_name_of_a_folded_column_is_read_from_its_table(
    named: OBQCValidator, joins: str
) -> None:
    """COUNT(order_id) counts the orders' order_id, as COUNT(o.order_id) does.

    A name of two tables, it was no table's: 4 for 3 orders, passed.
    """
    for aggregate in ("COUNT(order_id)", "COUNT(o.order_id)"):
        sql = f"SELECT {aggregate} FROM {joins}"
        assert _kinds(named, sql) == (False, ["measure_across_fan_out"])


def test_a_bare_name_of_a_folded_column_from_the_many_side_counts_it(
    named: OBQCValidator,
) -> None:
    sql = "SELECT COUNT(order_id) FROM order_items i JOIN orders o USING (order_id)"
    assert _kinds(named, sql) == (True, [])


@pytest.mark.parametrize(
    ("dialect", "valid"),
    # DuckDB reads it as the folded column: 400 for 300. PostgreSQL refuses
    # the name as ambiguous, the line having one too.
    [("duckdb", False), ("postgres", True)],
)
def test_duckdb_reads_a_bare_name_as_the_column_folded_before(
    named: OBQCValidator, dialect: str, valid: bool
) -> None:
    sql = (
        "SELECT SUM(o.total) FROM orders o JOIN order_meta m USING (order_id) "
        "JOIN order_items i ON i.order_id = order_id"
    )
    assert named.validate(sql, dialect=dialect).is_valid is valid


@pytest.mark.parametrize(
    "joins",
    [
        "JOIN orders o USING (order_id) LEFT JOIN order_items i "
        "ON i.order_id = order_id",
        "JOIN orders o USING (order_id) LEFT JOIN order_items i "
        "ON i.order_id = m.order_id",
        "JOIN orders o USING (order_id), order_items i WHERE i.order_id = m.order_id",
        # After FULL, the COALESCE of both, which equals the orders' key
        # wherever an order has a row.
        "FULL JOIN orders o USING (order_id) LEFT JOIN order_items i "
        "ON i.order_id = order_id",
    ],
)
def test_a_condition_on_a_folded_column_compares_every_table_folded_in(
    named: OBQCValidator, joins: str
) -> None:
    """The lines' order_id equals the orders' too: 700 for 600.

    Compared with order_meta alone, which no relationship joins, the lines
    went unjudged; by USING they were blocked.
    """
    sql = f"SELECT SUM(o.total) FROM order_meta m {joins}"
    assert _kinds(named, sql) == (False, ["measure_across_fan_out"])


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(i.qty) FROM order_items i JOIN orders o USING (order_id) "
        "JOIN order_meta m ON m.order_id = i.order_id",
        "SELECT SUM(o.total) FROM order_meta m FULL JOIN orders o "
        "USING (order_id) LEFT JOIN order_meta x ON x.order_id = order_id",
    ],
)
def test_a_lookup_by_a_folded_column_repeats_nothing(
    named: OBQCValidator, sql: str
) -> None:
    assert _kinds(named, sql) == (True, [])


def test_a_chain_of_joins_by_named_columns_to_lookups_repeats_nothing(
    named: OBQCValidator,
) -> None:
    sql = (
        "SELECT SUM(s.total) FROM shipments s JOIN orders o USING (order_id) "
        "JOIN customers c USING (customer_id)"
    )
    assert _kinds(named, sql) == (True, [])


def _parsed(sql: str) -> sqlglot.exp.Select:
    select = sqlglot.parse_one(sql, dialect="duckdb")
    assert isinstance(select, sqlglot.exp.Select)
    return select


def test_what_a_column_folded_into_one_is_compared_with() -> None:
    """The earlier one's; the joined one's after RIGHT; either after FULL."""
    columns = {"a": ("k", "x"), "b": ("k", "x"), "c": ("k",)}

    def folds(sql: str) -> Folds:
        return folded(_parsed(sql), lambda node: columns.get(node.name))

    def compared(sql: str) -> dict[int, dict[str, list[str]]]:
        return folds(sql).compared

    assert compared("SELECT 1 FROM a JOIN b USING (k) JOIN c USING (k)") == {
        0: {"k": ["a"]},
        1: {"k": ["a"]},
    }
    assert compared("SELECT 1 FROM a RIGHT JOIN b USING (k) JOIN c USING (k)") == {
        0: {"k": ["a"]},
        1: {"k": ["b"]},
    }
    assert compared("SELECT 1 FROM a FULL JOIN b USING (k) JOIN c USING (k)") == {
        0: {"k": ["a"]},
        1: {"k": ["a", "b"]},
    }
    # Not folded into one, the name of two is neither's.
    assert compared("SELECT 1 FROM a JOIN b ON b.x = a.x JOIN c USING (k)") == {}
    # NATURAL beside a relation of unknown columns compares nothing.
    assert compared("SELECT 1 FROM a JOIN d ON TRUE NATURAL JOIN c") == {}
    assert compared("SELECT 1 FROM a NATURAL JOIN b") == {0: {"k": ["a"], "x": ["a"]}}


def test_what_a_folded_column_holds_and_is_read_from() -> None:
    """Every relation folded in holds it; a bare name reads the compared one."""
    columns = {"a": ("k", "x"), "b": ("k", "x"), "c": ("k",)}
    found = folded(
        _parsed("SELECT 1 FROM a RIGHT JOIN b USING (k) JOIN c ON c.k = k"),
        lambda node: columns.get(node.name),
    )
    assert found.held == {0: {"k": ["a"]}}
    # The ON of the second join reads b's, as after it does the SELECT.
    assert found.read_at(0) == {}
    assert found.read_at(1) == {"k": (frozenset({"a", "b"}), ("b",))}
    assert found.read_at() == found.read_at(1)
    chain = folded(
        _parsed("SELECT 1 FROM a JOIN b USING (k) JOIN c USING (k)"),
        lambda node: columns.get(node.name),
    )
    assert chain.held == {0: {"k": ["a"]}, 1: {"k": ["a", "b"]}}
    assert chain.read_at() == {"k": (frozenset({"a", "b", "c"}), ("a",))}
    full = folded(
        _parsed("SELECT 1 FROM a FULL JOIN b USING (k)"),
        lambda node: columns.get(node.name),
    )
    assert full.read_at() == {"k": (frozenset({"a", "b"}), ("a", "b"))}


# --- What a SEMI join leaves in sight, and ClickHouse's names ------------------------


@pytest.mark.parametrize(
    "aggregate",
    ["SUM(total)", "SUM(o.total)"],
)
def test_a_measure_is_not_read_from_a_table_a_semi_join_only_tests_for(
    named: OBQCValidator, aggregate: str
) -> None:
    """DuckDB reads total as the order's: 400 for 300, unqualified or not."""
    sql = (
        f"SELECT {aggregate} FROM orders o "
        "SEMI JOIN shipments s ON s.order_id = o.order_id "
        "LEFT JOIN order_items i ON i.order_id = o.order_id"
    )
    assert _kinds(named, sql) == (False, ["measure_across_fan_out"])


def test_clickhouse_expands_a_star_before_the_position_it_groups_by(
    named: OBQCValidator,
) -> None:
    """Position 7 is the generator, after the star's six columns: 200 for 100."""
    sql = (
        "SELECT *, arrayJoin([1, 1]) AS a, SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id WHERE i.item_id = 5 "
        "GROUP BY o.order_id, o.customer_id, o.total, i.item_id, i.order_id, "
        "i.qty, 7"
    )
    result = named.validate(sql, dialect="clickhouse")
    assert [f["kind"] for f in result.fan_trap_findings] == ["measure_across_fan_out"]


def test_a_star_of_known_columns_puts_the_generator_after_them(
    named: OBQCValidator,
) -> None:
    """Positions 1-6 are the star's six columns: two rows of 100, right."""
    sql = (
        "SELECT *, arrayJoin([1, 1]) AS a, SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id WHERE i.item_id = 5 "
        "GROUP BY 1, 2, 3, 4, 5, 6"
    )
    assert named.validate(sql, dialect="clickhouse").is_valid


def test_a_star_of_columns_with_no_known_places_leaves_every_position_open() -> None:
    """Without ordinals the star may stand for any number of columns."""
    validator = OBQCValidator()
    graph = _ontology(NAMED).graph
    for triple in list(graph):
        if str(triple[1]).endswith("columnOrdinal"):
            graph.remove(triple)
    validator.load_ontology(graph, "http://example.com/ontology/")
    sql = (
        "SELECT *, arrayJoin([1, 1]) AS a, SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id WHERE i.item_id = 5 "
        "GROUP BY 1, 2, 3, 4, 5, 6"
    )
    assert not validator.validate(sql, dialect="clickhouse").is_valid


STAR_THEN_GENERATOR = (
    "SELECT *, arrayJoin([1, 1]) AS a, SUM(o.total) FROM orders o "
    "JOIN order_items i ON i.order_id = o.order_id WHERE i.item_id = 5 "
    "GROUP BY {}"
)


def _with_computed_column(in_star: bool) -> OntologyGenerator:
    """NAMED, the orders with a fourth column, computed (MATERIALIZED)."""
    orders = _table(
        "orders",
        ["order_id", "customer_id", "total", "doubled"],
        pk=["order_id"],
        fks=[_named_fk("customer_id", "customers")],
    )
    orders.columns[-1].in_star = in_star
    return _ontology([orders if t.name == "orders" else t for t in NAMED])


# The orders read by name, through a CTE or a derived table: a star inside
# one is written out for the fan-trap rules, from the places the ontology
# records.
_ORDERS_READ = [
    lambda sql: sql,
    lambda sql: "WITH oo AS (SELECT * FROM orders) "
    + sql.replace("FROM orders o", "FROM oo o"),
    lambda sql: sql.replace("FROM orders o", "FROM (SELECT * FROM orders) o"),
]


@pytest.mark.parametrize("read", _ORDERS_READ, ids=["table", "cte", "derived"])
def test_a_column_the_star_leaves_out_takes_no_place(
    read: Callable[[str], str],
) -> None:
    """* returns six columns, not seven: 7 is the generator, which repeats."""
    validator = OBQCValidator()
    validator.load_ontology(
        _with_computed_column(False).graph, "http://example.com/ontology/"
    )
    six, seven = "1, 2, 3, 4, 5, 6", "1, 2, 3, 4, 5, 6, 7"
    assert validator.validate(
        read(STAR_THEN_GENERATOR.format(six)), "clickhouse"
    ).is_valid
    assert not validator.validate(
        read(STAR_THEN_GENERATOR.format(seven)), "clickhouse"
    ).is_valid


@pytest.mark.parametrize("read", _ORDERS_READ, ids=["table", "cte", "derived"])
def test_a_position_behind_a_star_of_unknown_width_may_be_any(
    read: Callable[[str], str],
) -> None:
    """An ontology from before the count: 7 may be the generator, or not.

    Written out from every column, the CTE's star would be seven wide and 7
    a column -- where ClickHouse returns six and 7 is the generator: 200
    for 100. Either query may repeat the orders, the CTE's as the table's.
    """
    generator = _with_computed_column(True)
    generator.graph.remove((None, generator.oba_ns.starColumnCount, None))
    validator = OBQCValidator()
    validator.load_ontology(generator.graph, "http://example.com/ontology/")
    for group in ("1, 2, 3, 4, 5, 6", "1, 2, 3, 4, 5, 6, 7"):
        sql = read(STAR_THEN_GENERATOR.format(group))
        assert not validator.validate(sql, "clickhouse").is_valid, sql


@pytest.mark.parametrize("read", _ORDERS_READ, ids=["table", "cte", "derived"])
def test_a_query_changing_what_star_returns_has_no_place_known(
    read: Callable[[str], str],
) -> None:
    """SETTINGS asterisk_include_materialized_columns = 1 returns doubled too.

    Seven columns then, 7 the computed one and 8 the generator: the places
    the ontology records are not this query's.
    """
    validator = OBQCValidator()
    validator.load_ontology(
        _with_computed_column(False).graph, "http://example.com/ontology/"
    )
    six = read(STAR_THEN_GENERATOR.format("1, 2, 3, 4, 5, 6"))
    assert validator.validate(six, "clickhouse").fan_trap_findings == []
    for setting in ("materialized", "alias"):
        changed = f"{six} SETTINGS asterisk_include_{setting}_columns = 1"
        # The finding itself, not is_valid: a setting's name is also read
        # as a column, which no table has.
        assert validator.validate(changed, "clickhouse").fan_trap_findings, changed


@pytest.mark.parametrize(
    ("key_in_star", "label_in_star"),
    [(True, True), (False, True), (None, None), (False, None), (True, None)],
    ids=["key-returned", "key-left-out", "unknown", "alias-unplaced", "key-unsure"],
)
@pytest.mark.parametrize(
    "items_read",
    ["order_items", "(SELECT * FROM order_items)", "x"],
    ids=["table", "derived", "cte"],
)
def test_group_by_all_groups_by_no_key_the_star_leaves_out(
    key_in_star: bool | None, label_in_star: bool | None, items_read: str
) -> None:
    """* returns no item_id where ClickHouse computes it (MATERIALIZED).

    GROUP BY ALL then groups by the order and qty: two items of an order
    with the same qty are one group, and the order's total is summed twice.
    Only where * is known to return the key does it group by it: not where
    the catalog could not tell, nor beside an ALIAS column the connection's
    settings put at an unknown place.
    """
    items = _table(
        "order_items",
        ["item_id", "order_id", "qty", "label"],
        pk=["item_id"],
        fks=[_named_fk("order_id", "orders")],
    )
    items.columns[0].in_star = key_in_star
    items.columns[3].in_star = label_in_star
    if key_in_star is None:
        for column in items.columns:
            column.in_star = None
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([items if t.name == "order_items" else t for t in NAMED]).graph,
        "http://example.com/ontology/",
    )
    sql = (
        "SELECT *, SUM(o.total) FROM orders o "
        f"JOIN {items_read} i ON i.order_id = o.order_id GROUP BY ALL"
    )
    if items_read == "x":
        sql = "WITH x AS (SELECT * FROM order_items) " + sql
    known = key_in_star is True and label_in_star is True
    assert validator.validate(sql, "clickhouse").is_valid is known


@pytest.mark.parametrize(
    ("key_in_star", "label_in_star"),
    [(True, True), (False, True), (None, None), (False, None)],
    ids=["key-returned", "key-left-out", "unknown", "alias-unplaced"],
)
@pytest.mark.parametrize(
    "items_read",
    ["order_items", "(SELECT * FROM order_items)", "x"],
    ids=["table", "derived", "cte"],
)
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_group_by_all_keeps_what_its_columns_and_where_fix(
    key_in_star: bool | None,
    label_in_star: bool | None,
    items_read: str,
    joined: str,
    dialect: str,
) -> None:
    """A star not known fixes no key; the WHERE and the outputs named still do.

    WHERE i.item_id = 1 leaves one item, and an item_id output of its own
    groups by it: whatever * returns, each group holds one item and the
    order's total once. A USING join moves the columns * returns, it does
    not hide any. (Through a relation whose * leaves item_id out,
    ClickHouse finds no i.item_id: no fan-trap, whatever else.)
    """
    items = _table(
        "order_items",
        ["item_id", "order_id", "qty", "label"],
        pk=["item_id"],
        fks=[_named_fk("order_id", "orders")],
    )
    items.columns[0].in_star = key_in_star
    items.columns[3].in_star = label_in_star
    if key_in_star is None:
        for column in items.columns:
            column.in_star = None
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([items if t.name == "order_items" else t for t in NAMED]).graph,
        "http://example.com/ontology/",
    )
    with_ = "WITH x AS (SELECT * FROM order_items) " if items_read == "x" else ""
    joins = f"FROM orders o JOIN {items_read} i {joined}"
    pinned = f"{with_}SELECT *, SUM(o.total) {joins} WHERE i.item_id = 1 GROUP BY ALL"
    named = f"{with_}SELECT *, i.item_id, SUM(o.total) {joins} GROUP BY ALL"
    assert validator.validate(pinned, dialect).fan_trap_findings == [], pinned
    assert validator.validate(named, dialect).fan_trap_findings == [], named
    known = key_in_star is True and label_in_star is True
    loose = f"{with_}SELECT *, SUM(o.total) {joins} GROUP BY ALL"
    assert validator.validate(loose, dialect).is_valid is known, loose


@pytest.mark.parametrize(
    "items_read",
    ["order_items", "(SELECT * FROM order_items)", "x"],
    ids=["table", "derived", "cte"],
)
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_group_by_all_keeps_a_known_star_beside_columns(
    items_read: str, joined: str, dialect: str
) -> None:
    """COLUMNS(...) fixes no key; i.* beside it still groups by the item.

    Checked on DuckDB: 100 per item with i.*, and 200 with o.*, whose
    columns leave the order's two items in one group. (The fan-trap only:
    ``i.*`` over a table is still read as a column named ``*`` here.)
    """
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    with_ = "WITH x AS (SELECT * FROM order_items) " if items_read == "x" else ""
    joins = f"FROM orders o JOIN {items_read} i {joined}"
    for star, fans_out in (("i.*", False), ("*", False), ("o.*", True)):
        sql = f"{with_}SELECT COLUMNS('qty'), {star}, SUM(o.total) {joins} GROUP BY ALL"
        findings = validator.validate(sql, dialect).fan_trap_findings
        assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    "matcher", ["abs(COLUMNS('qty'))", "COLUMNS('qty')"], ids=["in-function", "alone"]
)
@pytest.mark.parametrize("relation", ["cte", "derived"])
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_group_by_all_keeps_the_columns_named_beside_columns_in_a_relation(
    matcher: str, relation: str, joined: str, dialect: str
) -> None:
    """item_id beside COLUMNS(...) in a CTE is still among what i.* returns.

    Checked on DuckDB: three item rows, 100 each. Without item_id, two items
    of one qty are one group, and the order's total is summed twice.
    """
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    for outputs, fans_out in (("item_id, order_id", False), ("order_id", True)):
        body = f"SELECT {outputs}, {matcher} FROM order_items"
        items = "x" if relation == "cte" else f"({body})"
        with_ = f"WITH x AS ({body}) " if relation == "cte" else ""
        sql = (
            f"{with_}SELECT i.*, SUM(o.total) FROM orders o "
            f"JOIN {items} i {joined} GROUP BY ALL"
        )
        findings = validator.validate(sql, dialect).fan_trap_findings
        assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    "modified",
    ["* EXCLUDE (item_id)", "* REPLACE (qty + 1 AS qty)"],
    ids=["exclude", "replace"],
)
@pytest.mark.parametrize("star", ["i.*", "*"])
@pytest.mark.parametrize("relation", ["cte", "derived"])
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_group_by_all_keeps_the_columns_named_beside_a_modified_star(
    modified: str, star: str, relation: str, joined: str, dialect: str
) -> None:
    """item_id beside * EXCLUDE (item_id) in a CTE is still among what i.* returns.

    A star with EXCLUDE or REPLACE fixes no key, but the outputs named beside
    it are returned all the same. Checked on DuckDB: three item rows, the
    order's total once in each. Without item_id, two items of one qty are one
    group, and the total is summed twice.
    """
    if dialect == "clickhouse":
        modified = modified.replace("EXCLUDE", "EXCEPT")
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    cases = [("item_id, ", False), ("item_id AS k, ", False)]
    if "item_id" in modified:
        cases.append(("", True))
    for outputs, fans_out in cases:
        body = f"SELECT {outputs}{modified} FROM order_items"
        items = "x" if relation == "cte" else f"({body})"
        with_ = f"WITH x AS ({body}) " if relation == "cte" else ""
        sql = (
            f"{with_}SELECT {star}, SUM(o.total) FROM orders o "
            f"JOIN {items} i {joined} GROUP BY ALL"
        )
        findings = validator.validate(sql, dialect).fan_trap_findings
        assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("sql", "fans_out"),
    [
        # orders' star is modified; order_items' beside it is known.
        (
            "WITH r AS (SELECT * {EXCLUDE} (customer_id) FROM orders) "
            "SELECT *, SUM(o.total) FROM r o JOIN order_items i {joined} GROUP BY ALL",
            False,
        ),
        (
            "WITH r AS (SELECT * {EXCLUDE} (customer_id) FROM orders) "
            "SELECT *, SUM(o.total) FROM order_items i JOIN r o {joined} GROUP BY ALL",
            False,
        ),
        # Through a CTE reading the one with item_id beside its star.
        (
            "WITH x AS (SELECT item_id, * {EXCLUDE} (item_id) FROM order_items), "
            "w AS (SELECT * FROM x) "
            "SELECT i.*, SUM(o.total) FROM orders o JOIN w i {joined} GROUP BY ALL",
            False,
        ),
        # What a modified star surely returns: the table's columns, less qty.
        (
            "WITH x AS (SELECT * {EXCLUDE} (qty) FROM order_items) "
            "SELECT i.*, SUM(o.total) FROM orders o JOIN x i {joined} GROUP BY ALL",
            False,
        ),
        # Less item_id, nothing fixes the item.
        (
            "WITH x AS (SELECT * {EXCLUDE} (item_id) FROM order_items), "
            "w AS (SELECT * FROM x) "
            "SELECT i.*, SUM(o.total) FROM orders o JOIN w i {joined} GROUP BY ALL",
            True,
        ),
        (
            "WITH r AS (SELECT * {EXCLUDE} (customer_id) FROM orders) "
            "SELECT o.*, SUM(o.total) FROM r o JOIN order_items i {joined} "
            "GROUP BY ALL",
            True,
        ),
    ],
)
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_group_by_all_keeps_what_each_relation_surely_returns(
    sql: str, fans_out: bool, joined: str, dialect: str
) -> None:
    """A star not known stands for what each relation it reads surely returns.

    All of a table whose star is known, and of a CTE or derived table the
    columns it names and those its own stars surely return. Checked on
    DuckDB: three item rows, each order's total once in each.
    """
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    exclude = "EXCEPT" if dialect == "clickhouse" else "EXCLUDE"
    query = sql.format(EXCLUDE=exclude, joined=joined)
    findings = validator.validate(query, dialect).fan_trap_findings
    assert bool(findings) is fans_out, query


@pytest.mark.parametrize(
    ("dialect", "left_out", "fans_out"),
    [
        # ClickHouse reads a string as a pattern: item_id is left out, and two
        # items of one qty are one group -- 200 for an order of 100 (25.8).
        ("clickhouse", "('^item_id$')", True),
        ("clickhouse", "('id')", True),
        ("clickhouse", "('^qty$')", False),
        # A pattern not read here may leave out any column.
        ("clickhouse", "('[[:alpha:]]q')", True),
        ("clickhouse", "(qty)", False),
        # DuckDB reads it as a name.
        ("duckdb", "('item_id')", True),
        ("duckdb", "('qty')", False),
    ],
)
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
def test_group_by_all_reads_except_as_the_database_does(
    dialect: str, left_out: str, fans_out: bool, joined: str
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    modifier = "EXCEPT" if dialect == "clickhouse" else "EXCLUDE"
    sql = (
        f"WITH x AS (SELECT * {modifier} {left_out} FROM order_items) "
        f"SELECT i.*, SUM(o.total) FROM orders o JOIN x i {joined} GROUP BY ALL"
    )
    findings = validator.validate(sql, dialect).fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("left_out", "fans_out"),
    [
        # Case and all: EXCEPT ('item_id') leaves out item_id_note, not
        # Item_ID (25.8, MergeTree).
        ("('item_id')", False),
        ("('^Item_ID$')", True),
        ("(Item_ID)", True),
        ("(item_id)", False),
        ("('(?i)item_id')", True),
    ],
)
@pytest.mark.parametrize(
    "joined", ["USING (order_id)", "ON i.order_id = o.order_id"], ids=["using", "on"]
)
def test_clickhouse_except_tells_names_apart_by_case(
    left_out: str, fans_out: bool, joined: str
) -> None:
    items = _table(
        "order_items",
        ["Item_ID", "order_id", "qty", "item_id_note"],
        pk=["Item_ID"],
        fks=[_named_fk("order_id", "orders")],
    )
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([NAMED[1], items]).graph, "http://example.com/ontology/"
    )
    sql = (
        f"WITH x AS (SELECT * EXCEPT {left_out} FROM order_items) "
        f"SELECT i.*, SUM(o.total) FROM orders o JOIN x i {joined} GROUP BY ALL"
    )
    findings = validator.validate(sql, "clickhouse").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    "sql",
    [
        # ClickHouse leaves out Item_ID, the key; item_id repeats (25.8: 200
        # for an order of 100).
        "WITH x AS (SELECT Item_ID, item_id, order_id FROM order_items), "
        "y AS (SELECT * EXCEPT (Item_ID) FROM x) "
        "SELECT i.*, SUM(o.total) FROM orders o JOIN y i USING (order_id) "
        "GROUP BY ALL",
        "SELECT i.item_id, SUM(o.total) FROM orders o "
        "JOIN order_items i USING (order_id) GROUP BY i.item_id",
        "SELECT i.item_id, i.order_id, SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id GROUP BY ALL",
        # Read by lower-cased name, the key itself proves nothing either.
        "SELECT i.Item_ID, SUM(o.total) FROM orders o "
        "JOIN order_items i USING (order_id) GROUP BY i.Item_ID",
    ],
)
def test_a_name_two_columns_share_but_for_case_proves_no_key(sql: str) -> None:
    items = _table(
        "order_items",
        ["Item_ID", "order_id", "item_id"],
        pk=["Item_ID"],
        fks=[_named_fk("order_id", "orders")],
    )
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([NAMED[1], items]).graph, "http://example.com/ontology/"
    )
    assert validator.validate(sql, "clickhouse").fan_trap_findings, sql


@pytest.mark.parametrize(
    ("joins", "kind", "fans_out"),
    [
        # extra's id beside the id orders and users fold: DuckDB folds the
        # items' id into theirs, a float -- 200 for an order of 100 -- and
        # other databases may refuse it: no id is a key.
        (
            "JOIN users u USING (id) JOIN extra x ON o.extra_id = x.id "
            "JOIN order_items i USING (order_id, id)",
            "FLOAT",
            True,
        ),
        (
            "JOIN users u USING (id) JOIN extra x ON o.extra_id = x.id "
            "JOIN order_items i USING (order_id, id)",
            "INTEGER",
            True,
        ),
        # Without it the fold is known: of one kind, a key.
        (
            "JOIN users u USING (id) JOIN order_items i USING (order_id, id)",
            "FLOAT",
            True,
        ),
        (
            "JOIN users u USING (id) JOIN order_items i USING (order_id, id)",
            "INTEGER",
            False,
        ),
    ],
)
def test_a_fold_of_unknown_members_proves_no_key(
    joins: str, kind: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology(
            [
                _table(
                    "orders",
                    ["order_id", "id", "extra_id", "total"],
                    pk=["order_id"],
                    types={"id": kind},
                ),
                _table("users", ["id", "name"], pk=["id"], types={"id": kind}),
                _table("extra", ["id", "note"], pk=["id"]),
                _table(
                    "order_items",
                    ["id", "order_id", "qty"],
                    pk=["id"],
                    fks=[_named_fk("order_id", "orders")],
                ),
            ]
        ).graph,
        "http://example.com/ontology/",
    )
    sql = f"SELECT *, SUM(o.total) FROM orders o {joins} GROUP BY ALL"
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("outputs", "fans_out"),
    [
        # What the star surely returns, less what it leaves out or replaces.
        ("i.* EXCLUDE (qty)", False),
        ("i.* REPLACE (qty + 1 AS qty)", False),
        ("i.* RENAME (item_id AS k)", False),
        ("i.* EXCLUDE (item_id)", True),
        ("i.* REPLACE (0 AS item_id)", True),
        ("* EXCLUDE (qty)", False),
        ("* EXCLUDE (item_id)", True),
    ],
)
@pytest.mark.parametrize("read", ["order_items", "x"], ids=["table", "cte"])
def test_group_by_all_over_a_modified_star_of_its_own(
    outputs: str, fans_out: bool, read: str
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    with_ = "WITH x AS (SELECT * FROM order_items) " if read == "x" else ""
    sql = (
        f"{with_}SELECT {outputs}, SUM(o.total) FROM orders o "
        f"JOIN {read} i USING (order_id) GROUP BY ALL"
    )
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("body", "fans_out"),
    [
        # A name returned twice: both read (ClickHouse 25.8 returns both).
        ("SELECT order_id, * EXCEPT (item_id) FROM order_items", True),
        ("SELECT item_id, order_id, item_id FROM order_items", False),
        # ClickHouse reads item_id as the alias beside it: qty, twice.
        ("SELECT item_id, qty AS item_id, order_id FROM order_items", True),
        # Case and all: Item_ID is another name, item_id the column.
        ("SELECT item_id, qty AS Item_ID, order_id FROM order_items", False),
        # Qualified, or of a star, a column stays one -- returned as
        # s.item_id beside the alias -- and each item keeps its group.
        ("SELECT s.item_id, qty AS item_id, order_id FROM order_items s", False),
        ("SELECT *, qty AS item_id FROM order_items", False),
        ("SELECT *, s.item_id AS item_id FROM order_items s", False),
        # The alias is read wherever a name is: k is qty.
        ("SELECT item_id AS k, qty AS item_id, order_id FROM order_items", True),
        # Within an alias read through, the name is the column: qty is qty,
        # order_id order_id, and item_id is left to key the group.
        ("SELECT order_id AS qty, qty AS order_id, item_id FROM order_items", False),
    ],
)
@pytest.mark.parametrize("outputs", ["i.*", "*"])
def test_clickhouse_reads_a_relation_returning_a_name_twice(
    body: str, fans_out: bool, outputs: str
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        f"WITH x AS ({body}) SELECT {outputs}, SUM(o.total) FROM orders o "
        "JOIN x i USING (order_id) GROUP BY ALL"
    )
    findings = validator.validate(sql, "clickhouse").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("dialect", "body", "outputs", "fans_out"),
    [
        # DuckDB: item_id, then the alias as item_id_1 -- qty.
        (
            "duckdb",
            "SELECT item_id, qty AS item_id, order_id FROM order_items",
            "i.item_id_1",
            True,
        ),
        (
            "duckdb",
            "SELECT item_id, qty AS item_id, order_id FROM order_items",
            "i.item_id",
            False,
        ),
        (
            "duckdb",
            "SELECT order_id, * EXCLUDE (item_id) FROM order_items",
            "i.order_id_1",
            True,
        ),
        # ClickHouse: the qualified column returned as s.item_id, the alias
        # as item_id.
        (
            "clickhouse",
            "SELECT s.item_id, qty AS item_id, order_id FROM order_items s",
            "i.item_id",
            True,
        ),
        (
            "clickhouse",
            "SELECT s.item_id, qty AS item_id, order_id FROM order_items s",
            "i.`s.item_id`",
            False,
        ),
    ],
)
def test_a_name_a_relation_repeats_is_read_as_the_database_names_it(
    dialect: str, body: str, outputs: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        f"WITH x AS ({body}) SELECT {outputs}, SUM(o.total) FROM orders o "
        "JOIN x i USING (order_id) GROUP BY ALL"
    )
    findings = validator.validate(sql, dialect).fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("sql", "fans_out"),
    [
        # y reads x, whose second item_id DuckDB calls item_id_1 (qty): y
        # returns item_id, item_id_1, order_id and order_id again.
        (
            "WITH x AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
            "y AS (SELECT *, order_id FROM x) "
            "SELECT i.item_id_1, SUM(o.total) FROM orders o "
            "JOIN y i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "WITH x AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
            "y AS (SELECT *, order_id FROM x) "
            "SELECT i.item_id, SUM(o.total) FROM orders o "
            "JOIN y i USING (order_id) GROUP BY ALL",
            False,
        ),
        # A star over x, joined by USING: y is item_id_1 and order_id.
        (
            "WITH x AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
            "y AS (SELECT * EXCLUDE (item_id) FROM x) "
            "SELECT i.*, SUM(o.total) FROM orders o "
            "JOIN y i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "WITH x AS (SELECT item_id, qty AS item_id, order_id FROM order_items), "
            "y AS (SELECT * EXCLUDE (item_id_1) FROM x) "
            "SELECT i.*, SUM(o.total) FROM orders o "
            "JOIN y i USING (order_id) GROUP BY ALL",
            False,
        ),
        (
            "SELECT i.*, SUM(o.total) FROM orders o JOIN (SELECT * EXCLUDE "
            "(item_id) FROM (SELECT item_id, qty AS item_id, order_id "
            "FROM order_items) x) i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "WITH x AS (SELECT order_id, * EXCLUDE (item_id) FROM order_items), "
            "y AS (SELECT * EXCLUDE (qty) FROM x) "
            "SELECT i.*, SUM(o.total) FROM orders o "
            "JOIN y i USING (order_id) GROUP BY ALL",
            True,
        ),
        # A USING join inside x returns order_id once: no order_id_1.
        (
            "WITH x AS (SELECT * FROM order_items JOIN order_meta USING (order_id)) "
            "SELECT i.* EXCLUDE (item_id), SUM(o.total) FROM orders o "
            "JOIN x i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "WITH x AS (SELECT * FROM order_items JOIN order_meta USING (order_id)) "
            "SELECT i.* EXCLUDE (qty), SUM(o.total) FROM orders o "
            "JOIN x i USING (order_id) GROUP BY ALL",
            False,
        ),
    ],
)
def test_a_relation_reading_one_that_repeats_a_name(sql: str, fans_out: bool) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse", "postgres"])
@pytest.mark.parametrize("join", ["USING (order_id)", "ON i.order_id = o.order_id"])
@pytest.mark.parametrize(
    ("outputs", "fans_out"),
    [
        # Each line beside its order, folded by order_id: joined by it
        # again, a line is still one row, so its own group.
        ("i.item_id", False),
        ("i.*", False),
        ("i.order_id, i.customer_id", True),
    ],
)
def test_a_column_a_relation_folds_is_one_column_to_its_reader(
    dialect: str, join: str, outputs: str, fans_out: bool
) -> None:
    if dialect == "postgres" and outputs == "i.*":
        pytest.skip("PostgreSQL has no GROUP BY ALL")
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    grouping = "ALL" if dialect != "postgres" else outputs
    sql = (
        "WITH x AS (SELECT * FROM order_items JOIN orders m USING (order_id)) "
        f"SELECT {outputs}, SUM(o.total) FROM orders o JOIN x i {join} "
        f"GROUP BY {grouping}"
    )
    findings = validator.validate(sql, dialect).fan_trap_findings
    assert bool(findings) is fans_out, sql


_LINES_WITH_ORDER = "x AS (SELECT * FROM order_items JOIN orders m USING (order_id))"


@pytest.mark.parametrize(
    ("dialect", "sql", "fans_out"),
    [
        # Each order once per line, passed on by the outer join.
        (
            "duckdb",
            f"WITH {_LINES_WITH_ORDER} SELECT o.order_id, SUM(o.total) "
            "FROM orders o LEFT JOIN x i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "duckdb",
            f"WITH {_LINES_WITH_ORDER} SELECT o.customer_id, SUM(o.total) "
            "FROM x i RIGHT JOIN orders o USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "duckdb",
            f"WITH {_LINES_WITH_ORDER} SELECT o.customer_id, SUM(o.total) "
            "FROM orders o FULL JOIN x i USING (order_id) GROUP BY ALL",
            True,
        ),
        (
            "postgres",
            f"WITH {_LINES_WITH_ORDER} SELECT o.order_id, SUM(o.total) "
            "FROM orders o LEFT JOIN x i USING (order_id) GROUP BY o.order_id",
            True,
        ),
        (
            "clickhouse",
            f"WITH {_LINES_WITH_ORDER} SELECT o.order_id, SUM(o.total) "
            "FROM orders o LEFT JOIN x i USING (order_id) GROUP BY ALL",
            True,
        ),
        # One group per line: an order's total once in each.
        (
            "duckdb",
            f"WITH {_LINES_WITH_ORDER} SELECT i.item_id, SUM(o.total) "
            "FROM orders o LEFT JOIN x i USING (order_id) GROUP BY ALL",
            False,
        ),
        # Pre-aggregated: one row per order, nothing repeats.
        (
            "duckdb",
            "WITH x AS (SELECT order_id, SUM(qty) AS q FROM order_items "
            "GROUP BY order_id) SELECT o.customer_id, SUM(o.total), SUM(x.q) "
            "FROM orders o LEFT JOIN x ON x.order_id = o.order_id GROUP BY ALL",
            False,
        ),
        # A line's order and its customer: one row per line.
        (
            "duckdb",
            "WITH x AS (SELECT o.order_id, c.name FROM orders o JOIN customers c "
            "ON c.customer_id = o.customer_id) SELECT x.name, SUM(i.qty) "
            "FROM order_items i LEFT JOIN x ON x.order_id = i.order_id GROUP BY ALL",
            False,
        ),
    ],
)
def test_an_outer_join_to_a_relation_of_joins_is_judged(
    dialect: str, sql: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    findings = validator.validate(sql, dialect).fan_trap_findings
    assert bool(findings) is fans_out, sql


def _shop_with_item_kinds(order_kind: str, line_kind: str) -> OBQCValidator:
    """orders.item_id and the lines' key of the SQL types given."""
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology(
            [
                _table(
                    "orders",
                    ["order_id", "total", "item_id"],
                    pk=["order_id"],
                    types={
                        "order_id": "INTEGER",
                        "total": "INTEGER",
                        "item_id": order_kind,
                    },
                ),
                _table(
                    "order_items",
                    ["item_id", "order_id", "qty"],
                    pk=["item_id"],
                    fks=[_named_fk("order_id", "orders")],
                    types={
                        "item_id": line_kind,
                        "order_id": "INTEGER",
                        "qty": "INTEGER",
                    },
                ),
            ]
        ).graph,
        "http://example.com/ontology/",
    )
    return validator


@pytest.mark.parametrize(
    ("dialect", "order_kind", "line_kind", "body", "fans_out"),
    [
        # A COALESCE the query writes of an integer and a float is a float:
        # 16777216 and 16777217 are one value of it (DuckDB: 200 for 100).
        (
            "duckdb",
            "FLOAT",
            "INTEGER",
            "SELECT COALESCE(i.item_id, o.item_id) AS item_id, o.total "
            "FROM order_items i JOIN orders o "
            "ON o.item_id = i.item_id AND o.order_id = i.order_id",
            True,
        ),
        # The column USING folds is DuckDB's left one, as it is.
        (
            "duckdb",
            "FLOAT",
            "INTEGER",
            "SELECT * FROM order_items i JOIN orders o USING (order_id, item_id)",
            False,
        ),
        # PostgreSQL casts the folded column to their common type: a BIGINT
        # and a DOUBLE PRECISION key fold into one double.
        (
            "postgres",
            "DOUBLE PRECISION",
            "BIGINT",
            "SELECT * FROM order_items JOIN orders USING (order_id, item_id)",
            True,
        ),
        (
            "postgres",
            "BIGINT",
            "BIGINT",
            "SELECT * FROM order_items JOIN orders USING (order_id, item_id)",
            False,
        ),
    ],
)
def test_a_folded_column_is_a_key_only_where_it_keeps_the_keys_values(
    dialect: str, order_kind: str, line_kind: str, body: str, fans_out: bool
) -> None:
    validator = _shop_with_item_kinds(order_kind, line_kind)
    sql = f"WITH x AS ({body}) SELECT item_id, SUM(total) FROM x GROUP BY item_id"
    findings = validator.validate(sql, dialect).fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("on", "where", "fans_out"),
    [
        # Only the orders without a line, each once (DuckDB: 50) -- in
        # parentheses too.
        ("i.order_id = o.order_id", "i.order_id IS NULL", False),
        ("i.order_id = o.order_id", "(i.order_id IS NULL)", False),
        ("(i.order_id = o.order_id)", "i.order_id IS NULL", False),
        (
            "((i.order_id = o.order_id))",
            "(o.total > 0 AND (i.order_id IS NULL))",
            False,
        ),
        # A matched line may have no qty: its order is repeated.
        ("i.order_id = o.order_id", "i.qty IS NULL", True),
    ],
)
def test_an_outer_join_keeping_only_unmatched_rows_repeats_nothing(
    on: str, where: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        f"WITH {_LINES_WITH_ORDER} SELECT SUM(o.total) FROM orders o "
        f"LEFT JOIN x i ON {on} WHERE {where}"
    )
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    "joined",
    [
        "order_items m RIGHT JOIN x ON m.order_id = x.order_id AND m.qty > 20",
        "x LEFT JOIN order_items m ON m.order_id = x.order_id AND m.qty > 20",
    ],
)
def test_an_anti_join_keeps_the_repeats_of_the_side_it_keeps(joined: str) -> None:
    """x repeats each order per line; keeping its unmatched rows keeps those.

    DuckDB: 200 for an order of 100.
    """
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        "WITH x AS (SELECT o.order_id, o.total FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id) "
        f"SELECT SUM(x.total) FROM {joined} WHERE m.order_id IS NULL"
    )
    assert validator.validate(sql, "duckdb").fan_trap_findings, sql


@pytest.mark.parametrize(
    ("orders", "fans_out"),
    [
        # A CTE named orders casts item_id: its kind is not the table's.
        ("orders", True),
        ("orders2", True),
    ],
)
def test_a_cte_shadowing_a_table_has_no_kind_of_its_columns(
    orders: str, fans_out: bool
) -> None:
    validator = _shop_with_item_kinds("BIGINT", "BIGINT")
    sql = (
        f"WITH {orders} AS (SELECT order_id, item_id::double precision AS item_id, "
        "total FROM orders), lines AS (SELECT item_id AS k, o.total "
        f"FROM order_items i JOIN {orders} o USING (order_id, item_id)) "
        "SELECT k, SUM(total) FROM lines GROUP BY k"
    )
    findings = validator.validate(sql, "postgres").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize("last", [True, False])
def test_every_branch_is_judged_with_its_outer_joins_inner(last: bool) -> None:
    """17 branches, each a relation of joins: the one that repeats orders shows."""
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    one_per_order = [
        "SELECT m.order_id FROM order_meta m JOIN order_meta n "
        f"ON n.order_id = m.order_id WHERE m.note = 'n{k}'"
        for k in range(16)
    ]
    per_line = (
        "SELECT i.order_id FROM order_items i "
        "JOIN order_meta n ON n.order_id = i.order_id"
    )
    branches = [*one_per_order, per_line] if last else [per_line, *one_per_order]
    sql = (
        "SELECT SUM(o.total) FROM orders o LEFT JOIN ("
        + " UNION ALL ".join(branches)
        + ") u ON u.order_id = o.order_id"
    )
    assert validator.validate(sql, "duckdb").fan_trap_findings


@pytest.mark.parametrize(
    ("body", "outputs", "fans_out"),
    [
        # As ClickHouse reads it by default k is item_id; under
        # prefer_column_name_to_alias, qty. Both readings are judged.
        ("SELECT qty AS k, item_id AS qty, order_id FROM order_items", "i.k", True),
        ("SELECT item_id AS k, qty AS item_id, order_id FROM order_items", "i.k", True),
        # Under both readings, k is item_id.
        ("SELECT item_id AS k, qty AS q, order_id FROM order_items", "i.k", False),
        # The filter reads the column or the alias: no key either way.
        (
            "SELECT qty AS item_id, order_id FROM order_items WHERE item_id > 0",
            "i.*",
            True,
        ),
    ],
)
def test_clickhouse_alias_and_column_readings_are_both_judged(
    body: str, outputs: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        f"WITH x AS ({body}) SELECT {outputs}, SUM(o.total) FROM orders o "
        "JOIN x i USING (order_id) GROUP BY ALL"
    )
    findings = validator.validate(sql, "clickhouse").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("kind", "fans_out"),
    [
        # DuckDB returns the folded item_id once, the float of orders: two
        # lines of order 1 compare equal to it, and no key holds.
        ("FLOAT", True),
        ("INTEGER", False),
    ],
)
def test_a_natural_join_to_a_relation_repeating_a_name_folds(
    kind: str, fans_out: bool
) -> None:
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology(
            [
                _table(
                    "orders",
                    ["order_id", "total", "item_id"],
                    pk=["order_id"],
                    types={"item_id": kind},
                ),
                _table(
                    "order_items",
                    ["item_id", "order_id", "qty"],
                    pk=["item_id"],
                    fks=[_named_fk("order_id", "orders")],
                ),
            ]
        ).graph,
        "http://example.com/ontology/",
    )
    sql = (
        "WITH x AS (SELECT item_id, qty AS item_id, order_id FROM order_items) "
        "SELECT *, SUM(o.total) FROM orders o NATURAL JOIN x i GROUP BY ALL"
    )
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    ("chain", "fans_out"),
    [
        (
            "x0 AS (SELECT COLUMNS('.*') FROM order_items), "
            "x AS (SELECT COLUMNS('order_id|qty') FROM x0)",
            True,
        ),
        (
            "x0 AS (SELECT COLUMNS('.*') FROM order_items), "
            "x1 AS (SELECT COLUMNS('.*') FROM x0), "
            "x AS (SELECT COLUMNS('order_id|qty') FROM x1)",
            True,
        ),
        (
            "x0 AS (SELECT COLUMNS('.*') FROM order_items), "
            "x AS (SELECT COLUMNS('id') FROM x0)",
            False,
        ),
    ],
)
def test_columns_reading_columns_is_written_out(chain: str, fans_out: bool) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    sql = (
        f"WITH {chain} SELECT i.*, SUM(o.total) FROM orders o "
        "JOIN x i USING (order_id) GROUP BY ALL"
    )
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


def test_a_column_of_a_relation_outside_a_fold_is_its_own_key() -> None:
    """orders and users fold id; order_items keeps its own (DuckDB: two ids)."""
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology(
            [
                _table("users", ["id", "name"], pk=["id"]),
                _table("orders", ["id", "total"], pk=["id"]),
                _table(
                    "lines",
                    ["id", "order_id", "qty"],
                    pk=["id"],
                    fks=[
                        {
                            "column": "order_id",
                            "referenced_table": "orders",
                            "referenced_column": "id",
                        }
                    ],
                ),
            ]
        ).graph,
        "http://example.com/ontology/",
    )
    sql = (
        "SELECT *, SUM(o.total) FROM orders o JOIN users u USING (id) "
        "JOIN lines i ON o.id = i.order_id GROUP BY ALL"
    )
    assert validator.validate(sql, "duckdb").fan_trap_findings == []


@pytest.mark.parametrize(
    ("sql", "fans_out"),
    [
        # A NATURAL join folds no column orders lacks: item_id holds.
        (
            "WITH x AS (SELECT * EXCLUDE (qty) FROM order_items) "
            "SELECT *, SUM(o.total) FROM orders o NATURAL JOIN x i GROUP BY ALL",
            False,
        ),
        (
            "WITH r AS (SELECT * EXCLUDE (customer_id) FROM orders) "
            "SELECT *, SUM(o.total) FROM r o NATURAL JOIN order_items i "
            "GROUP BY ALL",
            False,
        ),
        (
            "WITH x AS (SELECT * EXCLUDE (item_id) FROM order_items) "
            "SELECT *, SUM(o.total) FROM orders o NATURAL JOIN x i GROUP BY ALL",
            True,
        ),
        (
            "WITH x AS (SELECT * EXCLUDE (qty) FROM order_items) "
            "SELECT *, SUM(o.total) FROM orders o NATURAL LEFT JOIN x i "
            "GROUP BY ALL",
            False,
        ),
    ],
)
def test_group_by_all_over_a_natural_join(sql: str, fans_out: bool) -> None:
    validator = OBQCValidator()
    validator.load_ontology(_ontology(NAMED).graph, "http://example.com/ontology/")
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is fans_out, sql


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT * EXCLUDE (qty) FROM order_items) "
        "SELECT *, SUM(o.total) FROM orders o NATURAL JOIN x i GROUP BY ALL",
        "WITH x AS (SELECT * EXCLUDE (qty) FROM order_items) "
        "SELECT *, SUM(o.total) FROM orders o NATURAL LEFT JOIN x i GROUP BY ALL",
        "SELECT *, SUM(o.total) FROM orders o NATURAL JOIN order_items i "
        "GROUP BY ALL",
        "SELECT *, SUM(o.total) FROM orders o "
        "JOIN order_items i USING (order_id, item_id) GROUP BY ALL",
    ],
)
@pytest.mark.parametrize("kind", ["FLOAT", "INTEGER"])
def test_group_by_all_takes_a_folded_key_only_of_one_kind(sql: str, kind: str) -> None:
    """orders.item_id FLOAT folds two item keys into one: 16777216 and
    16777217 both equal 16777216.0, and the order's total is summed twice
    (200 for 100, reproduced through MCP). Of one kind, the join pairs each
    order with one item at most.
    """
    orders = _table(
        "orders",
        ["order_id", "total", "item_id"],
        pk=["order_id"],
        types={"item_id": kind},
    )
    items = _table(
        "order_items",
        ["item_id", "order_id", "qty"],
        pk=["item_id"],
        fks=[_named_fk("order_id", "orders")],
    )
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([orders, items]).graph, "http://example.com/ontology/"
    )
    findings = validator.validate(sql, "duckdb").fan_trap_findings
    assert bool(findings) is (kind == "FLOAT"), sql


@pytest.mark.parametrize("read", _ORDERS_READ, ids=["table", "cte", "derived"])
@pytest.mark.parametrize("dialect", ["duckdb", "clickhouse"])
def test_a_schema_named_like_its_table_hides_no_column_of_it(
    read: Callable[[str], str], dialect: str
) -> None:
    """The table orders in the schema orders: 400 for 300 through a CTE.

    sqlglot found the star's columns of ``FROM orders`` under the schema's
    name, returned none, and the reader's o.total read nothing.
    """
    validator = OBQCValidator()
    validator.load_ontology(
        _ontology([dataclasses.replace(t, schema="orders") for t in NAMED]).graph,
        "http://example.com/ontology/",
    )
    sql = read(
        "SELECT SUM(o.total) FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id"
    )
    result = validator.validate(sql, dialect)
    assert [f["kind"] for f in result.fan_trap_findings] == [
        "measure_across_fan_out"
    ], sql


def test_a_chain_of_ctes_is_judged_once_per_cte() -> None:
    """Each CTE reads the one before twice: 2**n paths, n steps.

    Judged along every path, a chain of 30 never finished, before the
    limits on writing CTEs in were reached.
    """
    looked_up: list[str] = []

    def star_known(table: sqlglot.exp.Table) -> bool | None:
        looked_up.append(table.name)
        return True if table.name == "orders" else None

    for depth in (6, 30):
        looked_up.clear()
        chain = ["c0 AS (SELECT * FROM orders)"] + [
            f"c{n} AS (SELECT * FROM c{n - 1} UNION ALL SELECT * FROM c{n - 1})"
            for n in range(1, depth + 1)
        ]
        tree = sqlglot.parse_one(
            f"WITH {', '.join(chain)} SELECT *, COUNT(*) FROM c{depth} GROUP BY 2",
            read="duckdb",
        )
        derived_inlining._unplace_positions(tree, star_known)
        assert looked_up.count("orders") == 1
        assert len(looked_up) <= 2 * depth + 2
        # Every star is known: position 2 stays the place it names.
        assert not any(
            unplaced(key) for key in tree.find(sqlglot.exp.Group).expressions
        )


@pytest.mark.parametrize(
    "sql",
    [
        # A recursive CTE reads itself: its star is not taken as known.
        "WITH RECURSIVE r AS (SELECT * FROM orders UNION ALL SELECT * FROM r) "
        "SELECT *, COUNT(*) FROM r GROUP BY 2",
        # Inside the CTE orders, orders is the table: not taken as known.
        "WITH orders AS (SELECT * FROM orders) SELECT *, COUNT(*) FROM orders "
        "GROUP BY 2",
    ],
)
def test_a_cte_read_while_it_is_judged_has_no_star_known(sql: str) -> None:
    tree = sqlglot.parse_one(sql, read="duckdb")
    derived_inlining._unplace_positions(tree, lambda table: True)
    assert all(unplaced(key) for key in tree.args["group"].expressions)


def test_ordinals_without_a_count_of_the_star_are_not_trusted() -> None:
    """An ontology from before oba:starColumnCount numbered a computed column too.

    Read by its ordinals, * was seven columns wide and 7 one of them, so the
    generator's repeats went unseen: 200 for 100.
    """
    generator = _with_computed_column(True)
    seven = STAR_THEN_GENERATOR.format("1, 2, 3, 4, 5, 6, 7")
    counted = OBQCValidator()
    counted.load_ontology(generator.graph, "http://example.com/ontology/")
    # Where * does return it, as the count says, 7 is its place.
    assert counted.validate(seven, "clickhouse").is_valid
    generator.graph.remove((None, generator.oba_ns.starColumnCount, None))
    legacy = OBQCValidator()
    legacy.load_ontology(generator.graph, "http://example.com/ontology/")
    assert not legacy.validate(seven, "clickhouse").is_valid


def test_clickhouse_reads_a_name_of_two_tables_from_the_first(
    named: OBQCValidator,
) -> None:
    """ClickHouse sums o.total over one join (single_join_prefer_left_table)."""
    over = "SELECT SUM(total) FROM orders o JOIN shipments s ON s.order_id = o.order_id"
    assert _blocked_on_clickhouse(named, over)
    # Elsewhere the name is refused: no total is wrong.
    assert named.validate(over, dialect="duckdb").fan_trap_findings == []
    # Read from the shipments, each once.
    lines = (
        "SELECT SUM(total) FROM shipments s JOIN orders o ON o.order_id = s.order_id"
    )
    assert not _blocked_on_clickhouse(named, lines)
    # In a join's ON as well: order_id is the order's.
    on = (
        "SELECT SUM(o.total) FROM orders o " "JOIN shipments s ON s.order_id = order_id"
    )
    assert _blocked_on_clickhouse(named, on)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT qty, o.total FROM orders o "
        "LEFT SEMI JOIN order_items i ON i.order_id = o.order_id",
        "SELECT o.total FROM orders o "
        "SEMI JOIN order_items i ON i.order_id = o.order_id WHERE i.qty > 1",
        "SELECT qty FROM orders o ANTI JOIN order_items i ON i.order_id = o.order_id",
    ],
)
def test_clickhouse_reads_the_table_a_semi_join_tests_for(
    named: OBQCValidator, sql: str
) -> None:
    """ClickHouse 25.8 shows its columns, a match's or an ANTI join's defaults."""
    assert named.validate(sql, dialect="clickhouse").is_valid
    if "qty," in sql or "SELECT qty" in sql:
        # DuckDB shows none of them.
        assert _column_issues(named, sql) == [
            "Column 'qty' not found in any referenced table"
        ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(o.total) FROM order_items i JOIN orders o ON o.id = order_id",
        "SELECT SUM(o.total) FROM order_items i, orders o WHERE o.id = order_id",
    ],
)
def test_an_unqualified_column_ties_a_join_to_its_table(
    school: OBQCValidator, sql: str
) -> None:
    """order_id is the line's: each order once per line, as with i.order_id."""
    result = school.validate(sql, dialect="duckdb")
    assert not result.is_valid
    assert [f["kind"] for f in result.fan_trap_findings] == ["measure_across_fan_out"]
