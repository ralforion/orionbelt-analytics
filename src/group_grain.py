# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Tables whose rows a GROUP BY keeps once per group.

A join that repeats a table's rows inflates a total over that table, unless
the grouping separates the repeats::

    SELECT s.id, SUM(c.credits)
    FROM students s
    JOIN student_courses sc ON sc.student_id = s.id
    JOIN courses c ON c.id = sc.course_id
    GROUP BY s.id

joins each course once per student taking it, and sums each course once per
student: the bridge's key is the pair (student_id, course_id), so a course and
a student match one bridge row. Without the GROUP BY, or grouped by
``s.name``, which two students may share, a course is counted once per
student.

Worked out as functional dependencies: from the measured table's key and the
grouping keys, a column equal to a known one is known (join and WHERE
equalities, a column equal to a constant, and one equal to a scalar subquery
that reads at most one outer column, which is then known), and a table whose
whole declared primary key is known is known entirely. A measured table's
rows are kept once per group when every table of the SELECT ends up known.
An aggregate without GROUP BY makes one group of every row, so there the
measured table's key alone has to fix the others: ``SUM(o.total)`` over
``orders JOIN payments p`` with ``p.id = (SELECT MAX(p2.id) ... WHERE
p2.order_id = o.id)`` sums each order once. Only what is certain counts:

- a value of the column's own kind only (an exact number, an approximate
  one, text, a date, ...): any other is cast, and a cast can make two keys
  one value -- '1' and '01' are two text keys and both equal 1, and the
  BIGINT keys 9007199254740992 and 9007199254740993 both equal the double
  9007199254740992e0. A join carries something only between columns known
  to hold the same kind; a column of unknown kind fixes nothing;
- in a scalar subquery, names resolved as SQL resolves them, from the
  innermost query out: a table answers to its alias when it has one, a
  bare column to the nearest table that has it; a subquery reading two
  outer columns, or one that cannot be placed, fixes nothing, and neither
  does one reading an outer column of text or of no known kind -- a
  collation can make two texts equal that encode() tells apart;
- a grouping key only of a column of known kind: grouping by DuckDB's text
  may put 'a' and 'A' in one group;

- declared primary keys only: without one, a table may repeat anything;
- equalities that hold for every row: conjuncts, not OR alternatives;
- across an outer join, only from the side it keeps to the side it may fill
  with NULLs, whose missing row is still one row; none across a FULL join;
- inner, outer and cross joins only: the rows an ANTI join keeps fail its
  condition, and SEMI, ASOF, POSITIONAL, ClickHouse's ANY and ARRAY joins
  match rows otherwise;
- plain tables of the schema only: a CTE, a derived table, UNNEST or a
  table function may hold any number of rows per key;
- plain grouping keys: ROLLUP and CUBE add groups, and an expression
  (``date_trunc(...)``) fixes no column. A bare GROUP BY ALL groups by every
  output holding no aggregate; of those, plain columns and plain stars
  (``s.*``) are its keys -- leaving out an output only makes the groups
  coarser, never finer than the database's. With anything after it
  (``GROUP BY ALL ROLLUP (x)``) ALL is the set quantifier, not judged;
- a grouping modifier changes the groups: ROLLUP, CUBE, GROUPING SETS,
  ClickHouse's WITH TOTALS (a row over all rows) -- only plain keys and a
  bare GROUP BY ALL are judged;
- a name may be read two ways: ClickHouse takes ``student_id`` for an alias
  -- of the same SELECT, anywhere in it, or a scalar ``WITH 0 AS
  student_id`` -- before a column of that name, other databases the column.
  A grouping key or output read either way has to keep a table once under
  each reading; an equality or a window over such a name proves nothing;
- a row generator multiplies rows before they are grouped: ClickHouse's
  ``arrayJoin`` (in WHERE or an output), ``UNNEST`` -- none is judged;
- a table renamed by a column alias list (``AS oi(qty, order_id, id)``) is
  not judged: its key may now go by another column's name;
- a window aggregate sums across the groups (``SUM(o.total) OVER ()``), so a
  table it reads is kept once per group for nothing.
"""

from __future__ import annotations

import functools
import re
import warnings
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import product
from math import prod

from sqlglot import exp

#: A column of one table reference in the SELECT: (alias, column), lower-cased.
Ref = tuple[str, str]

_GROUPING_SETS = (exp.Rollup, exp.Cube, exp.GroupingSets)

#: Combinations of readings tried before ambiguous keys count for nothing.
_MAX_READINGS = 64


@dataclass(frozen=True)
class Keyed:
    """A table of the schema, as far as keys go."""

    #: Its declared primary key, lower-cased; empty when it has none.
    primary_key: tuple[str, ...]
    #: All of its columns, lower-cased.
    columns: tuple[str, ...]
    #: The kind of value each column holds, in the order of *columns*:
    #: "exact" (integer; a decimal with its digits, :func:`decimal_kind`), "approx" (float, double), "text", "date",
    #: "boolean", "uuid", "binary" or "interval"; "" where it is not known,
    #: and for a timestamp or time of day, which a time zone can merge. Only
    #: a value of a key's own kind fixes the key.
    kinds: tuple[str, ...] = ()
    #: How many columns ``SELECT *`` returns of it, where its columns'
    #: places are known (``oba:columnOrdinal``); None where they are not.
    width: int | None = None
    #: Which of *columns* ``SELECT *`` returns, where that is known: not
    #: ClickHouse's MATERIALIZED columns, MySQL's INVISIBLE ones -- which a
    #: ClickHouse sorting key, its primary key, may hold. None where it is
    #: not known: a star then stands for no column it is sure to return.
    star: tuple[str, ...] | None = None

    def kind(self, column: str) -> str:
        """The kind of value *column* holds; "" when not known."""
        if column in self.columns:
            at = self.columns.index(column)
            if at < len(self.kinds):
                return self.kinds[at]
        return ""


#: The table a reference reads; None when it is no table of the schema.
Catalog = Callable[[exp.Table], Keyed | None]

# Directions an equality carries what is known.
_BOTH, _FORWARD = "both", "forward"

#: The function a rewrite writes in place of a grouping key by position whose
#: output it cannot place (:mod:`src.derived_inlining`): one behind a star
#: whose columns it does not know, which it wrote out as a guess. The key may
#: name any output.
UNPLACED = "_oba_unplaced"


#: The key of a table's ``meta`` naming the UNION ALLs it is written in for,
#: as one branch of each (:mod:`src.derived_inlining`): the others' rows are
#: beside it, though the query judged does not show them. Of a constant's too:
#: the others may return another value in its place.
BRANCH_OF = "oba_branch_of"


#: The key of a constant's ``meta`` naming the UNION ALLs whose branches it
#: tells apart: each returns another constant in its place (``'web' AS
#: source``, ``'store'``), so rows of one value are one branch's.
LABEL_OF = "oba_label_of"


def unplace(key: exp.Expr) -> exp.Expr:
    """*key*, a grouping key by position, as one whose output is not known."""
    return exp.Anonymous(this=UNPLACED, expressions=[key])


def unplaced(key: exp.Expr) -> bool:
    """Whether *key* is a grouping key whose output is not known (:func:`unplace`)."""
    return isinstance(key, exp.Anonymous) and key.name.lower() == UNPLACED


#: On a row generator, that each reader of its relation is known to be left
#: one of the rows it makes.
ONE_READ = "one_read"

#: Functions that turn one row into several where they are selected:
#: DuckDB's UNNEST, ClickHouse's arrayJoin and Spark's explode (sqlglot's
#: Explode and its kin), PostgreSQL's generate_series, Spark's inline.
ROW_GENERATORS: tuple[type[exp.Expr], ...] = (
    exp.Explode,
    exp.Unnest,
    exp.ExplodingGenerateSeries,
    exp.Inline,
)


def _generator_repeats(
    select: exp.Select, catalog: Catalog | None = None, dialect: str = ""
) -> bool:
    """Whether a row generator of *select* repeats the rows it aggregates.

    One in an output, outside any aggregate, runs after the aggregate:
    PostgreSQL, DuckDB and ClickHouse sum once and repeat the sum, grouped
    or not. Unless something before the aggregate reads it -- or an output
    built on it (``a + 1 AS b``): the GROUP BY by ALL, by its position or
    in any key (``GROUP BY (a)``, ``GROUP BY a + 0``), WHERE, a join, an
    aggregate (``SUM(total * a)``), where ClickHouse expands the rows
    first, counting each twice for ``arrayJoin([1, 1]) AS a``. HAVING,
    ORDER BY and other outputs read it after. One that stands anywhere
    else -- inside an aggregate, in WHERE or the GROUP BY, as a joined
    relation (``CROSS JOIN UNNEST(...)``) -- repeats every row before it
    is aggregated. *catalog* says how many columns a star stands for
    (:func:`_groups_by`), and *dialect* which relations it reads.
    """
    group = select.args.get("group")
    # The outputs a generator stands in, by position.
    generated: set[int] = set()
    for node in select.find_all(*ROW_GENERATORS):
        if node.find_ancestor(exp.Select) is not select:
            continue
        child, parent = node, node.parent
        while parent is not None and parent is not select:
            if isinstance(parent, exp.AggFunc):
                return True
            child, parent = parent, parent.parent
        position = next(
            (i for i, p in enumerate(select.expressions) if p is child), None
        )
        if position is None:
            return True
        generated.add(position)
    if not generated:
        return False
    # And those reading one by its alias, however many aliases away.
    names: set[str] = set()
    while True:
        names |= {
            select.expressions[i].alias.lower()
            for i in generated
            if isinstance(select.expressions[i], exp.Alias)
        }
        more = {
            i
            for i, p in enumerate(select.expressions)
            if i not in generated and _reads_name(p, names, select)
        }
        if not more:
            break
        generated |= more
    if group is not None:
        widths = [
            _width(output, select, catalog, dialect) for output in select.expressions
        ]
        if any(_groups_by(group, widths, i) for i in generated):
            return True
    for column in select.find_all(exp.Column):
        if (
            column.table
            or column.name.lower() not in names
            or column.find_ancestor(exp.Select) is not select
        ):
            continue
        child, parent = column, column.parent
        while parent is not None and parent is not select:
            if isinstance(parent, exp.AggFunc):
                return True
            child, parent = parent, parent.parent
        if child.arg_key in _BEFORE_AGGREGATE:
            return True
    return False


#: The clauses of a SELECT whose values are read before it aggregates.
_BEFORE_AGGREGATE = frozenset(
    {"from", "from_", "joins", "laterals", "where", "prewhere", "group"}
)


def _reads_name(node: exp.Expr, names: set[str], select: exp.Select) -> bool:
    """Whether *node* reads one of *names* unqualified, in *select* itself."""
    value = node.this if isinstance(node, exp.Alias) else node
    return any(
        not column.table
        and column.name.lower() in names
        and column.find_ancestor(exp.Select) is select
        for column in value.find_all(exp.Column)
    )


#: How many outputs one output of a SELECT stands for, at least and at
#: most; None for no bound.
Width = tuple[int, int | None]


def _groups_by(group: exp.Group, widths: Sequence[Width], position: int) -> bool:
    """Whether *group* reads the SELECT's output at *position*.

    By ALL, or by its position (:func:`grouping_position`): counted from 1,
    or from the end for a negative one -- ClickHouse reads ``GROUP BY -1`` as
    the last output. A key reading it by its alias is a column of that name
    (:func:`_generator_repeats`). Each output takes the places *widths*
    gives it (:func:`_width`): a star before it whose columns are not known
    leaves its place open -- in ``SELECT *, arrayJoin(...) AS a ... GROUP
    BY ..., 8`` ClickHouse counts the star's columns first -- so any place
    it could have counts. A key whose output a rewrite could not place
    (:func:`unplaced`) may be any.
    """
    if group.args.get("all") or any(unplaced(key) for key in group.expressions):
        return True

    def places(spans: Sequence[Width]) -> Width:
        """The places an output may have after (or before) *spans*."""
        highest = [high for _, high in spans]
        return 1 + sum(low for low, _ in spans), (
            None if None in highest else 1 + sum(h or 0 for h in highest)
        )

    first, last = places(widths[:position]), places(widths[position + 1 :])
    for item in group.expressions:
        place = grouping_position(item)
        if place is None or place == 0:
            continue
        low, high = first if place > 0 else last
        if low <= abs(place) and (high is None or abs(place) <= high):
            return True
    return False


def grouping_position(key: exp.Expr) -> int | None:
    """The output a grouping key names by its position, or None.

    An integer literal, in parentheses, signed, or written in hex or binary:
    ClickHouse reads ``GROUP BY (1)``, ``+1``, ``0x1`` and ``0b1`` as the
    first output and ``-1`` as the last -- not ``1.0``, ``1e0``, ``0 + 1``
    or a cast.
    """
    sign = 1
    while isinstance(key, (exp.Paren, exp.Pos, exp.Neg)):
        if isinstance(key, exp.Neg):
            sign = -sign
        key = key.this
    try:
        if isinstance(key, exp.Literal) and not key.is_string and key.name.isdigit():
            return sign * int(key.name)
        if isinstance(key, exp.HexString) and key.args.get("is_integer"):
            return sign * int(key.name, 16)
        if isinstance(key, exp.BitString):
            return sign * int(key.name, 2)
    except ValueError:
        return None
    return None


def _width(
    output: exp.Expr, select: exp.Select, catalog: Catalog | None, dialect: str
) -> Width:
    """How many outputs *output* of *select* stands for (:data:`Width`).

    One, but for a star (:func:`expands`): a plain ``*`` or ``t.*`` stands
    for its tables' columns where *catalog* knows how many ``SELECT *``
    returns (:attr:`Keyed.width`) -- ``*`` for every relation in sight, a
    SEMI join's tested one only in ClickHouse (:func:`only_tests`) -- and a
    star otherwise for any number: one with ``EXCEPT`` or ``REPLACE``,
    ``COLUMNS(...)``, a pattern, or beside a relation whose columns are not
    known, a join by ``USING`` or ``NATURAL``, which folds two into one.
    """
    if not expands(output, dialect):
        return 1, 1
    unknown: Width = 0, None
    if catalog is None:
        return unknown
    if isinstance(output, exp.Star) and not any(output.args.values()):
        joins = select.args.get("joins") or []
        if any(
            join.args.get("using") or (join.args.get("method") or "").upper()
            for join in joins
        ):
            return unknown
        from_ = select.args.get("from_") or select.args.get("from")
        relations = [from_.this] if from_ is not None else []
        relations += [join.this for join in joins if not only_tests(join, dialect)]
    elif (
        isinstance(output, exp.Column)
        and isinstance(output.this, exp.Star)
        and not any(output.this.args.values())
        and output.table
    ):
        name = output.table.lower()
        relations = [
            node
            for node in _relations(select)
            if (node.alias_or_name or "").lower() == name
        ]
        if len(relations) != 1:
            return unknown
    else:
        return unknown
    total = 0
    for relation in relations:
        if (
            not isinstance(relation, exp.Table)
            or relation.args.get("joins")
            or relation.args.get("pivots")
        ):
            return unknown
        keyed = catalog(relation)
        if keyed is None or keyed.width is None:
            return unknown
        total += keyed.width
    return (total, total) if relations else unknown


def _relations(select: exp.Select) -> list[exp.Expr]:
    """The relations of *select*: its ``FROM`` and its joins."""
    from_ = select.args.get("from_") or select.args.get("from")
    return ([from_.this] if from_ is not None else []) + [
        join.this for join in select.args.get("joins") or []
    ]


# Join kinds whose condition holds for every row they produce, one row per
# match.
_PLAIN_KINDS = frozenset({"", "INNER", "OUTER", "CROSS", "STRAIGHT_JOIN"})

#: Dialects whose SEMI and ANTI joins show the relation they test for after
#: the join: ClickHouse reads its columns -- a match's values, an ANTI
#: join's defaults -- in WHERE, the outputs and ``*``.
_TESTED_SHOWN = frozenset({"clickhouse"})


def only_tests(join: exp.Join, dialect: str = "") -> bool:
    """Whether *join* only tests for its relation, read in its ``ON`` alone.

    A SEMI or ANTI join keeps or drops the rows before it. DuckDB, Spark and
    Databricks show none of the tested relation's columns after it: a later
    join may take its alias again (``SEMI JOIN users x ... JOIN order_items
    x``), and ``WHERE`` reads a name of it as an enclosing query's.
    ClickHouse shows them (:data:`_TESTED_SHOWN`).
    """
    return (join.args.get("kind") or "").upper() in (
        "SEMI",
        "ANTI",
    ) and dialect not in _TESTED_SHOWN


#: Columns folded into one by USING or NATURAL joins, lower-cased: name ->
#: (the relations folded into it, those the database reads it from).
Merged = dict[str, tuple[frozenset[str], tuple[str, ...]]]


@dataclass(frozen=True)
class Folds:
    """What the USING and NATURAL joins of a SELECT compare (:func:`folded`).

    Columns and relations are lower-cased; a relation goes by its alias, or
    its name when it has none.
    """

    #: Per USING or NATURAL join's index, each column it compares -> the
    #: relations whose column of that name the database compares it with:
    #: the one it is read from, two after a FULL join (their COALESCE).
    compared: dict[int, dict[str, list[str]]]
    #: The same, with every relation folded into that column before: each
    #: holds its value wherever it has a row, so the joined rows pair with
    #: each of theirs. In ``order_meta m JOIN orders o USING (order_id) LEFT
    #: JOIN order_items i USING (order_id)`` the lines pair with the orders,
    #: though ``order_id`` is read from ``order_meta``.
    held: dict[int, dict[str, list[str]]]
    #: Per join index, the columns folded before it, which its ``ON`` reads
    #: unqualified; one more entry, after the last join, for what the
    #: SELECT's outputs, WHERE and GROUP BY read. Column -> (the relations
    #: folded into it, those the database reads it from).
    read: list[Merged]

    def read_at(self, position: int | None = None) -> Merged:
        """The folded columns read at the join at *position*, or after all."""
        return self.read[-1 if position is None else position]


def folded(
    select: exp.Select,
    columns: Callable[[exp.Expr], Collection[str] | None],
    dialect: str = "",
) -> Folds:
    """What each USING or NATURAL join of *select* compares (:class:`Folds`).

    ``JOIN order_items i USING (order_id)`` compares its ``order_id`` with
    that of the one relation before it that has one; NATURAL, every column
    the joined relation shares with them. After it the two are one column,
    which a later join by that name compares as SQL does: the earlier
    one's after an inner, LEFT, SEMI or ANTI join, the joined one's after
    a RIGHT join, either after a FULL join, whose column is their
    COALESCE. A name two relations before it have, not folded into one, or
    none has, compares nothing; so does a NATURAL join beside a relation
    whose columns are not known.

    Args:
        select: The SELECT.
        columns: The lower-cased columns of a relation, or None when not
            known (a CTE, a derived table): such a relation holds none.
        dialect: The sqlglot dialect, which decides what a SEMI or ANTI
            join leaves in sight (:func:`only_tests`).
    """
    from_ = select.args.get("from_") or select.args.get("from")
    seen: dict[str, Collection[str] | None] = {}
    if from_ is not None and from_.this.alias_or_name:
        seen[from_.this.alias_or_name.lower()] = columns(from_.this)
    # A column folded into one: the relations holding it, and whose it is.
    members: dict[str, set[str]] = {}
    readers: dict[str, list[str]] = {}
    compared: dict[int, dict[str, list[str]]] = {}
    held: dict[int, dict[str, list[str]]] = {}
    read: list[Merged] = []
    for index, join in enumerate(select.args.get("joins") or []):
        read.append(
            {name: (frozenset(members[name]), tuple(readers[name])) for name in readers}
        )
        node = join.this
        joined = (node.alias_or_name or "").lower()
        own = columns(node)
        names: list[str] | None
        if join.args.get("using"):
            names = [
                item.name.lower()
                for item in join.args["using"]
                if isinstance(item, (exp.Identifier, exp.Column)) and item.name
            ]
        elif (join.args.get("method") or "").upper() == "NATURAL":
            known = [cols for cols in seen.values() if cols is not None]
            names = (
                [c for c in own if any(c in cols for cols in known)]
                if own is not None and len(known) == len(seen)
                else None
            )
        else:
            names = []
        if names:
            these: dict[str, list[str]] = {}
            holding: dict[str, list[str]] = {}
            for name in names:
                holders = {
                    alias
                    for alias, cols in seen.items()
                    if cols is not None and name in cols
                }
                if not holders or (own is not None and name not in own):
                    continue
                if len(holders) == 1:
                    these[name] = sorted(holders)
                    members[name] = holders
                elif name in readers and holders <= members[name]:
                    these[name] = list(readers[name])
                else:
                    continue
                holding[name] = [
                    *these[name],
                    *sorted(members[name] - set(these[name])),
                ]
                side = (join.args.get("side") or "").upper()
                members[name] = members[name] | {joined}
                if side == "RIGHT":
                    readers[name] = [joined]
                elif side == "FULL":
                    readers[name] = [*these[name], joined]
                else:
                    readers[name] = these[name]
            if these:
                compared[index] = these
                held[index] = holding
        if not only_tests(join, dialect) and joined:
            seen[joined] = own
    read.append(
        {name: (frozenset(members[name]), tuple(readers[name])) for name in readers}
    )
    return Folds(compared, held, read)


def kept_once(select: exp.Select, catalog: Catalog, dialect: str = "") -> set[str]:
    """The tables of *select* whose rows its GROUP BY keeps once per group.

    Args:
        select: An aggregating SELECT.
        catalog: Keys and columns of each table it reads.
        dialect: The sqlglot dialect, which decides how a number is read.

    Returns:
        Lower-cased names of the tables whose every reference is kept once.
    """
    grain = _grain(select, catalog, dialect=dialect)
    if grain is None:
        return set()
    tables, edges = grain.tables, grain.edges
    # One branch of a UNION ALL fixed to a row leaves the others' rows, each
    # repeating the tables beside the union; a branch's own rows are its own.
    unions = _unions(select)
    every = frozenset().union(*unions.values())
    return grain.holding(
        lambda alias, known: (
            every <= unions.get(alias, frozenset())
            and _all_known(alias, tables, edges, known, grain.lookups)
        )
    )


def one_row_per_group(
    select: exp.Select, catalog: Catalog, dialect: str = ""
) -> set[str]:
    """The tables of *select* of which each group holds at most one row.

    Those whose whole declared key the grouping keys fix, or a constant:
    ``SUM(DISTINCT o.total) ... GROUP BY o.id`` adds one order's total per
    group, however often a join repeats it. An aggregate without GROUP BY
    makes one group of every row, which only a constant narrows.

    Args:
        select: An aggregating SELECT.
        catalog: Keys and columns of each table it reads.
        dialect: The sqlglot dialect, which decides how a number is read.

    Returns:
        Lower-cased names of the tables whose every reference is one row.
    """
    # A table without a key never becomes one row, but it cannot make
    # another table's row more than one either.
    grain = _grain(select, catalog, require_key=False, dialect=dialect)
    if grain is None:
        return set()
    tables, edges = grain.tables, grain.edges
    # What a branch of a UNION ALL fixes, another may fix otherwise: only what
    # the tables beside the union fix alone makes one of them one row.
    unions = _unions(select)
    branches = {alias for alias, of in unions.items() if of}
    own = [e for e in edges if not {e[0][0], e[1][0]} & branches]
    return grain.holding(
        lambda alias, known: (
            alias not in branches
            and alias in _whole(tables, own, {r for r in known if r[0] not in branches})
        )
    )


def _unions(select: exp.Select) -> dict[str, frozenset[int]]:
    """The UNION ALLs each relation of *select* is a branch of (:data:`BRANCH_OF`).

    Not one whose branches a grouping key, or a constant ``WHERE`` compares,
    tells apart (:data:`LABEL_OF`): each group holds one branch's rows.
    """
    apart = _told_apart(select)
    return {
        node.alias_or_name.lower(): node.meta.get(BRANCH_OF, frozenset()) - apart
        for node in _relations(select)
    }


def _told_apart(select: exp.Select) -> frozenset[int]:
    """The UNION ALLs of which each group of *select* holds one branch's rows.

    Those grouped by a label as it is or as text: another cast may make one
    value of two labels, ``'01'`` and ``'1'`` as an integer. And those of
    which ``WHERE`` compares a label with a constant of its own kind that the
    query states there: with a number ``'01'`` and ``'1'`` both equal ``1``,
    and a value that a union's branch returns, its own label too, may be
    another in the next branch (:data:`BRANCH_OF`).
    """

    def label(node: exp.Expr) -> frozenset[int]:
        value = node.unalias().unnest()
        while isinstance(value, exp.Cast) and _is_unbounded_text(value.to):
            value = value.this.unnest()
        found: frozenset[int] = value.meta.get(LABEL_OF, frozenset())
        return found

    apart: frozenset[int] = frozenset()
    group = select.args.get("group")
    if group is not None:
        # Under ROLLUP and the like nothing is kept once (_grain).
        every = group.args.get("all") and not group.expressions
        for key in select.expressions if every else group.expressions:
            apart |= label(key)
    where = select.args.get("where")
    for test in _conjuncts(where.this if where is not None else None):
        if isinstance(test, exp.EQ):
            left, right = test.this.unnest(), test.expression.unnest()
            if (
                isinstance(left, exp.Literal)
                and isinstance(right, exp.Literal)
                and left.is_string == right.is_string
            ):
                for of, stated in ((left, right), (right, left)):
                    if not stated.meta.get(BRANCH_OF):
                        apart |= label(of)
    return apart


def _is_unbounded_text(to: exp.Expr) -> bool:
    """Whether a cast to *to* keeps every text and whole number apart."""
    return (
        isinstance(to, exp.DataType)
        and to.this in (exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR)
        and not to.expressions
    )


@dataclass(frozen=True)
class _Grain:
    """What a SELECT's grouping and equalities say, for the rules above."""

    tables: dict[str, tuple[str, Keyed]]
    edges: list[tuple[Ref, Ref, str]]
    pinned: set[Ref]
    #: Per grouping key, what it may stand for (see :meth:`_Names.readings`).
    keys: list[list[Ref | None]]
    #: Tables a window function reads, which no grouping keeps once.
    windowed: set[str]
    #: Relations of which a row of those before them meets one at most ->
    #: those before them (:func:`_lookups`).
    lookups: dict[str, frozenset[str]]

    def holding(self, test: Callable[[str, set[Ref]], bool]) -> set[str]:
        """The tables whose every reference passes *test* under each reading.

        *test* gets a reference's alias and the columns the grouping keys and
        constants fix.
        """
        by_name: dict[str, list[str]] = {}
        for alias, (name, _) in self.tables.items():
            by_name.setdefault(name, []).append(alias)

        def passing(grouped: set[Ref]) -> set[str]:
            known = self.pinned | grouped
            return {
                name
                for name, aliases in by_name.items()
                if all(test(alias, known) for alias in aliases)
            }

        keys = self.keys
        settled = {r for readings in keys if len(readings) == 1 for r in readings if r}
        open_keys = [readings for readings in keys if len(readings) > 1]
        if prod(len(readings) for readings in open_keys) > _MAX_READINGS:
            open_keys = []  # too many to try: those keys fix nothing
        found: set[str] | None = None
        for choice in product(*open_keys):
            this = passing(settled | {r for r in choice if r})
            found = this if found is None else found & this
        return (found or set()) - self.windowed


def _grain(
    select: exp.Select, catalog: Catalog, require_key: bool = True, dialect: str = ""
) -> _Grain | None:
    """What *select*'s grouping says, or None where it settles nothing.

    *require_key*: settle nothing when a table has no declared key.
    """
    group = select.args.get("group")
    if group is None:
        # No GROUP BY: an aggregate makes one group of every row, so a table
        # is kept once when its own key fixes one row of every other table.
        # A window aggregate groups nothing: it keeps every row.
        if not any(
            agg.find_ancestor(exp.Select, exp.Window) is select
            for agg in select.find_all(exp.AggFunc)
        ):
            return None
        every_output = False
        group_keys: list[exp.Expr] = []
    else:
        # Plain keys and a bare ALL only: ROLLUP, CUBE, GROUPING SETS and WITH
        # TOTALS add rows over several groups -- and whatever sqlglot adds next.
        if any(v for k, v in group.args.items() if k not in ("expressions", "all")):
            return None
        every_output = bool(group.args.get("all"))
        if every_output and group.expressions:
            return None  # GROUP BY ALL x: the set quantifier
        if not every_output and (
            not group.expressions
            or any(isinstance(key, _GROUPING_SETS) for key in group.expressions)
        ):
            return None
        group_keys = list(group.expressions)
    if _generator_repeats(select, catalog, dialect):
        return None  # arrayJoin, UNNEST: rows multiplied before grouping
    tables = _tables(select, catalog, require_key)
    if tables is None:
        return None
    names = _Names(select, tables)
    edges, pinned = _equalities(names, catalog, dialect)
    if edges is None:
        return None
    windowed = _windowed(names)
    if windowed is None:
        return None
    # What each key may stand for: one reading, or several when a name is
    # both a column and an alias.
    keys = (
        _output_readings(names, dialect)
        if every_output
        else [_group_readings(key, names, dialect) for key in group_keys]
    )
    # A key fixes its column only where grouping keeps distinct values apart:
    # a column of no known kind -- DuckDB's text, whose collation may put 'a'
    # and 'A' in one group -- fixes nothing.
    keys = [
        [r if r is None or tables[r[0]][1].kind(r[1]) else None for r in readings]
        for readings in keys
    ]
    return _Grain(tables, edges, pinned, keys, windowed, _lookups(select))


#: Join kinds that match a row before them with one joined row at most, or
#: only test for one.
_ONE_MATCH_KINDS = frozenset({"SEMI", "ANTI", "ANY"})


def _is_lookup(join: exp.Join) -> bool:
    """Whether *join* adds one row at most to each row before it."""
    if (join.args.get("side") or "").upper() not in ("", "LEFT"):
        return False
    return (join.args.get("method") or "").upper() == "ASOF" or (
        not join.args.get("method")
        and (join.args.get("kind") or "").upper() in _ONE_MATCH_KINDS
    )


def _lookups(select: exp.Select) -> dict[str, frozenset[str]]:
    """The relations of *select* joined as lookups -> those before each."""
    from_ = select.args.get("from_") or select.args.get("from")
    before = [from_.this.alias_or_name.lower()] if from_ is not None else []
    found: dict[str, frozenset[str]] = {}
    for join in select.args.get("joins") or []:
        name = join.this.alias_or_name.lower()
        if _is_lookup(join):
            found[name] = frozenset(before)
        before.append(name)
    return found


def _output_readings(names: _Names, dialect: str = "") -> list[list[Ref | None]]:
    """The columns a bare GROUP BY ALL groups by: its unaggregated outputs.

    Every dialect with GROUP BY ALL groups by each output holding no
    aggregate. A plain column never holds one -- unless its name is read as
    an alias that does -- and a plain star stands for columns: ``s.*`` all
    of s's that it returns (:attr:`Keyed.star`), ``*`` every table's. Where
    which those are is not known, it stands for none: every column would
    take in a key that ClickHouse computes and ``*`` leaves out. Expressions
    are left out -- they fix no column -- and a star with EXCLUDE, REPLACE
    or RENAME stands for the rest (:func:`_left_out`).

    ``*`` returns a column a USING or NATURAL join folds once, of the value
    the database reads it from: each table's column folded in where all
    hold one kind -- an integer and a float compare equal across two keys,
    and a database may cast the column to their common type -- and none
    after a FULL join, whose column is the COALESCE of two.

    Returns:
        Per output key, what it may stand for (see :meth:`_Names.readings`).
    """
    tables = names.tables
    keys: list[list[Ref | None]] = []
    merged: Merged | None = None
    unsure: set[Ref] = set()
    for projection in names.select.selects:
        own = projection if isinstance(projection, exp.Alias) else None
        node = _unwrapped(projection.this if own is not None else projection)
        star = node.this if isinstance(node, exp.Column) else node
        if isinstance(star, exp.Star):
            left_out = _left_out(star, dialect)
            if left_out is None:
                continue
            plain = not isinstance(node, exp.Column)
            if plain and merged is None:
                shares = folded(
                    names.select,
                    lambda relation: (
                        tables[(relation.alias or relation.name).lower()][1].columns
                        if isinstance(relation, exp.Table)
                        and (relation.alias or relation.name).lower() in tables
                        else None
                    ),
                    dialect,
                )
                merged = shares.read_at()
                unsure = _unsure(names.select, tables, shares, dialect)
            aliases = (
                [node.table.lower()] if isinstance(node, exp.Column) else list(tables)
            )
            for alias in aliases:
                returned = tables[alias][1].star if alias in tables else None
                for c in returned or ():
                    if c in left_out or (plain and (alias, c) in unsure):
                        continue
                    members, readers = (merged or {}).get(c, (frozenset(), ()))
                    if not plain or alias not in members:
                        # Not folded, or folded of others: its own column.
                        keys.append([(alias, c)])
                        continue
                    if alias != min(members) or len(readers) != 1:
                        continue
                    kinds = {
                        tables[m][1].kind(c) if m in tables else "" for m in members
                    }
                    if common_kind(kinds):
                        keys.extend([[(m, c)] for m in sorted(members) if m in tables])
        elif isinstance(node, exp.Column):
            keys.append(names.readings(node, own))
    return keys


def _left_out(star: exp.Star, dialect: str = "") -> set[str] | None:
    """The columns *star* does not group by itself: left out or replaced.

    A star with ``EXCLUDE`` or ``EXCEPT``, ``REPLACE`` or ``RENAME`` still
    returns the rest (a renamed column as itself), compared without case --
    leaving out more where ClickHouse tells two names apart by it. None of a
    pattern -- ``ILIKE``, or a string in ClickHouse's ``EXCEPT``, which
    names no column -- whose columns are not known here.
    """
    if {key for key, value in star.args.items() if value} - {
        "except_",
        "replace",
        "rename",
    }:
        return None
    left: set[str] = set()
    for entry in star.args.get("except_") or []:
        if isinstance(entry, exp.Literal) and entry.is_string and dialect != "duckdb":
            return None
        left.add(entry.name.lower())
    left |= {
        alias.alias.lower()
        for alias in star.args.get("replace") or []
        if isinstance(alias, exp.Alias)
    }
    return left


def _unsure(
    select: exp.Select,
    tables: dict[str, tuple[str, Keyed]],
    shares: Folds,
    dialect: str = "",
) -> set[Ref]:
    """The columns a USING or NATURAL join names whose fold is not known.

    Where :func:`folded` finds no one relation before the join a name is
    read from -- two have it, not folded into one, as in ``o JOIN u USING
    (id) JOIN x ON ... JOIN i USING (order_id, id)``, which DuckDB folds into
    the earlier ``id`` and other databases may refuse or read otherwise --
    each relation's column of that name, the joined one's too, may be the
    one ``*`` returns folded: none is a key.
    """
    from_ = select.args.get("from_") or select.args.get("from")
    before = [(from_.this.alias_or_name or "").lower()] if from_ is not None else []
    unsure: set[Ref] = set()

    def holds(alias: str, name: str) -> bool:
        return alias in tables and name in tables[alias][1].columns

    for index, join in enumerate(select.args.get("joins") or []):
        joined = (join.this.alias_or_name or "").lower()
        if join.args.get("using"):
            listed = {
                item.name.lower()
                for item in join.args["using"]
                if isinstance(item, (exp.Identifier, exp.Column)) and item.name
            }
        elif (join.args.get("method") or "").upper() == "NATURAL":
            listed = {
                c
                for c in (tables[joined][1].columns if joined in tables else ())
                if any(holds(alias, c) for alias in before)
            }
        else:
            listed = set()
        for name in listed - set(shares.compared.get(index, {})):
            unsure |= {(a, name) for a in [*before, joined] if holds(a, name)}
        if not only_tests(join, dialect):
            before.append(joined)
    return unsure


def _windowed(names: _Names) -> set[str] | None:
    """Tables a window function of the SELECT takes values from.

    None when one of its columns cannot be placed: any table may be read.
    """
    select, tables = names.select, names.tables
    found: set[str] = set()
    for window in select.find_all(exp.Window):
        if window.find_ancestor(exp.Select) is not select:
            continue
        for column in window.this.find_all(exp.Column):
            if column.find_ancestor(exp.Select) is not select:
                continue
            ref = names.certain(column)
            if ref is None:
                return None
            found.add(tables[ref[0]][0])
    return found


def _tables(
    select: exp.Select, catalog: Catalog, require_key: bool = True
) -> dict[str, tuple[str, Keyed]] | None:
    """Each FROM and JOIN reference by alias; None if any is no keyed table.

    Without *require_key*, a table of the schema with no declared key is
    taken too: its columns are known, and it is never one row.
    """
    from_ = select.args.get("from_") or select.args.get("from")
    nodes = [from_.this] if from_ is not None else []
    nodes += [join.this for join in select.args.get("joins") or []]
    tables: dict[str, tuple[str, Keyed]] = {}
    for node in nodes:
        if (
            not isinstance(node, exp.Table)
            or not node.name
            or node.args.get("joins")
            or node.args.get("pivots")
        ):
            return None
        alias_node = node.args.get("alias")
        if isinstance(alias_node, exp.TableAlias) and alias_node.args.get("columns"):
            # Renamed columns: the key may now go by another column's name.
            return None
        keyed = catalog(node)
        if keyed is None or (require_key and not keyed.primary_key):
            return None
        alias = (node.alias or node.name).lower()
        if alias in tables:
            return None
        tables[alias] = (node.name.lower(), keyed)
    return tables or None


def _conjuncts(condition: exp.Expr | None) -> Iterator[exp.Expr]:
    """The tests *condition* requires of every row: AND's operands, not OR's."""
    if condition is None:
        return
    node = condition.unnest() if isinstance(condition, exp.Paren) else condition
    if isinstance(node, exp.And):
        yield from _conjuncts(node.this)
        yield from _conjuncts(node.expression)
    else:
        yield node


def _ref(column: exp.Expr, tables: dict[str, tuple[str, Keyed]]) -> Ref | None:
    """The table reference *column* belongs to, if that is certain."""
    if not isinstance(column, exp.Column) or isinstance(column.this, exp.Star):
        return None
    name = column.name.lower()
    if column.table:
        alias = column.table.lower()
        if alias in tables and name in tables[alias][1].columns:
            return alias, name
        return None
    owners = [alias for alias, (_, keyed) in tables.items() if name in keyed.columns]
    return (owners[0], name) if len(owners) == 1 else None


def _sources(select: exp.Select, catalog: Catalog) -> dict[str, Keyed | None]:
    """What each FROM and JOIN item of *select* is called, and its table.

    A table answers to its alias when it has one, and only then to it:
    ``order_items`` inside ``FROM order_items i2`` is some other reference.
    None for an item that is no table of the schema (a derived table, a
    CTE, UNNEST), whose columns are not known; "" for one without a name.
    """
    from_ = select.args.get("from_") or select.args.get("from")
    nodes = [from_.this] if from_ is not None else []
    nodes += [join.this for join in select.args.get("joins") or []]
    found: dict[str, Keyed | None] = {}
    for node in nodes:
        name = (getattr(node, "alias_or_name", "") or "").lower()
        alias = node.args.get("alias")
        renamed = isinstance(alias, exp.TableAlias) and bool(alias.args.get("columns"))
        # A column alias list renames the table's columns: x.id may read
        # another column, so none of them is known by its name.
        known = isinstance(node, exp.Table) and not renamed
        found[name] = catalog(node) if known else None
    return found


def _owner(column: exp.Column, top: exp.Select, catalog: Catalog) -> str | None:
    """Whether *column* belongs to *top* or a query in it, or lies outside.

    Resolved as SQL does, from the column's own query outward to *top*: a
    qualifier names the nearest item of that name, a bare column the nearest
    table that has it. "inner", "outer", or None when that is not certain --
    a bare column beside an item whose columns are unknown, one no table in
    sight has (perhaps an outer column, perhaps an output's alias), or one in
    a CTE body, which does not see the FROM of the query around it.
    """
    name = column.name.lower()
    node = column.find_ancestor(exp.Select)
    order = column.find_ancestor(exp.Order, exp.Select)
    if (
        not column.table
        and node is not None
        and order is node.args.get("order")
        and name in map(str.lower, node.named_selects)
    ):
        return "inner"  # An output, whose own columns are read where it is.
    while isinstance(node, exp.Select):
        sources = _sources(node, catalog)
        if column.table:
            if column.table.lower() in sources:
                return "inner"
        else:
            if any(keyed is None for keyed in sources.values()):
                return None
            if any(name in keyed.columns for keyed in sources.values() if keyed):
                return "inner"
        if node is top:
            return "outer" if column.table else None
        if isinstance(node.parent, exp.CTE):
            return None
        node = node.find_ancestor(exp.Select)
    return None


def _correlation(
    subquery: exp.Subquery, names: _Names, catalog: Catalog
) -> list[Ref] | None:
    """The columns of *names*' SELECT that a scalar subquery reads.

    A scalar subquery is one value for each value of the outer columns it
    reads: ``(SELECT MAX(p2.id) FROM payments p2 WHERE p2.order_id = o.id)``
    is one payment id per order. None when that cannot be told for certain
    (see :func:`_owner`), or a column read from outside is no column of the
    SELECT's own tables.
    """
    top = subquery.this
    if not isinstance(top, exp.Select):
        return None
    outer: list[Ref] = []
    for column in subquery.find_all(exp.Column):
        if isinstance(column.this, exp.Star):
            continue
        owner = _owner(column, top, catalog)
        if owner == "inner":
            continue
        ref = _ref(column, names.tables) if owner == "outer" else None
        if ref is None:
            return None
        outer.append(ref)
    return list(dict.fromkeys(outer))


#: Dialects that read a number written with a decimal point and no exponent
#: as an exact decimal. BigQuery and ClickHouse read it as a double; Dremio's
#: reading is not known here.
_EXACT_DECIMAL_DIALECTS = frozenset(
    {"postgres", "mysql", "snowflake", "duckdb", "databricks"}
)

#: Digits a number may have and be read exactly in each of those: DuckDB
#: reads a decimal wider than 38 digits as a double, and none of them reads
#: an integer of 18 digits as anything but an exact one.
_EXACT_DIGITS = 18


#: The digits a database's widest common decimal holds, before and after the
#: point: DuckDB, Snowflake and Databricks round a value to fit in.
_DECIMAL_DIGITS = 38

#: The digits of a 64-bit integer, unsigned.
_INTEGER_DIGITS = 20

_DECIMAL_KIND = re.compile(r"exact(?:\((\d+),(\d+)\))?")


def decimal_kind(precision: int, scale: int) -> str:
    """The kind of value a ``DECIMAL(precision, scale)`` holds.

    "exact" where every value is one of a 64-bit integer's; else with the
    digits before and after its point, which say what it may be compared or
    combined with unrounded (:func:`common_kind`).
    """
    whole = max(precision - scale, 0)
    if scale <= 0 and whole <= _INTEGER_DIGITS:
        return "exact"
    return f"exact({whole},{max(scale, 0)})"


def common_kind(kinds: Collection[str]) -> str:
    """The one kind values of *kinds* have when compared or combined; "" if none.

    Two decimals meet in one that holds the digits of both. Where that has
    more than the database's widest, it rounds: beside a ``DECIMAL(38,0)``,
    1.01 and 1.02 of a ``DECIMAL(38,2)`` are one value. One type stays as
    it is.
    """
    found = set(kinds)
    if len(found) == 1:
        return found.pop()
    shapes = [_DECIMAL_KIND.fullmatch(kind) for kind in found]
    if not shapes or not all(shapes):
        return ""
    digits = [
        (int(shape[1] or _INTEGER_DIGITS), int(shape[2] or 0))
        for shape in shapes
        if shape is not None
    ]
    whole, scale = (max(side) for side in zip(*digits, strict=True))
    if whole + scale > _DECIMAL_DIGITS:
        return ""
    return decimal_kind(whole + scale, scale)


def literal_kind(node: exp.Expr, dialect: str = "") -> str:
    """The kind of value a literal is in *dialect*; "" when not certain.

    "text" for a string. A number is "approx" with an exponent
    (``9007199254740992e0`` is a double); "exact" for an integer of up to
    18 digits, and for one with a decimal point in a dialect that reads it
    as a decimal; not certain beyond that -- DuckDB reads
    ``9007199254740992.000000000000000000000000`` as a double, BigQuery
    any ``1.5``.
    """
    if not isinstance(node, exp.Literal):
        return ""
    if node.is_string:
        return "text"
    written = str(node.this).lower()
    if "e" in written:
        return "approx"
    if sum(ch.isdigit() for ch in written) > _EXACT_DIGITS:
        return ""
    if "." in written:
        if dialect not in _EXACT_DECIMAL_DIALECTS:
            return ""
        digits = sum(ch.isdigit() for ch in written)
        return decimal_kind(digits, len(written.partition(".")[2]))
    return "exact"


def is_double(node: exp.Expr, dialect: str = "") -> bool:
    """Whether *dialect* reads the number *node* as a DOUBLE, or may.

    One with an exponent; one with a point where that makes no decimal, or of
    more digits than the widest has: DuckDB counts them all, leading zeros too.
    """
    if not isinstance(node, exp.Literal) or node.is_string:
        return False
    written = str(node.this).lower()
    if "e" in written:
        return True
    if "." not in written or dialect == "postgres":
        return False
    digits = sum(ch.isdigit() for ch in written)
    return dialect not in _EXACT_DECIMAL_DIALECTS or digits > _DECIMAL_DIGITS


def _value_kind(subquery: exp.Subquery, catalog: Catalog, dialect: str = "") -> str:
    """The kind of value a scalar subquery returns; "" when not known.

    Known for a constant, a column of one of its own tables, and the MAX,
    MIN or ANY_VALUE of one, which keep its kind.
    """
    top = subquery.this
    if not isinstance(top, exp.Select) or len(top.expressions) != 1:
        return ""
    value = _unwrapped(top.expressions[0].unalias())
    if isinstance(value, (exp.Max, exp.Min, exp.AnyValue)):
        value = _unwrapped(value.this)
    if isinstance(value, exp.Literal):
        return literal_kind(value, dialect)
    if not isinstance(value, exp.Column) or isinstance(value.this, exp.Star):
        return ""
    name = value.name.lower()
    sources = _sources(top, catalog)
    if value.table:
        keyed = sources.get(value.table.lower())
        return keyed.kind(name) if keyed else ""
    if any(keyed is None for keyed in sources.values()):
        return ""
    owners = [keyed for keyed in sources.values() if keyed and name in keyed.columns]
    return owners[0].kind(name) if len(owners) == 1 else ""


def _equalities(
    names: _Names, catalog: Catalog, dialect: str = ""
) -> tuple[list[tuple[Ref, Ref, str]] | None, set[Ref]]:
    """The equalities that carry what is known, and the columns a constant fixes.

    None for the edges when a join matches rows by no equality and is no
    lookup (POSITIONAL, ``RIGHT ASOF``); a lookup's condition carries nothing
    (:func:`_lookups`). A ``USING`` or ``NATURAL`` join compares what
    :func:`folded` says, as its ``ON`` would. A name also read as an alias compares no certain column: ClickHouse
    reads ``WHERE student_id = 0`` beside ``0 AS student_id`` as ``0 = 0``.

    A column equal to a scalar subquery is one value per value of the outer
    column the subquery reads, and a constant when it reads none: the latest
    payment of an order, ``p.id = (SELECT MAX(p2.id) ... WHERE p2.order_id =
    o.id)``, is one payment per order. When it reads several columns of one
    table, it is one value per key of that table.

    A value fixes a column only when it is of the column's own kind. Any
    other is cast, and a cast can make two keys equal to one value: '1' and
    '01' are two text keys and both equal 1; a double rounds two BIGINT keys
    to one. For the same reason a join carries something only between
    columns known to hold the same kind.
    """
    select = names.select
    edges: list[tuple[Ref, Ref, str]] = []
    pinned: set[Ref] = set()

    def kind(ref: Ref) -> str:
        return names.tables[ref[0]][1].kind(ref[1])

    def read(test: exp.Expr, joined: str | None, side: str) -> None:
        if not isinstance(test, exp.EQ):
            return
        left, right = test.this.unnest(), test.expression.unnest()
        a, b = names.certain(left), names.certain(right)
        if a and b:
            # Only between columns known to hold the same kind of value.
            if not common_kind({kind(a), kind(b)}):
                return
            if side == "":
                edges.append((a, b, _BOTH))
            elif side == "LEFT":
                # Toward the table the join may fill with NULLs only.
                if b[0] == joined and a[0] != joined:
                    edges.append((a, b, _FORWARD))
                elif a[0] == joined and b[0] != joined:
                    edges.append((b, a, _FORWARD))
            elif side == "RIGHT":
                if a[0] == joined and b[0] != joined:
                    edges.append((a, b, _FORWARD))
                elif b[0] == joined and a[0] != joined:
                    edges.append((b, a, _FORWARD))
            return
        for ref, value in ((a, right), (b, left)):
            if ref is None:
                continue
            if isinstance(value, exp.Literal):
                sources: list[Ref] | None = []
                value_kind = literal_kind(value, dialect)
            elif isinstance(value, exp.Query) and isinstance(
                value.parent, exp.Subquery
            ):
                # unnest() opens a subquery to the query inside it.
                sources = _correlation(value.parent, names, catalog)
                value_kind = _value_kind(value.parent, catalog, dialect)
            else:
                continue
            if sources is None:
                return
            if len(sources) > 1:
                # Several columns of one row: its key fixes them all.
                of = {alias for alias, _ in sources}
                own_key = names.tables[sources[0][0]][1].primary_key
                if len(of) > 1 or len(own_key) != 1:
                    return
                sources = [(sources[0][0], column) for column in own_key]
            if not common_kind({kind(ref), value_kind}):
                return
            # The outer column a subquery reads fixes its value only if equal
            # values of it are one value: text may be equal under a collation
            # and still differ to a function such as encode().
            if any(not kind(s) or kind(s) == "text" for s in sources):
                return
            # What an outer join's condition says holds for the side it may
            # fill with NULLs, from the side it keeps: after a LEFT JOIN the
            # joined table, from the others; after a RIGHT JOIN the others,
            # from the joined table.
            if side == "LEFT":
                holds = ref[0] == joined and all(s[0] != joined for s in sources)
            elif side == "RIGHT":
                holds = ref[0] != joined and all(s[0] == joined for s in sources)
            else:
                holds = side == ""
            if not holds:
                return
            if sources:
                edges.append((sources[0], ref, _FORWARD))
            else:
                pinned.add(ref)
            return

    # What a USING or NATURAL join compares, as its ON would say it.
    shared = folded(
        select,
        lambda node: (
            names.tables[(node.alias or node.name).lower()][1].columns
            if isinstance(node, exp.Table)
            else None
        ),
        dialect,
    )
    for index, join in enumerate(select.args.get("joins") or []):
        if only_tests(join, dialect) and (join.kind or "").upper() == "SEMI":
            # What its ON asks of the rows before it alone, each row kept has.
            tested = join.this.alias_or_name.lower()
            for test in _conjuncts(join.args.get("on")):
                of = {column.table.lower() for column in test.find_all(exp.Column)}
                if not of & {"", tested}:
                    read(test, None, "")
        if _is_lookup(join):
            continue
        if (join.args.get("method") or "").upper() not in ("", "NATURAL"):
            # ASOF and POSITIONAL match rows by no equality.
            return None, set()
        if (join.args.get("kind") or "").upper() not in _PLAIN_KINDS:
            return None, set()
        node = join.this
        joined = (
            (node.alias or node.name).lower() if isinstance(node, exp.Table) else None
        )
        side = (join.args.get("side") or "").upper()
        if side == "FULL":
            continue
        tests = list(_conjuncts(join.args.get("on")))
        for name, readers in shared.compared.get(index, {}).items():
            # A FULL join's column, the COALESCE of two, is neither's.
            if len(readers) == 1 and joined is not None:
                tests.append(
                    exp.EQ(
                        this=exp.column(name, table=readers[0]),
                        expression=exp.column(name, table=joined),
                    )
                )
        for test in tests:
            read(test, joined, side)
    where = select.args.get("where")
    # WHERE holds for every row it keeps, outer joins or not.
    for test in _conjuncts(where.this if where is not None else None):
        read(test, None, "")
    return edges, pinned


#: The longest pattern :func:`as_re2` reads, and the most repetitions it may
#: hold, without bound (``*``, ``+``, ``{n,}``) and in all: Python's re
#: backtracks, and RE2 -- the databases' -- does not.
_LONGEST_PATTERN = 200
_MOST_UNBOUNDED = 2
_MOST_REPEATS = 4

#: A repetition's bounds: ``{2}``, ``{2,}``, ``{2,5}``.
_BOUNDS = re.compile(r"\{(\d+)(,(\d*))?\}")


@functools.lru_cache(maxsize=256)
def as_re2(pattern: str) -> re.Pattern[str] | None:
    """*pattern* as Python's re reads it, where that is as RE2 reads it.

    DuckDB and ClickHouse match ``COLUMNS('...')`` with RE2: anywhere in a
    column's name, case and all. re finds the same columns and groups for a
    pattern of ASCII characters, ``.``, anchors, groups (``(...)``,
    ``(?:...)``), alternatives, classes and repetitions, and ``\\d``,
    ``\\w``, ``\\s`` (ASCII in both), with ``(?i)`` only in front. Anything
    else is None -- POSIX classes (``[[:alpha:]]``), ``\\pL``, ``\\Q``,
    ``\\z``, backreferences, lookaround, named groups, other flags -- and so
    is a pattern re could take long over: a repeated group, more than two
    repetitions without bound, more than four in all.
    """
    if len(pattern) > _LONGEST_PATTERN or not pattern.isascii():
        return None
    body = pattern.removeprefix("(?i)")
    unbounded = repeats = 0
    in_class = False
    # What came before: an "atom", a "group" closed, a "repeat", or "lazy".
    last = ""
    at = 0
    while at < len(body):
        char = body[at]
        if char == "\\":
            escaped = body[at + 1 : at + 2]
            if not escaped or (escaped.isalnum() and escaped not in "dDwWsS"):
                return None
            at, last = at + 2, "atom"
        elif in_class:
            # A set within a set, or what re would read as one ([[:alpha:]]).
            if char == "[" or body.startswith(("&&", "~~", "||", "--"), at):
                return None
            in_class, at, last = char != "]", at + 1, "atom"
        elif char == "[":
            in_class, at = True, at + 1
            at += body.startswith("^", at)
            at += body.startswith("]", at)
        elif char == "(":
            if body.startswith("(?", at) and not body.startswith("(?:", at):
                return None
            at, last = at + (3 if body.startswith("(?:", at) else 1), ""
        elif char in "*+?{":
            if char == "?" and last == "repeat":
                at, last = at + 1, "lazy"
                continue
            if last in ("repeat", "lazy", "group"):
                return None
            bounds = _BOUNDS.match(body, at) if char == "{" else None
            if char == "{" and bounds is None:
                return None
            if bounds is not None:
                unbounded += bool(bounds.group(2)) and not bounds.group(3)
                at = bounds.end()
            else:
                unbounded, at = unbounded + (char != "?"), at + 1
            repeats, last = repeats + 1, "repeat"
        else:
            at, last = at + 1, "group" if char == ")" else "atom"
    if in_class or unbounded > _MOST_UNBOUNDED or repeats > _MOST_REPEATS:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            return re.compile(pattern, re.ASCII)
    except (re.error, Warning):
        return None


def matcher_pattern(matcher: exp.Expr) -> re.Pattern[str] | None:
    """The pattern of ``COLUMNS('...')`` *matcher*, where :func:`as_re2` reads it."""
    call = matcher.expression if isinstance(matcher, exp.Dot) else matcher
    if isinstance(call, exp.Columns):
        argument = call.this
    elif isinstance(call, exp.Anonymous) and len(call.expressions) == 1:
        argument = call.expressions[0]
    else:
        return None
    if not (isinstance(argument, exp.Literal) and argument.is_string):
        return None
    return as_re2(argument.name)


def matched_table(expr: exp.Expr) -> str | None:
    """The table ClickHouse's ``COLUMNS(...)`` *expr* matches columns of.

    ``""`` for ``COLUMNS('x')``, which matches every table's, and ``c`` for
    ``c.COLUMNS('x')``, which sqlglot reads as a function under a dotted
    name. None when *expr* is neither.
    """
    if isinstance(expr, exp.Columns):
        return ""
    if (
        isinstance(expr, exp.Dot)
        and isinstance(expr.expression, exp.Anonymous)
        and expr.expression.name.upper() == "COLUMNS"
        and isinstance(expr.this, exp.Identifier)
    ):
        return expr.this.name
    return None


def spreading_matchers(projection: exp.Expr, dialect: str = "") -> list[str]:
    """The tables of the ``COLUMNS(...)`` making *projection* many outputs.

    See :func:`spreading_columns`.
    """
    return list(
        dict.fromkeys(
            table
            for node in spreading_columns(projection, dialect)
            if (table := matched_table(node)) is not None
        )
    )


def spreading_columns(projection: exp.Expr, dialect: str = "") -> list[exp.Expr]:
    """The ``COLUMNS(...)`` making *projection* many outputs.

    One output per column matched (see :func:`matched_table`). In
    ClickHouse only where it is the output itself, in parentheses or with
    ``APPLY``: inside a function or an operator the columns are its
    arguments, of one output -- ``concat(COLUMNS('name|email'), '!')`` is
    ``concat(name, email, '!')``. In DuckDB, and where the dialect is not
    known, anywhere in it outside a subquery: the whole output is repeated
    for each column -- ``lower(COLUMNS('name|email'))`` is ``lower(name)``
    and ``lower(email)``, named ``name`` and ``email`` -- but not where it is
    unpacked into a function's arguments (``*COLUMNS(...)``).
    """
    if dialect == "clickhouse":
        node = projection
        while isinstance(node, (exp.Paren, exp.Apply)):
            node = node.this
        table = matched_table(node)
        return [] if table is None or node.args.get("unpack") else [node]
    owner = projection.find_ancestor(exp.Query)
    return [
        node
        for node in projection.find_all(exp.Columns, exp.Dot)
        if matched_table(node) is not None
        and not node.args.get("unpack")
        and node.find_ancestor(exp.Query) is owner
    ]


def expands(projection: exp.Expr, dialect: str = "") -> bool:
    """Whether *projection* stands for any number of outputs.

    A star outside any function and any subquery, however wrapped: ``*``,
    ``t.*``, ``(*)``, ``((t.*))``, ``* APPLY(f)``, ``* LIKE 'e%'`` (sqlglot
    reads that as a comparison of the star). And ``COLUMNS(...)`` or
    ``t.COLUMNS(...)`` as *dialect* spreads it (:func:`spreading_matchers`).
    A star a function takes is one output (``COUNT(*)``, ``struct_pack(*)``),
    and so is a subquery's (``(SELECT * ...)``).
    """
    return holds_star(projection) or bool(spreading_matchers(projection, dialect))


def holds_star(projection: exp.Expr) -> bool:
    """Whether *projection* is a star that stands for outputs (:func:`expands`)."""
    select = projection.parent
    for star in projection.find_all(exp.Star):
        node = star.parent
        while node is not None and node is not select:
            if isinstance(node, (exp.Func, exp.Query)) and not isinstance(
                node, exp.Apply
            ):
                break
            node = node.parent
        else:
            return True
    return False


def output_at(
    expressions: Sequence[exp.Expr], key: exp.Expr, dialect: str = ""
) -> exp.Expr | None:
    """The output a positional grouping key names: ``GROUP BY 2``, the second.

    None when *key* is no position, it is past the outputs, or a star before
    it leaves its place open: in ``SELECT *, order_date ... GROUP BY 2`` the
    second output is the table's second column, not ``order_date``.
    """
    key = key.unnest() if isinstance(key, exp.Paren) else key
    if not (isinstance(key, exp.Literal) and not key.is_string):
        return None
    if not key.name.isdigit() or not 1 <= int(key.name) <= len(expressions):
        return None
    position = int(key.name)
    if any(expands(p, dialect) for p in expressions[:position]):
        return None
    return expressions[position - 1]


def _unwrapped(node: exp.Expr) -> exp.Expr:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


class _Names:
    """How the names of one SELECT read: as columns, or as aliases.

    ClickHouse reads a name as an alias before a column: one of the SELECT's
    own, defined anywhere in it (``MAX(s.id) AS student_id``, also in
    WHERE), or a scalar ``WITH 0 AS student_id`` of it or of a query it is
    inside -- a WITH reaches subqueries, not the query around them. Other
    databases read the column. Both readings are kept.
    """

    def __init__(self, select: exp.Select, tables: dict[str, tuple[str, Keyed]]):
        self.select = select
        self.tables = tables
        #: Alias name -> each definition: an Alias node or a scalar CTE.
        self.aliases: dict[str, list[exp.Expr]] = {}
        for alias in select.find_all(exp.Alias):
            if alias.alias and alias.find_ancestor(exp.Select) is select:
                self.aliases.setdefault(alias.alias.lower(), []).append(alias)
        # A WITH is seen by its own query and those inside it -- not by the
        # query a subquery sits in.
        node: exp.Expr | None = select
        while node is not None:
            with_ = node.args.get("with_") or node.args.get("with")
            if isinstance(with_, exp.With):
                for cte in with_.expressions:
                    if cte.args.get("scalar") and cte.alias:
                        self.aliases.setdefault(cte.alias.lower(), []).append(cte)
            node = node.parent

    def readings(
        self, column: exp.Column, own: exp.Expr | None = None
    ) -> list[Ref | None]:
        """What *column* may stand for: a table's column, or an alias.

        Each reading is a column, or None where it fixes none (a constant,
        an aggregate, an expression, an alias read through another alias).
        *own* is the output whose value *column* is: its alias names it, it
        is no reading of it.
        """
        ref = _ref(column, self.tables)
        if column.table:
            return [ref]
        others = [d for d in self.aliases.get(column.name.lower(), []) if d is not own]
        if not others:
            return [ref]
        readings: list[Ref | None] = [] if ref is None else [ref]
        for definition in others:
            target = _unwrapped(definition.this)
            through_alias = (
                isinstance(target, exp.Column)
                and not target.table
                and any(
                    d is not definition
                    for d in self.aliases.get(target.name.lower(), [])
                )
            )
            readings.append(None if through_alias else _ref(target, self.tables))
        return list(dict.fromkeys(readings))

    def certain(self, node: exp.Expr) -> Ref | None:
        """The column *node* is, when every reading agrees; else None."""
        if not isinstance(node, exp.Column):
            return None
        readings = self.readings(node)
        return readings[0] if len(readings) == 1 else None


def _group_readings(
    key: exp.Expr, names: _Names, dialect: str = ""
) -> list[Ref | None]:
    """What a grouping key may stand for: itself, or the output it names."""
    select = names.select
    key = key.unnest() if isinstance(key, exp.Paren) else key
    if isinstance(key, exp.Literal) and not key.is_string:
        # GROUP BY 2: the second output, if its place is certain.
        projection = output_at(select.selects, key, dialect)
        if projection is None:
            return [None]
        own = projection if isinstance(projection, exp.Alias) else None
        node = _unwrapped(projection.this if own is not None else projection)
        return names.readings(node, own) if isinstance(node, exp.Column) else [None]
    if not isinstance(key, exp.Column):
        return [None]
    readings = names.readings(key)
    if readings == [None] and not key.table:
        # GROUP BY an output's name, where the dialect allows it.
        projection = next(
            (p for p in select.selects if p.alias_or_name.lower() == key.name.lower()),
            None,
        )
        if isinstance(projection, exp.Column):
            return names.readings(projection)
    return readings


def _all_known(
    measured: str,
    tables: dict[str, tuple[str, Keyed]],
    edges: list[tuple[Ref, Ref, str]],
    grouped: set[Ref],
    lookups: Mapping[str, frozenset[str]],
) -> bool:
    """Whether *measured*'s key and the grouping keys fix one row of every table."""
    known = set(grouped)
    known.update((measured, column) for column in tables[measured][1].primary_key)
    return _whole(tables, edges, known, lookups) == set(tables)


def _whole(
    tables: dict[str, tuple[str, Keyed]],
    edges: list[tuple[Ref, Ref, str]],
    fixed: set[Ref],
    lookups: Mapping[str, frozenset[str]] | None = None,
) -> set[str]:
    """The references *fixed* columns fix to one row: their whole key is known.

    And each of *lookups* once those before it are fixed: one row of each
    meets one of it.
    """
    known = set(fixed)
    whole: set[str] = set()
    changed = True
    while changed:
        changed = False
        for a, b, direction in edges:
            if a in known and b not in known:
                known.add(b)
                changed = True
            if direction == _BOTH and b in known and a not in known:
                known.add(a)
                changed = True
        for alias, (_, keyed) in tables.items():
            # No key, no proof: such a table may hold any row twice.
            if (
                alias not in whole
                and keyed.primary_key
                and all((alias, k) in known for k in keyed.primary_key)
            ):
                whole.add(alias)
                known.update((alias, column) for column in keyed.columns)
                changed = True
        for alias, before in (lookups or {}).items():
            if alias in tables and alias not in whole and before <= whole:
                whole.add(alias)
                known.update((alias, column) for column in tables[alias][1].columns)
                changed = True
    return whole
