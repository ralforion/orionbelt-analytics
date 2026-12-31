# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""A query with its CTEs and derived tables written into the queries that read them.

OBQC judges each SELECT's joins against that SELECT's aggregates. A join inside
a CTE that aggregates nothing is safe there, and the outer SELECT that sums its
rows joins nothing -- so neither saw the fan-out between them:

    WITH x AS (SELECT o.total FROM orders o JOIN order_items oi ON ...)
    SELECT SUM(total) FROM x

returns every order's total once per item, and passed. Written as one SELECT,
``SELECT SUM(o.total) FROM orders o JOIN order_items oi ON ...``, the same
query is an ordinary fan-trap. This module writes those single SELECTs, for
the fan-trap rules to judge as well; it never changes what runs.

A relation is written in only where that keeps its rows as they are. A SELECT
that groups, aggregates, de-duplicates, numbers its rows by a window or limits
them changes which rows reach its reader -- ``ROW_NUMBER() ... = 1`` is the
usual way to undo a fan-out -- so it stays as written, and is judged on its
own as before. sqlglot's ``merge_subqueries`` makes that call; this module
brings the relations to where it can:

- every reference to a CTE becomes a copy of its body, so a CTE read twice is
  written into both places -- each name bound as SQL binds it: a CTE sees
  only the CTEs declared before it, an inner WITH hides an outer one;
- a ``UNION ALL`` is tried one branch at a time, under the union's column
  names, a union read by a union with both replaced: a total over the union
  is inflated if any branch repeats the rows it sums;
- a derived table joined by inner joins only is moved to ``FROM`` -- sqlglot
  merges from there alone -- and each join condition kept in the ``ON`` of
  the first join that has every relation it reads, since the columns a join
  compares say which relationship it uses.

A relation joined otherwise -- outer, ASOF, SEMI, ANTI -- is written in where
it stands only when it does no more than filter one table: that table takes
its place under its name, the join keeps its method, and the filter goes to
the join's condition. Any other is left where it is, and so is a union that
limits its rows (``LIMIT``, ``OFFSET``, ``FETCH``). Copying
CTE bodies has a budget (:data:`MAX_GROWTH`, :data:`MAX_NODES`): a chain of
CTEs each reading its predecessor twice doubles at every stage, and past the
budget the query is judged as written.

No MCP or ontology dependency: the caller passes the tables' columns, and
which of them a star returns.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import Enum
from functools import partial as partial_call
from itertools import combinations, islice

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect, DialectType
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.merge_subqueries import merge_subqueries
from sqlglot.optimizer.qualify import qualify
from sqlglot.schema import MappingSchema, normalize_name

from .constant_values import (
    UNKNOWN,
    Held,
    any_of,
    elements,
    held_by,
    is_told_apart,
    is_volatile,
    is_volatile_call,
    literal,
    may_round,
    offset,
    other_value,
    rounds,
    row_limit,
    same_value,
    span,
    unknown_value,
    value_of,
)
from .group_grain import (
    BRANCH_OF,
    LABEL_OF,
    ONE_READ,
    ROW_GENERATORS,
    as_re2,
    common_kind,
    decimal_kind,
    expands,
    grouping_position,
    holds_star,
    is_double,
    literal_kind,
    matched_table,
    matcher_pattern,
    only_tests,
    unplace,
)
from .null_logic import may_hold, opened, quantifier_of
from .relation_rows import (
    REPEATS_NONE,
    UNMATCHED,
    KeysOf,
    Missing,
    Reading,
    adding_up,
    columns_read,
    doubled,
    group_keys,
    is_picked,
    leave_out,
    loosen,
    mark_lossy,
    matches_one,
    measured,
    readings,
    repeats_of,
    returns_one_row,
    search_cases,
    telling_names,
    tests,
)
from .relation_uses import (
    NamedKinds,
    Use,
    equalities,
    is_relation,
    required,
    settling,
    uses,
)

logger = logging.getLogger(__name__)

#: The most choices of UNION ALL branches a query is judged with, one at a
#: time; each also with its outer joins inner where that writes a relation
#: in (:func:`_outer_joins_inner`), and in ClickHouse under both readings of
#: a name (:func:`_read_as_aliases`).
MAX_VARIANTS = 32

#: The alias of the UNNEST a rewrite joins where it wrote in a relation that
#: repeats its table's rows (:func:`_copies_in_place`,
#: :func:`_generators_joined`); sqlglot numbers a second one in a query.
REPEATS = "_oba_repeats"

#: What a rewrite calls an output without a name that generated rows, once
#: they are joined instead (:func:`_generators_joined`).
GENERATED = "_oba_generated"

#: {schema: {table: {column: type}}}, as sqlglot's MappingSchema reads it.
Schema = Mapping[str, Mapping[str, Mapping[str, str]]]

#: {schema: {table: {column: kind}}}: the kind of value each column holds --
#: an exact or approximate number, text, a date ... -- "" where it is not
#: known (:func:`_plain_folds`).
Kinds = Mapping[str, Mapping[str, Mapping[str, str]]]

#: Whether the column of a name of a table is NULL in no row of it, as its
#: declared primary key is (:func:`keeps_unmatched`).
Required = Callable[[exp.Table, str], bool]

#: {schema: {table: the columns its star returns}}, for the tables whose star
#: is known: written out as these, in the schema's order of them. A star over
#: any other table is written out as every column of it -- the names a reader
#: takes from it are among them -- but a guess at their number, so a grouping
#: key by position behind it is not taken to name the output it lands on
#: (:func:`_unplace_positions`).
Visible = Mapping[str, Mapping[str, Collection[str]]]

#: How much larger than the query its CTEs written in may grow: each reference
#: is a copy of a body, and a CTE that reads its predecessor twice doubles the
#: query at every stage of a chain.
MAX_GROWTH = 10
#: The most nodes the written-in query may have, however large the query.
MAX_NODES = 50_000


class _Abandon(Exception):
    """The rewrite cannot be done faithfully or cheaply; judge as written."""


# What a rewrite of an unusual shape may raise; it then judges nothing more.
_FAILURES = (
    _Abandon,
    SqlglotError,
    ValueError,
    KeyError,
    AttributeError,
    TypeError,
)


#: What a value that was not reckoned with raises.
_MISTAKES = (ValueError, LookupError, AttributeError, TypeError, ArithmeticError)


def _arg(node: exp.Expr, name: str) -> exp.Expr | None:
    """*node*'s ``from`` or ``with``, under the name this sqlglot gives it."""
    value = node.args.get(f"{name}_")
    return value if value is not None else node.args.get(name)


def _key(node: exp.Expr, name: str) -> str:
    return f"{name}_" if f"{name}_" in type(node).arg_types else name


def worth_inlining(parsed: exp.Expr) -> bool:
    """Whether *parsed* aggregates and reads a CTE or a derived table."""
    if next(parsed.find_all(exp.AggFunc), None) is None:
        return False
    return next(parsed.find_all(exp.CTE), None) is not None or any(
        isinstance(node.this, exp.Query) for node in parsed.find_all(exp.Subquery)
    )


def inlined(
    parsed: exp.Expr,
    dialect: str,
    schema: Schema | None = None,
    visible: Visible | None = None,
    kinds: Kinds | None = None,
    required: Required | None = None,
    keys_of: KeysOf | None = None,
    narrow: Collection[str] = (),
) -> list[exp.Expr]:
    """*parsed* with every relation that keeps its rows written into its reader.

    Args:
        parsed: The query, as sqlglot parsed it. Not modified.
        dialect: sqlglot dialect it is written in.
        schema: The tables' columns, so that unqualified names and stars
            inside a relation resolve; without it, only what the query
            qualifies itself can be followed.
        visible: Which of *schema*'s columns a star returns, where that is
            known (:data:`Visible`); without it, every one, in *schema*'s
            order. A column a star leaves out -- ClickHouse's MATERIALIZED,
            MySQL's INVISIBLE -- written out would move every position after
            it.
        kinds: The kind of value each of *schema*'s columns holds
            (:data:`Kinds`), for a column two joined columns fold into.
        required: Which columns of a table are never NULL (:data:`Required`).
        keys_of: The keys of a table, to tell which relations that group,
            de-duplicate or limit their rows still repeat those they are
            joined to (:func:`_loosened`); without it, none is judged.
        narrow: The names whose columns all hold integers of 32 bits at most,
            each of which a DOUBLE holds.

    Returns:
        The query with its relations written in: once, or -- when it reads
        a UNION ALL -- once per choice of branches, at most
        :data:`MAX_VARIANTS` choices; each also with its outer joins inner
        where that writes a relation in, and in ClickHouse under both
        readings of a name. Empty when the query cannot be rewritten, which
        only means nothing more is judged.
    """
    # ClickHouse reads a name a SELECT both aliases and has a column of as
    # the alias, or -- under prefer_column_name_to_alias, which the session
    # may set -- as the column: both readings are judged.
    readings = (
        (False, True)
        if dialect == "clickhouse" and _reads_an_alias(parsed)
        else (False,)
    )
    merged: list[exp.Expr] = []
    written: set[str] = set()
    for columns_first in readings:
        tree = _qualified(
            parsed, dialect, schema, visible, columns_first, kinds, narrow
        )
        if tree is None:
            continue
        try:
            _expand_ctes(tree)
            _plain_scalars(tree)
            _left_joins_required(tree, dialect, required)
            _names_apart(tree, dialect)
            these: list[exp.Expr] = []

            def judged(variant: exp.Expr, these: list[exp.Expr] = these) -> None:
                written_in = _written_in(variant, dialect)
                these.append(written_in)
                inner = _outer_joins_inner(written_in, dialect, required)
                these += [_written_in(each, dialect) for each in inner]
                if keys_of is not None:
                    these += _loosened(written_in, dialect, kinds, required, keys_of)

            if keys_of is not None and _reads_union_all(tree):
                # Its branches together: each may have one row, and all several.
                whole = _without_scalars(tree)
                for read in (tree, whole):
                    if read is not None:
                        these += _loosened(read, dialect, kinds, required, keys_of)
            # Taken one at a time: each variant is a copy of the whole query.
            # Each choice of branches whole: with its outer joins inner too,
            # so that none goes unjudged for another's (_outer_joins_inner).
            for variant in islice(
                _union_variants(tree, kinds=kinds, dialect=dialect), MAX_VARIANTS
            ):
                # As it is as well: what a scalar subquery joins is judged there.
                without = _without_scalars(variant)
                judged(variant)
                if without is not None:
                    judged(without)
        except _FAILURES as error:
            logger.debug("Not writing CTEs and derived tables in: %s", error)
            continue
        if len(readings) == 1:
            return these
        for variant in these:
            # The second reading may write the same query as the first.
            text = variant.sql(dialect=dialect)
            if text not in written:
                written.add(text)
                merged.append(variant)
    return merged


#: The key of a query's ``meta`` naming the columns that may give a relation
#: it reads several rows per row joined, where no key says so (:func:`_loosened`).
OPEN = "oba_open"

#: The key of a query's ``meta`` naming the tables whose rows a UNION of
#: themselves repeats, which no relationship shows.
DOUBLED = "oba_doubled"

#: How many relations deep :func:`_loosened` looks.
_MAX_LOOSENED = 4


def _loosened(
    tree: exp.Expr,
    dialect: str,
    kinds: Kinds | None,
    required: Required | None,
    keys_of: KeysOf,
) -> list[exp.Expr]:
    """*tree* with the relations that still repeat rows written in too.

    ``orders o JOIN (SELECT order_id, product_id ... GROUP BY 1, 2) i`` by
    ``order_id`` meets an order once per product, and ``(SELECT order_id ...
    LIMIT 5) i`` may, whatever they group or limit: written as relations that
    keep their rows (:func:`src.relation_rows.loosen`), they are written in.
    Empty where every relation has one row for each it is joined to, or none
    is known to have more.
    """
    every, open_, certain = _loosened_by(tree, dialect, kinds, required, keys_of)
    if not every or not open_:
        return every
    if not certain:
        return _marked_open(every, open_)
    # What is certain by itself, and what is not beside it.
    sure, _, _ = _loosened_by(tree, dialect, kinds, required, keys_of, sure=True)
    return sure + _marked_open(every, open_)


#: What reads a query in brackets as rows, not as one value.
_NOT_SCALAR = (
    exp.From,
    exp.Join,
    exp.SetOperation,
    exp.Subquery,
    exp.In,
    exp.Any,
    exp.All,
    exp.Exists,
    exp.Lateral,
    exp.CTE,
)


def _write_quantifiers(tree: exp.Expr) -> None:
    """Write ``= SOME ((SELECT ...))`` as ``= ANY (SELECT ...)``, ALL too.

    In two parentheses sqlglot reads either as a function it does not know,
    of one value. And of a query that returns one row each is its value.
    """
    for call in list(tree.find_all(exp.Anonymous, exp.All, exp.Any)):
        quantifier = quantifier_of(call)
        given = call.expressions if isinstance(call, exp.Anonymous) else [call.this]
        if quantifier is None or len(given) != 1:
            continue
        query = opened(given[0])
        if isinstance(query, exp.Subquery) or not isinstance(query, exp.Query):
            continue  # With a LIMIT 0, say.
        if returns_one_row(query):
            call.replace(exp.Subquery(this=query))
        elif isinstance(call, exp.Anonymous):
            call.replace(
                exp.All(this=query)
                if quantifier == "ALL"
                else exp.Any(this=exp.Subquery(this=query))
            )


def _tested_apart(
    tree: exp.Expr,
    dialect: str,
    columns_of: Callable[[exp.Expr], tuple[list[exp.Identifier], bool]],
) -> None:
    """Name what a SEMI or ANTI join tests as no other relation of its SELECT.

    ``SEMI JOIN customers x ON ... JOIN lines x ON ...``: the first x is seen
    in its own ON only (:func:`only_tests`), but sqlglot qualifies no query
    with a name used twice. Where an x before it is seen there as well, a
    column is of the one that has it (*columns_of*), as DuckDB reads it. If
    that is not known, the test is left out, as it only drops rows.
    """
    taken = {identifier.name.lower() for identifier in tree.find_all(exp.Identifier)}
    for select in tree.find_all(exp.Select):
        for join in list(select.args.get("joins") or []):
            name = join.this.alias_or_name.lower()
            if not name or not only_tests(join, dialect):
                continue
            others = [
                relation
                for relation in _relation_holders_read(select)
                if relation is not join.this and relation.alias_or_name.lower() == name
            ]
            if not others:
                continue
            on = join.args.get("on")
            read = [
                column
                for column in (on.find_all(exp.Column) if on is not None else ())
                if column.table.lower() == name
                and _reads_relation(column, select, name, dialect)
            ]
            before = [
                relation
                for relation in _joined_before(select, join)
                if any(relation is other for other in others)
            ]
            if before and read:
                held, every = columns_of(join.this)
                own = {column.name.lower() for column in held}
                found = [columns_of(relation) for relation in before]
                theirs = {column.name.lower() for held, _ in found for column in held}
                if not every and not all(
                    column.name.lower() in own | theirs for column in read
                ):
                    join.pop()
                    continue
                read = [column for column in read if column.name.lower() in own]
            number = 1
            while f"{name}_{number}" in taken:
                number += 1
            fresh = f"{name}_{number}"
            taken.add(fresh)
            for column in read:
                column.set("table", exp.to_identifier(fresh))
            _call(join.this, fresh)


def _left_joins_required(
    tree: exp.Expr, dialect: str, never_null: Required | None = None
) -> None:
    """Write a LEFT join whose unmatched rows the query drops as an inner one.

    ``LEFT JOIN products p ... WHERE p.label = 'a'``: a condition that holds
    for no row of NULLs (:func:`src.null_logic.may_hold`), in WHERE or in the
    ON of an inner join, keeps none that p did not match -- and p's own ON is
    then such a condition for what it reads. Not in ClickHouse, which fills
    in defaults, and not beside a RIGHT or FULL join.
    """
    if dialect == "clickhouse":
        return
    for select in tree.find_all(exp.Select):
        joins = select.args.get("joins") or []
        if any((join.side or "").upper() in ("RIGHT", "FULL") for join in joins):
            continue
        where = select.args.get("where")
        required = list(conjuncts(where.this if where is not None else None))
        for join in joins:
            # A SEMI join keeps no row its condition does not hold for either.
            if _plain(join) or (join.kind or "").upper() == "SEMI":
                required += conjuncts(join.args.get("on"))
        # What a later join requires first: it may require an earlier one.
        for join in reversed(joins):
            name = join.this.alias_or_name.lower()
            if (
                not name
                or (join.side or "").upper() != "LEFT"
                or (join.kind or "").upper() not in ("", "OUTER")
                or join.args.get("method")
                # Of the unmatched rows alone, whatever else is asked of them.
                or keeps_unmatched(select, join, None, dialect, never_null)
            ):
                continue
            if any(_never_of_nulls(test, select, name, dialect) for test in required):
                join.set("side", None)
                join.set("kind", None)
                required += conjuncts(join.args.get("on"))


def _never_of_nulls(
    test: exp.Expr, select: exp.Select, name: str, dialect: str
) -> bool:
    """Whether *test* holds for no row where all of *select*'s *name* is NULL."""

    def is_null(column: exp.Column) -> bool | None:
        own = column.table.lower() == name
        return True if own and _reads_relation(column, select, name, dialect) else None

    return not may_hold(test, is_null, dialect)


def _plain_scalars(tree: exp.Expr) -> None:
    """Write ``(SELECT o.order_id)`` in *tree* as o.order_id."""
    for query in list(tree.find_all(exp.Subquery)):
        select = opened(query)
        if (
            isinstance(select, exp.Select)
            and not isinstance(query.parent, _NOT_SCALAR)
            and quantifier_of(query.parent) is None
            and {arg for arg, v in select.args.items() if v} <= {"expressions", "kind"}
            and len(select.selects) == 1
            and select.selects[0].find(
                exp.AggFunc, exp.Window, exp.Query, *ROW_GENERATORS
            )
            is None
            and query.parent is not None
        ):
            query.replace(exp.paren(select.selects[0].unalias().copy()))


def _names_apart(tree: exp.Expr, dialect: str) -> None:
    """Free the names a relation brings along in its reader's conditions.

    ``i.line_id = (SELECT MAX(l.line_id) FROM lines l WHERE l.line_id =
    i.line_id)``: with i written in as its own ``lines l``, sqlglot would let
    the subquery read its own line for the relation's.
    """
    for select in tree.find_all(exp.Select):
        joins = select.args.get("joins") or []
        from_ = _arg(select, "from")
        read = [from_.this] if from_ is not None else []
        read += [join.this for join in joins]
        brought = {
            relation.alias_or_name.lower()
            for derived in read
            if isinstance(derived, exp.Subquery)
            for relation in derived.this.find_all(exp.Table, exp.Subquery)
            if relation.alias_or_name
        }
        where = select.args.get("where")
        for condition in (where, *(join.args.get("on") for join in joins)):
            if condition is not None and condition.find(exp.Query) is not None:
                for name in sorted(brought):
                    _free_alias(condition, name, dialect)


def _reads_union_all(tree: exp.Expr) -> bool:
    """Whether a relation of *tree* is a UNION ALL to judge whole.

    One of queries that merge rows, or of one table with itself.
    """
    return any(
        not union.args.get("distinct")
        and is_relation(union)
        and (
            any(not keeps_rows(leg) for leg in _branches(union))
            or len({table.name.lower() for table in union.find_all(exp.Table)}) == 1
        )
        for union in tree.find_all(exp.Union)
    )


def _marked_open(variants: list[exp.Expr], open_: set[str]) -> list[exp.Expr]:
    for variant in variants:
        variant.meta[OPEN] = sorted(open_)
    return variants


def _loosened_by(
    tree: exp.Expr,
    dialect: str,
    kinds: Kinds | None,
    required: Required | None,
    keys_of: KeysOf,
    sure: bool = False,
) -> tuple[list[exp.Expr], set[str], bool]:
    """The variants of :func:`_loosened`, with only what is certain if *sure*.

    And the columns that may have several values, or not, and whether any
    relation has several rows for certain.
    """
    judged = [tree]
    open_: set[str] = set()
    twice: set[str] = set()
    certain = False
    found = False
    for _ in range(_MAX_LOOSENED):
        loosened: list[exp.Expr] = []
        for variant in judged:
            changed = variant.copy()
            left = _loosen_relations(changed, dialect, required, keys_of, sure)
            if not left:
                continue
            found = True
            certain |= any(one.certain for one in left)
            twice |= {one.doubled for one in left if one.doubled}
            for one in left:
                open_ |= one.unsure if one.certain else one.columns
            for each in islice(
                _union_variants(changed, kinds=kinds, dialect=dialect), MAX_VARIANTS
            ):
                written = _written_in(each, dialect)
                loosened.append(written)
                inner = _outer_joins_inner(written, dialect, required)
                loosened += [_written_in(each, dialect) for each in inner]
        if not loosened:
            break
        judged = loosened[:MAX_VARIANTS]
    for variant in judged if twice else []:
        variant.meta[DOUBLED] = sorted(twice)
    return (judged if found else []), open_, certain


def _joined_before(select: exp.Select, join: exp.Join) -> list[exp.Expr]:
    """The relations *select* reads before *join*."""
    read = _relation_holders_read(select)
    return read[: next(n for n, r in enumerate(read) if r is join.this)]


def _loosen_relations(
    tree: exp.Expr,
    dialect: str,
    required: Required | None,
    keys_of: KeysOf,
    sure: bool = False,
) -> list[Missing]:
    """Loosen what repeats the rows of an aggregating SELECT of *tree*.

    Only what does so for certain, if *sure*.
    """
    found: list[Missing] = []
    search_cases(tree)
    _write_doubles(tree, dialect)
    mark_lossy(tree, keys_of)
    telling = telling_names(tree)
    for select in list(tree.find_all(exp.Select)):
        for join in select.args.get("joins") or []:
            # Joined to a row once at most, or only where there is none.
            if matches_one(join):
                join.this.meta[REPEATS_NONE] = True
            elif keeps_unmatched(select, join, None, dialect, required):
                before = _joined_before(select, join)
                right = (join.side or "").upper() == "RIGHT"
                for relation in before if right else [join.this]:
                    relation.meta[REPEATS_NONE] = True
                    relation.meta[UNMATCHED] = True
        with adding_up(select):
            counting = readings(select, keys_of, telling)
            if counting:
                _loosen_read(select, {}, counting, keys_of, found, sure)
        leave_out(counting)
    return found


def _write_doubles(tree: exp.Expr, dialect: str) -> None:
    """Cast the numbers of *tree* that *dialect* reads as a DOUBLE to one.

    ``9007199254740992.000000000000000000000000`` looks like a decimal, but in
    DuckDB two BIGINTs equal it.
    """
    for number in list(tree.find_all(exp.Literal)):
        if is_double(number, dialect) and not isinstance(
            number.parent, (exp.Cast, exp.Limit, exp.Offset, exp.TableSample)
        ):
            number.replace(exp.cast(number.copy(), exp.DataType.Type.DOUBLE))


def _loosen_read(
    select: exp.Select,
    given: Mapping[str, set[str]],
    counting: list[Reading],
    keys_of: KeysOf,
    found: list[Missing],
    sure: bool,
) -> None:
    """Loosen the relations *select* reads, and those they read, into *found*.

    *given* are the columns of each its own reader fixes, *counting* those
    whose repeats its aggregates count. Beside the repeats of one
    (:func:`_repeats_beside`) none has a single row: which one they are of is
    no longer told.
    """
    outside = tests(select)
    repeated = any(_is_mark(join) for join in select.args.get("joins") or [])
    for relation in _relation_holders_read(select):
        if not isinstance(relation, exp.Subquery) or relation.meta.get(UNMATCHED):
            continue
        name = relation.alias_or_name.lower()
        left, fixed = Missing(), None
        own, unknown = Missing(), False
        for reading, by, known, again in repeats_of(
            select, relation, given.get(name, set()), counting, keys_of
        ):
            fixed = known if fixed is None else fixed & known
            if by is None:
                unknown = reading.open = True
            if by is None or relation.meta.get(REPEATS_NONE):
                by = Missing()
            left.add(by)
            own.add(again)
            certain = by.certain or again.certain or repeated
            reading.open |= certain or (not sure and bool(by or again))
            if not certain:
                left.unsure |= by.columns | again.columns
        fixed = fixed or set()
        if unknown and not left and not own and not relation.meta.get(REPEATS_NONE):
            continue
        left.add(own)
        if repeated:
            left.certain = True
        if not left or (sure and not left.certain):
            continue
        read = fixed | {
            column.name.lower()
            for clause in (*outside, select.args.get("group"))
            if clause is not None
            for column in clause.find_all(exp.Column)
            if column.table.lower() == name
        }
        counted = {
            ref for reading in counting if reading.open for ref in reading.counted
        }
        left.doubled = doubled(select, relation, left, counted)
        loosen(relation, read, is_picked(relation, outside), bool(own))
        if (
            own
            and isinstance(relation.parent, exp.Join)
            and matches_one(relation.parent)
        ):
            # Its rows are repeated, whichever the join picks: as an ordinary
            # one, a relation of several tables can be written in.
            for arg in ("method", "kind", "side"):
                relation.parent.set(arg, None)
        found.append(left)
        inner = relation.this
        if isinstance(inner, exp.Select):
            passed: dict[str, set[str]] = {}
            for output in inner.selects:
                value = output.unalias()
                if output.alias_or_name.lower() in fixed and isinstance(
                    value, exp.Column
                ):
                    passed.setdefault(value.table.lower(), set()).add(
                        value.name.lower()
                    )
            of = {column for table, column in counted if table == name}
            within = measured(inner, outputs=of) if of else set()
            read_on = [Reading(within, group_keys(inner), [])]
            _loosen_read(inner, passed, read_on, keys_of, found, sure)


def _without_scalars(tree: exp.Expr) -> exp.Expr | None:
    """A copy of *tree* without the queries in its relations' outputs.

    None if there are none. ``SELECT order_id, (SELECT MAX(day) FROM days) AS
    day FROM orders`` has a row per order whatever the inner query returns,
    but sqlglot writes no relation in that has one.
    """
    if next(_scalars(tree), None) is None:
        return None
    copied = tree.copy()
    for query in list(_scalars(copied)):
        _hide_scalar(query)
    return copied


def _scalars(tree: exp.Expr) -> Iterator[exp.Expr]:
    """The queries in the outputs of *tree*'s relations, none inside another."""
    for select in tree.find_all(exp.Select):
        if not is_relation(select):
            continue
        for output in select.selects:
            for query in output.find_all(exp.Query):
                if query.find_ancestor(exp.Query) is select:
                    yield query


def _hide_scalar(query: exp.Expr) -> None:
    """Write a query in an output as a value of the outer columns it reads.

    Not known, but one per row of those: as arithmetic, since sqlglot writes
    no relation in with a call it does not know, nor one that is no NULL
    where the columns are across an outer join.
    """
    whole = query
    while isinstance(whole.parent, (exp.Subquery, exp.Exists, exp.In, exp.Any)):
        whole = whole.parent
    bare = query.unnest()
    if (
        isinstance(whole, exp.Query)
        and isinstance(bare, exp.Select)
        and len(bare.selects) == 1
        and not any(v for k, v in bare.args.items() if k not in ("expressions", "kind"))
        and bare.find(exp.AggFunc, exp.Window, *ROW_GENERATORS) is None
    ):
        # (SELECT o.order_id) is o.order_id.
        whole.replace(exp.paren(bare.selects[0].unalias().copy()))
        return
    inside = {
        relation.alias_or_name.lower()
        for relation in query.find_all(exp.Table, exp.Subquery, exp.CTE)
    }
    outer = {
        column.sql(): column.copy()
        for column in whole.find_all(exp.Column)
        if column.table and column.table.lower() not in inside
    }
    value: exp.Expr = unknown_value()
    for column in outer.values():
        value = unknown_value(exp.Mod(this=column, expression=value))
    whole.replace(exp.paren(value, copy=False))


def _written_in(variant: exp.Expr, dialect: str) -> exp.Expr:
    """*variant* with every relation that keeps its rows written in."""
    _generators_joined(variant, dialect)
    _constants_ungrouped(variant)
    _hide_pairing(variant)
    # Relations nested in relations first: a CTE filtering one that filters
    # a table is then one filter of that table.
    variant = _merged(variant)
    selects = list(variant.find_all(exp.Select))
    # Innermost first: a relation filtering one that repeats rows then reads
    # the repeats (_mark_repeats) and passes them on.
    for select in reversed(selects):
        _copies_in_place(select, dialect)
    for select in selects:
        _derived_to_from(select)
    variant = _merged(variant)
    _show_pairing(variant)
    return variant


def _merged(tree: exp.Expr) -> exp.Expr:
    """*tree* with the relations sqlglot can merge written in, or as it is.

    sqlglot looks an output up by its name, and fails on one of a star it
    could not write out: the other rewrites then judge the query without it.
    It writes into *tree* itself, so that is copied where one could fail it.
    """
    starred = any(
        isinstance(subquery.this, exp.Select) and subquery.this.is_star
        for subquery in tree.find_all(exp.Subquery)
    )
    try:
        merged: exp.Expr = merge_subqueries(tree.copy() if starred else tree)
    except KeyError as error:
        if not starred:
            raise
        logger.debug("Not merging a relation without %s", error)
        return tree
    return merged


#: The key of a join's ``meta`` holding the method and kind it was written
#: with, while :func:`_written_in` hides them.
_PAIRING = "oba_pairing"


def _hide_pairing(tree: exp.Expr) -> None:
    """Write each join that pairs rows its own way as an ordinary one.

    sqlglot writes no relation into a query, nor one out of it, beside an
    ``ASOF``, ``POSITIONAL`` or ClickHouse ``ANY`` join: which rows it pairs
    may change. Which tables it can repeat does not, so for judging the
    relation is written in around it, the join keeping its place and side
    and, once done (:func:`_show_pairing`), its method.
    """
    for join in tree.find_all(exp.Join):
        method, kind = join.args.get("method"), join.args.get("kind")
        hidden = (method or "").upper() in ("ASOF", "POSITIONAL")
        if hidden or (kind or "").upper() in ("ASOF", "ANY", "PASTE"):
            join.meta[_PAIRING] = (method, kind)
            join.set("method", None)
            join.set("kind", None)


def _show_pairing(tree: exp.Expr) -> None:
    """Undo :func:`_hide_pairing`."""
    for join in tree.find_all(exp.Join):
        if _PAIRING in join.meta:
            method, kind = join.meta.pop(_PAIRING)
            join.set("method", method)
            join.set("kind", kind)


def _outer_joins_inner(
    tree: exp.Expr, dialect: str = "", required: Required | None = None
) -> list[exp.Expr]:
    """Copies of *tree* whose outer joins beside a relation of joins are inner.

    sqlglot writes no relation in across an outer join -- one joined
    ``LEFT``, or in ``FROM`` before a ``RIGHT`` or ``FULL`` join -- and one
    that joins tables does no more than filter none (:func:`_filtered_table`),
    so ``orders o LEFT JOIN x i USING (order_id)``, where ``x`` joins the
    lines to their order, was judged as written: a join to no table the
    ontology knows, whose fan-out passed. An outer join repeats a row it
    matches as often as an inner join does, and one it does not match once,
    so the query with those outer joins inner repeats a table's rows where
    the query does: it is judged too. Only a relation that keeps its rows
    and joins tables counts (:func:`_joins_tables`), and no join
    the query keeps only the unmatched rows of (:func:`_anti_join`). Empty
    where no SELECT has one.

    What a ``LEFT`` join compares narrows no row before it, and inner it
    would: ``LEFT JOIN products p ON p.id = i.line_id AND p.id = o.item``
    looked like one line per order. So in further copies the other ``LEFT``
    joins stay as they are; and those after a relation, if nothing else reads
    them, are left out, one relation of joins after another.
    """

    def flipped(select: exp.Select) -> list[exp.Join]:
        outer = [
            join
            for join in select.args.get("joins") or []
            if (join.side or "").upper() in ("LEFT", "RIGHT", "FULL")
            and (join.kind or "").upper() in ("", "OUTER")
            and not join.args.get("method")
            and not _anti_join(select, join, dialect, table_requires)
        ]
        if outer and any(
            isinstance(relation, exp.Subquery) and _joins_tables(relation.this)
            for relation in _relation_holders_read(select)
        ):
            return outer
        return []

    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    def table_requires(table: exp.Table, column: str) -> bool:
        if required is None or (not table.db and table.name.lower() in ctes):
            return False
        return required(table, column)

    def relation_of_joins(join: exp.Join) -> bool:
        return isinstance(join.this, exp.Subquery) and _joins_tables(join.this.this)

    def copy_with(only_relations: bool, last: int | None = None) -> exp.Expr:
        copy = tree.copy()
        for select in list(copy.find_all(exp.Select)):
            outer = flipped(select)
            if all((join.side or "").upper() == "LEFT" for join in outer):
                if last is not None:
                    _drop_left_joins(select, outer, relation_of_joins, last)
                if only_relations:
                    outer = [join for join in outer if relation_of_joins(join)]
            for join in outer:
                join.set("side", None)
                join.set("kind", None)
        return copy

    found = [flipped(select) for select in tree.find_all(exp.Select)]
    if not any(found):
        return []
    copies = [copy_with(False)]
    if any(len(outer) > 1 for outer in found):
        copies.append(copy_with(True))
        most = max(sum(map(relation_of_joins, outer)) for outer in found)
        copies += [copy_with(True, n) for n in range(1, min(most, _MAX_LOOSENED))]
    return copies


def _drop_left_joins(
    select: exp.Select,
    outer: list[exp.Join],
    counts: Callable[[exp.Join], bool],
    last: int,
) -> None:
    """Leave out *outer* after the *last*-th that *counts*, where nothing reads them.

    A LEFT join only adds rows: those before it repeat what they repeat.
    """
    counted = [join for join in outer if counts(join)]
    if len(counted) <= last:
        return
    joins = list(select.args.get("joins") or [])
    after = next(n for n, join in enumerate(joins) if join is counted[last - 1])
    for join in reversed(joins[after + 1 :]):
        name = join.alias_or_name.lower()
        if not any(join is other for other in outer) or not name:
            continue
        own = {id(column) for column in join.find_all(exp.Column)}
        if not any(
            column.table.lower() in (name, "") and id(column) not in own
            for column in select.find_all(exp.Column)
        ):
            join.pop()


def _anti_join(
    select: exp.Select,
    join: exp.Join,
    dialect: str = "",
    required: Required | None = None,
) -> bool:
    """Whether outer *join* keeps only the rows it did not match, of no repeats.

    As :func:`keeps_unmatched` says, and made inner it would keep no row at
    all. But the rows it keeps are the kept side's as they are: a relation of joins there (``order_items
    m RIGHT JOIN x``) may repeat them itself, so that join is no such one --
    made inner, it is judged as the same query with ``x`` first, ``x LEFT
    JOIN order_items m``, is.
    """
    _, kept = _outer_sides(select, join)
    return keeps_unmatched(select, join, None, dialect, required) and not any(
        isinstance(relation, exp.Subquery)
        and relation.alias_or_name in kept
        and _joins_tables(relation.this)
        for relation in _relation_holders_read(select)
    )


def _outer_sides(select: exp.Select, join: exp.Join) -> tuple[set[str], set[str]]:
    """The relations *join* may fill with NULLs, and those whose rows it keeps.

    None of either for a join that is neither ``LEFT`` nor ``RIGHT``.
    """
    before = _relation_names_before(select, join)
    joined = {join.this.alias_or_name}
    sides = {"LEFT": (joined, before), "RIGHT": (before, joined)}
    return sides.get((join.side or "").upper(), (set(), set()))


def keeps_unmatched(
    select: exp.Select,
    join: exp.Join,
    named: Mapping[str, Collection[str]] | None = None,
    dialect: str = "",
    required: Required | None = None,
    owner: Callable[[str], str | None] | None = None,
) -> bool:
    """Whether *select* keeps only the rows outer *join* did not match.

    ``LEFT JOIN order_items i ON i.order_id = o.order_id WHERE i.order_id IS
    NULL`` returns each order without a line once: a column the join's
    equality compares is never NULL in a matched row, so none is returned.
    So with ``USING (order_id)``, and a column NATURAL compares; and with a
    column that is NULL in no row of its table (*required*). A cast of a
    column is NULL where the column is.

    Args:
        select: The SELECT.
        join: One of its joins.
        named: What *join* compares by USING or NATURAL: each column -> the
            relations before it whose column that is
            (:attr:`src.group_grain.Folds.compared`).
        dialect: The sqlglot dialect, which decides whether ``I.order_id``
            is ``i.order_id``.
        required: Which columns of a table are never NULL
            (:data:`Required`); without it, none is known to be.
        owner: The lower-cased name or alias of the relation an unqualified
            column is read from; without it, such a column says nothing.
    """

    def ref(column: exp.Column) -> tuple[str, str]:
        name = _normal(column.this, dialect)
        if column.table:
            return _normal(column.args.get("table"), dialect), name
        read = owner(column.name) if owner is not None else None
        tables = [key for key in nullable if key.lower() == read]
        return (tables[0] if len(tables) == 1 else ""), name

    method = (join.args.get("method") or "").upper()
    if (join.kind or "").upper() not in ("", "OUTER") or method not in ("", "NATURAL"):
        return False
    side = (join.side or "").upper()
    if side not in ("LEFT", "RIGHT"):
        return False
    before: list[exp.Join] = []
    for other in select.args.get("joins") or []:
        if other is join:
            break
        before.append(other)
    from_ = _arg(select, "from")
    earlier = ([from_.this] if from_ is not None else []) + [j.this for j in before]
    nullable = {
        _normal_name(relation, dialect): relation
        for relation in ([join.this] if side == "LEFT" else earlier)
    }
    compared = {
        ref(column)
        for conjunct in conjuncts(join.args.get("on"))
        if isinstance(conjunct, exp.EQ)
        for column in (_uncast(conjunct.this), _uncast(conjunct.expression))
        if isinstance(column, exp.Column) and ref(column)[0] in nullable
    }
    using = {
        _normal(column.this if isinstance(column, exp.Column) else column, dialect)
        for column in join.args.get("using") or []
    }
    # Before a RIGHT join, a column that is never NULL in its table may be in
    # a row an earlier outer join did not match.
    whole = side == "LEFT" or not any(other.side for other in before)
    where = _arg(select, "where")
    for conjunct in conjuncts(where.this if where is not None else None):
        if not isinstance(conjunct, exp.Is) or not isinstance(
            conjunct.expression, exp.Null
        ):
            continue
        column = _uncast(conjunct.this)
        if not isinstance(column, exp.Column) or ref(column)[0] not in nullable:
            continue
        table, name = ref(column)
        if (table, name) in compared:
            return True
        if (
            whole
            and required is not None
            and _never_null(nullable[table], column.name, required)
        ):
            return True
        readers = (named or {}).get(column.name.lower())
        if side == "LEFT":
            # The joined relation's own column of the name.
            if name in using or readers:
                return True
        elif readers is not None and list(readers) == [table.lower()]:
            # Of several folded before it, only the one it is compared with:
            # another may be NULL in a matched row.
            return True
    return False


def _normal(name: exp.Expr | None, dialect: str) -> str:
    """*name* as *dialect* compares it: case and quotes as they count there."""
    if not isinstance(name, exp.Identifier):
        return name.name if name is not None else ""
    normal: exp.Expr = Dialect.get_or_raise(dialect or None).normalize_identifier(
        name.copy()
    )
    return normal.name


def _normal_name(relation: exp.Expr, dialect: str) -> str:
    """The name *relation* is read by, as :func:`_normal` has it."""
    alias = relation.args.get("alias")
    name = alias.this if isinstance(alias, exp.TableAlias) else None
    if name is None and isinstance(relation, exp.Table):
        name = relation.this
    return _normal(name, dialect) if name is not None else relation.alias_or_name


def _never_null(relation: exp.Expr, column: str, required: Required) -> bool:
    """Whether *column* of *relation* is a column of a table that is never NULL.

    Also through a relation that keeps its rows and has no outer join.
    """
    alias = relation.args.get("alias")
    if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
        return False
    if isinstance(relation, exp.Table):
        return required(relation, column)
    query = relation.this if isinstance(relation, exp.Subquery) else None
    if not isinstance(query, exp.Select) or not keeps_rows(query):
        return False
    if any(join.side for join in query.args.get("joins") or []):
        return False
    outputs = [
        p for p in query.expressions if p.alias_or_name.lower() == column.lower()
    ]
    value = _uncast(outputs[0].unalias()) if len(outputs) == 1 else None
    if not isinstance(value, exp.Column) or not value.table:
        return False
    return any(
        inner.alias_or_name == value.table and _never_null(inner, value.name, required)
        for inner in _relation_holders_read(query)
    )


def conjuncts(condition: exp.Expr | None) -> list[exp.Expr]:
    """The conditions *condition* requires all of, out of any parentheses."""
    while isinstance(condition, exp.Paren):
        condition = condition.this
    if isinstance(condition, exp.And):
        return conjuncts(condition.this) + conjuncts(condition.expression)
    return [condition] if condition is not None else []


def _relation_names_before(select: exp.Select, join: exp.Join) -> set[str]:
    """The names of the relations *select* reads before *join*."""
    from_ = _arg(select, "from")
    names = {from_.this.alias_or_name} if from_ is not None else set()
    for other in select.args.get("joins") or []:
        if other is join:
            break
        names.add(other.this.alias_or_name)
    return names


def _joins_tables(query: exp.Expr) -> bool:
    """Whether *query* keeps its rows and joins relations by their conditions.

    By any join, ``ASOF`` too: it is written in as it is. One that only
    tests rows, by ``SEMI`` and ``ANTI`` joins, joins none: it filters a
    table (:func:`_filtered_table`).
    """
    joins = list(query.args.get("joins") or []) if isinstance(query, exp.Select) else []
    return (
        bool(joins)
        and keeps_rows(query)
        and any((join.kind or "").upper() not in ("SEMI", "ANTI") for join in joins)
        and all(
            not join.args.get("using")
            and (join.args.get("method") or "").upper() != "NATURAL"
            for join in joins
        )
    )


def _reads_an_alias(tree: exp.Expr) -> bool:
    """Whether a SELECT of *tree* reads, unqualified, a name it aliases."""
    for select in tree.find_all(exp.Select):
        aliases = {
            projection.alias
            for projection in select.expressions
            if isinstance(projection, exp.Alias) and projection.alias
        }
        if aliases and any(
            not column.table
            and column.name in aliases
            and column.find_ancestor(exp.Select) is select
            for column in select.find_all(exp.Column)
        ):
            return True
    return False


def _spread(tree: exp.Expr, dialect: str) -> exp.Expr:
    """*tree* with every output that generates one row written as what it is.

    An UNNEST of a list of one element (no list or query in it) is that
    element, one row: ``UNNEST([amount]) AS item_id`` is ``amount AS
    item_id``. DuckDB's UNNEST of a struct spreads its fields over columns:
    ``UNNEST({'val': amount})`` is ``amount AS val``. With a named argument
    (``recursive := true``, ``max_depth := 2``), an alias on a struct, or
    anything else, the generator stays, and counts as repeating rows.
    """
    for select in tree.find_all(exp.Select):
        spread: list[exp.Expr] = []
        changed = False
        for projection in select.expressions:
            outputs = _one_row_outputs(projection, dialect)
            if outputs is None:
                spread.append(projection)
            else:
                spread += outputs
                changed = True
        if changed:
            select.set("expressions", spread)
    return tree


def _one_row_outputs(projection: exp.Expr, dialect: str) -> list[exp.Expr] | None:
    """What *projection* is, if it generates one row (:func:`_spread`)."""
    alias = projection.alias if isinstance(projection, exp.Alias) else ""
    value = projection.this if isinstance(projection, exp.Alias) else projection
    if isinstance(value, exp.Explode) and type(value) is exp.Explode:
        argument, named = value.this, value.expressions
    elif isinstance(value, exp.Unnest) and len(value.expressions) == 1:
        argument, named = value.expressions[0], []
    else:
        return None
    if named or argument is None or argument.find(exp.Query) is not None:
        return None
    held = elements(argument)
    if held is not None and len(held) == 1:
        (element,) = held
        if element.find(exp.Array, *ROW_GENERATORS) is not None:
            return None
        return [exp.alias_(element, alias or "unnest")]
    if (
        dialect == "duckdb"
        and isinstance(argument, exp.Struct)
        and not alias
        and argument.expressions
        and all(
            isinstance(field, exp.PropertyEQ) and isinstance(field.this, exp.Identifier)
            for field in argument.expressions
        )
    ):
        return [
            exp.alias_(field.expression.copy(), field.this.name)
            for field in argument.expressions
        ]
    return None


#: What a rewrite calls a relation it puts beside its repeats
#: (:func:`_repeats_beside`).
SORTED = "_oba_sorted"

#: Functions that return several rows and that sqlglot does not know.
_NAMED_GENERATORS = frozenset(
    {
        "generate_subscripts",
        "json_array_elements",
        "json_array_elements_text",
        "json_each",
        "json_each_text",
        "json_object_keys",
        "jsonb_array_elements",
        "jsonb_array_elements_text",
        "jsonb_each",
        "jsonb_each_text",
        "jsonb_object_keys",
        "jsonb_path_query",
        "regexp_matches",
        "regexp_split_to_table",
        "string_to_table",
    }
)


def _name_generators(tree: exp.Expr) -> None:
    """Write each generator sqlglot does not know as one it does, but in FROM.

    And ``now()``.
    """
    for node in list(tree.find_all(exp.Anonymous)):
        if node.name.lower() == "now" and not node.expressions:
            # Not known either, it might be an aggregate.
            node.replace(exp.CurrentTimestamp())
        elif node.name.lower() in _NAMED_GENERATORS and not isinstance(
            node.parent, (exp.From, exp.Join, exp.Lateral, exp.Table)
        ):
            node.replace(exp.Explode(this=exp.Tuple(expressions=node.expressions)))


def _open_parentheses(tree: exp.Expr) -> None:
    """Write a relation in more parentheses than it needs in none of them.

    ``FROM ((SELECT ...)) i``: the rewrites look for a query right inside.
    """
    for holder in _relation_holders(tree):
        while isinstance(holder.this, exp.Subquery) and not any(
            value for arg, value in holder.this.args.items() if arg != "this"
        ):
            holder.set("this", holder.this.this)


def _own_generators(clause: exp.Expr) -> list[exp.Expr]:
    """The row generators in *clause*, but for those of a query inside it."""
    return [
        node
        for node in clause.walk(prune=lambda n: isinstance(n, exp.Query))
        if isinstance(node, ROW_GENERATORS)
    ]


def _generated(node: exp.Expr, dialect: str) -> list[exp.Expr] | None:
    """The values a row generator is written to return, None if not written."""
    outputs = _one_row_outputs(node, dialect)
    if outputs is not None:
        return [outputs[0].unalias()] if len(outputs) == 1 else None
    if node.find(exp.Query) is not None:
        # ARRAY(SELECT ...) is written as a list of one query.
        return None
    argument = _list_of(node)
    return elements(argument) if argument is not None else None


def _list_of(node: exp.Expr) -> exp.Expr | None:
    """The list ``UNNEST(list)`` returns the elements of."""
    if type(node) is exp.Explode and not node.expressions:
        held: exp.Expr | None = node.this
        return held
    if isinstance(node, exp.Unnest) and len(node.expressions) == 1:
        held = node.expressions[0]
        return held
    return None


def _span(node: exp.Expr) -> tuple[int, int] | None:
    """The first and last value of a generator that is written as a range."""
    argument = _list_of(node)
    return span(argument) if argument is not None else None


#: The most rows generators are followed through one by one; of more it is
#: only known that they are several.
_MOST_STEPS = 32


def _longest(generators: list[exp.Expr], dialect: str) -> int | None:
    """How many rows *generators* make of one: the longest list's, run in step.

    None for several, where a list is not written or long.
    """
    longest = 0 if generators else 1
    for node in generators:
        values = _generated(node, dialect)
        if values is None or len(values) > _MOST_STEPS:
            return None
        longest = max(longest, len(values))
    return longest


def _at_step(
    node: exp.Expr, step: int, dialect: str, after: int | None = None
) -> exp.Expr:
    """*node* with each generator as its value in row *step*, NULL past its end.

    Those that run after the grouping in row *after* of their own, if given.
    """
    held = exp.Tuple(expressions=[node.copy()])
    for generator in _own_generators(held):
        later = after is not None and generator.meta.get(_RUNS_AFTER)
        at = after if later and after is not None else step
        range_ = _span(generator)
        if range_ is not None:
            value = range_[0] + at
            generator.replace(literal(value) if value <= range_[1] else exp.Null())
            continue
        values = _generated(generator, dialect) or []
        generator.replace(values[at] if at < len(values) else exp.Null())
    written: exp.Expr = held.expressions[0]
    return written


def _steps_left(
    tests: list[exp.Expr], among: list[exp.Expr], dialect: str
) -> list[int] | None:
    """Which of the rows the generators *among* make no test is known to drop.

    None where a list is not written, or too many are left to look at: of a
    long range, only those its *tests* leave are.
    """
    first, last = 0, 0 if not among else -1
    for node in among:
        range_ = _span(node)
        count = _longest([node], dialect)
        if range_ is None and count is None:
            return None
        size = count if range_ is None else range_[1] - range_[0] + 1
        last = max(last, (size or 0) - 1)
    if last >= _MOST_STEPS:
        for test in tests:
            low, high = _steps_within(test, among)
            first = first if low is None else max(first, low)
            last = last if high is None else min(last, high)
    if last - first >= _MOST_STEPS:
        return None
    return [
        step
        for step in range(first, last + 1)
        if not any(
            (value := value_of(_at_step(test, step, dialect))) is None or value is False
            for test in tests
        )
    ]


def _steps_within(
    test: exp.Expr, among: list[exp.Expr]
) -> tuple[int | None, int | None]:
    """The first and last row *test* may pass, by the range it bounds.

    Not each of them passes it: what is compared as a FLOAT is rounded.
    """
    operands = [test.args.get(arg) for arg in ("this", "expression", "low", "high")]
    operands += test.expressions if isinstance(test, exp.In) else []
    for side, low, high in _bounded(test):
        base, more = offset(side)
        range_ = _span(base) if base in among else None
        if range_ is None:
            continue
        # One FLOAT among them rounds the others too.
        beside = [o for o in operands if o is not None and o.unnest() is not side]
        by_float = rounds(*beside)
        ends: list[int | None] = []
        for end, rounding in ((low, ROUND_CEILING), (high, ROUND_FLOOR)):
            value = value_of(end) if end is not None else None
            if end is None or not isinstance(value, Decimal):
                ends.append(None)
                continue
            # Of the 24 bits of a FLOAT, one is off at most.
            by = abs(value) / 2**22 + 1 if by_float else Decimal(0)
            value = value - by if end is low else value + by
            at = (value - more - range_[0]).to_integral_value(rounding)
            ends.append(int(at))
        return ends[0], ends[1]
    return None, None


def _bounded(
    test: exp.Expr,
) -> Iterator[tuple[exp.Expr, exp.Expr | None, exp.Expr | None]]:
    """What *test* bounds, with the least and the most it is then."""
    for side, value in equalities(test):
        yield side, value, value.copy()
    if isinstance(test, exp.Between):
        yield test.this.unnest(), test.args["low"], test.args["high"]
    elif isinstance(test, (exp.LT, exp.LTE)):
        yield test.this.unnest(), None, test.expression
        yield test.expression.unnest(), test.this, None
    elif isinstance(test, (exp.GT, exp.GTE)):
        yield test.this.unnest(), test.expression, None
        yield test.expression.unnest(), None, test.this
    elif isinstance(test, exp.In) and test.expressions:
        held = [(value_of(option), option) for option in test.expressions]
        if all(isinstance(value, Decimal) for value, _ in held):
            options = [o for _, o in sorted(held, key=lambda pair: pair[0])]
            yield test.this.unnest(), options[0], options[-1].copy()


def _in_step(
    keys: list[exp.Expr], steps: list[int] | None, dialect: str
) -> list[list[exp.Expr]] | None:
    """The different rows *keys* have in *steps*. None where those are not known."""
    if steps is None:
        return None
    different: list[list[exp.Expr]] = []
    for step in steps:
        row = [_at_step(key, step, dialect) for key in keys]
        # Each of one row the generators repeat, its windows computed before.
        if not any(
            all(
                same_value(a, b, windowed=True) for a, b in zip(row, other, strict=True)
            )
            for other in different
        ):
            different.append(row)
    return different


def _key_list(query: exp.Expr, arg: str) -> exp.Expr | None:
    """What holds the keys of *query*'s ``order``, ``distinct`` or ``group``."""
    clause = query.args.get(arg)
    if arg == "distinct" and isinstance(clause, exp.Expr):
        clause = clause.args.get("on")
    return clause if isinstance(clause, exp.Expr) else None


def _sorted_query(query: exp.Expr) -> exp.Expr:
    """*query* out of its parentheses.

    DuckDB reads ``(SELECT DISTINCT ...) ORDER BY x`` as one SELECT.
    """
    while isinstance(query, exp.Subquery):
        query = query.this
    return query


def _keys_generating(query: exp.Expr, arg: str) -> list[exp.Expr]:
    """The ``order``, ``distinct`` or ``group`` keys of *query* with a generator."""
    keys = _key_list(query, arg)
    return [key for key in keys.expressions if _own_generators(key)] if keys else []


def _generators_in(nodes: Iterable[exp.Expr]) -> list[exp.Expr]:
    return [generator for node in nodes for generator in _own_generators(node)]


def _is_grouped(generator: exp.Expr, grouping: list[exp.Expr]) -> bool:
    """Whether *generator* stands in one of the keys the rows are grouped by.

    That key as a whole is read after, its generator not run again.
    """
    node: exp.Expr | None = generator
    while node is not None and not isinstance(node, exp.Query):
        if node in grouping:
            return True
        node = node.parent
    return False


def _write_placed_keys(select: exp.Select) -> None:
    """Write each key that names an output that generates rows as that output.

    Or, in ``DISTINCT ON``, any other that differs between rows.

    By its position or its alias: ``GROUP BY 1, 2``, ``DISTINCT ON (n)``.
    """
    outputs = select.selects
    named = {
        output.alias.lower(): output.unalias()
        for output in outputs
        if isinstance(output, exp.Alias)
        and (_own_generators(output) or output.find(exp.Window))
    }
    for arg in ("group", "distinct"):
        keys = _key_list(select, arg)
        for key in list(keys.expressions) if keys is not None else []:
            output = None
            if isinstance(key, exp.Literal) and key.is_int:
                before = outputs[: int(key.this)]
                if len(before) == int(key.this) and before:
                    placed = before[-1]
                    if not any(o.is_star for o in before) and (
                        _own_generators(placed)
                        or (arg == "distinct" and placed.find(exp.Column, exp.Window))
                    ):
                        output = placed.unalias()
            elif isinstance(key, exp.Column) and not key.table:
                output = named.get(key.name.lower())
            if output is not None:
                key.replace(output.copy())


def _picked_by(
    tests: Iterable[exp.Expr], own: list[exp.Window], by_reader: bool = False
) -> list[exp.Expr] | None:
    """What *tests* leave one row per value of: ``ROW_NUMBER() OVER (...) = 1``.

    The keys of its PARTITION BY. None where no row number is compared so, and
    of one whose keys have a generator or a window: each repeat may be a row
    of its own then. *own* are the windows of the relation itself; its rows
    are numbered by one of them or, *by_reader*, by one that is not.
    """
    for test in tests:
        for number, bound in _bounds(test):
            if (
                isinstance(number, exp.Window)
                and isinstance(number.this, exp.RowNumber)
                and bound <= 1
                and (number not in own) is by_reader
            ):
                keys = list(number.args.get("partition_by") or [])
                if not _generators_in(keys) and not any(
                    key.find(exp.Window) for key in keys
                ):
                    return keys
    return None


def _bounds(test: exp.Expr) -> Iterator[tuple[exp.Expr, Decimal]]:
    """What *test* compares with a number, and the most rows numbers up to it are."""
    for number, value in equalities(test):
        if isinstance(value_of(value), Decimal):
            yield number, Decimal(1)
    if isinstance(test, (exp.LTE, exp.LT, exp.GTE, exp.GT)):
        number, value = test.this, test.expression
        if isinstance(test, (exp.GTE, exp.GT)):
            number, value = value, number
        most = value_of(value)
        if isinstance(most, Decimal):
            yield number.unnest(), most - isinstance(test, (exp.LT, exp.GT))


def _is_one_of(key: exp.Expr, fixed: list[exp.Expr]) -> bool:
    """Whether *key* is one of *fixed*, a column with or without its table."""
    key = key.unnest()
    for other in map(_unwrapped, fixed):
        if key == other:
            return True
        if (
            isinstance(key, exp.Column)
            and isinstance(other, exp.Column)
            and key.name.lower() == other.name.lower()
            and (not key.table or not other.table)
        ):
            return True
        # MAX(k) of rows grouped by k is k.
        picked = other.this if isinstance(other, _PICKING) else None
        if isinstance(picked, exp.Expr) and _is_one_of(key, [picked]):
            return True
    return False


def _unwrapped(node: exp.Expr) -> exp.Expr:
    return node.unnest()


def _leaves_one(
    keys: list[exp.Expr] | None,
    among: list[exp.Expr],
    use: Use,
    having: list[exp.Expr],
    exact: Collection[str],
    settled: Collection[str],
    dialect: str,
    after: bool = False,
) -> bool:
    """Whether *use* reads one at most of the rows the generators *among* make.

    Or one per group it makes. *keys* are what tells those rows apart, None if
    each is a row whatever it holds. *having* are the tests they pass first,
    *exact* the columns that hold an exact number or NULL, *settled* those that
    hold no FLOAT nor DOUBLE.

    Those of a grouping and those that run *after* it make a row for each pair
    of theirs. One is left where one of those after it is in each group, and
    one of the grouping whatever comes after it.
    """

    ones = _ones(use)
    apart: dict[int, exp.Expr] = {}

    def alone(node: exp.Expr) -> exp.Expr:
        """*node* with what the generators that are not of *among* return."""
        if id(node) not in apart:
            apart[id(node)] = _without_generators(node, after)
        return apart[id(node)]

    def ours(nodes: Iterable[exp.Expr]) -> list[exp.Expr]:
        return [n for n in map(alone, nodes) if _own_generators(n)]

    # Equated with a value of the row it is joined to, one of them is met.
    matched = ours(use.present)
    grouped = ours([*use.grouped, *use.equated])
    tests = ours([*use.tests, *having])
    merged = [
        [alone(key) for key in _keys_left(row, ones)]
        for row in [*([keys] if keys is not None else []), *use.merged]
    ]
    in_rounds = [alone(output) for output in use.rounded]

    def rounded(node: exp.Expr) -> bool:
        return any(node is output for output in in_rounds)

    steps = _steps_left(tests, among, dialect)
    if steps is not None:
        rows: list[_AtRow] = [
            partial_call(_at_step, step=step, dialect=dialect) for step in steps
        ]
        merging = [[list(map(at, row)) for at in rows] for row in merged]
        return _are_one(
            rows,
            use,
            matched,
            grouped,
            rounded,
            merging,
            exact,
            # Those after a grouping are made of one row, its windows computed.
            windowed=after and keys is not None,
        )
    equated = [
        *((o, rounded(o)) for o in ours(use.equated)),
        *(
            (side, may_round(other, settled))
            for test in having
            for side, other in equalities(test)
            if not _own_generators(other) and not is_volatile(other)
        ),
    ]
    # Several values may be equal to one FLOAT.
    fixed = [
        *(o for o, by_float in equated if not by_float or _is_told_apart(o.unnest())),
        *ours(use.grouped),
    ]
    if any(
        all(
            _is_one_of(key, fixed)
            or (not _own_generators(key) and same_value(key, key))
            for key in row
        )
        for row in merged
    ):
        return True
    # Rows nothing merged differ in it only where each value comes once: but
    # for the NULLs past its end, where another list is longer.
    return keys is None and any(
        _is_series(output.unnest())
        and (output in matched or all(node == output.unnest() for node in among))
        for output in fixed
    )


#: What an expression over a relation is in one of the rows generated of it.
_AtRow = Callable[[exp.Expr], exp.Expr]


def _are_one(
    rows: list[_AtRow],
    use: Use,
    matched: list[exp.Expr],
    grouped: list[exp.Expr],
    rounded: Callable[[exp.Expr], bool],
    merging: list[list[list[exp.Expr]]],
    exact: Collection[str],
    windowed: bool = False,
) -> bool:
    """Whether of *rows* one at most is read, or one in each group of *use*.

    By the outputs *matched* with one value, not NULL, those *grouped* by, and
    the keys of what merges the rows, each as the keys of each of *rows*. The
    first of those, if *windowed*, with windows that are one value in all.
    """
    present = {c.name.lower() for c in use.present if type(c) is exp.Column}
    matching = [list(map(at, matched)) for at in rows]
    grouping = [list(map(at, grouped)) for at in rows]

    def one(first: int, second: int) -> bool:
        """Whether two of them are one row, in two groups, or not both read."""
        return (
            any(
                other_value(a, b, exact, rounded(node))
                for node, a, b in zip(
                    matched, matching[first], matching[second], strict=True
                )
            )
            or any(
                other_value(a, b, present & set(exact), rounded(node))
                for node, a, b in zip(
                    grouped, grouping[first], grouping[second], strict=True
                )
            )
            or any(
                all(
                    same_value(a, b, windowed and n == 0)
                    for a, b in zip(row[first], row[second], strict=True)
                )
                for n, row in enumerate(merging)
            )
        )

    return all(one(*pair) for pair in combinations(range(len(rows)), 2))


#: The most pairs of rows of two independent lists that are looked at.
_MOST_PAIRS = 256


def _pairs_leave_one(
    keys: list[exp.Expr] | None,
    grouping: list[exp.Expr],
    grouped: list[exp.Expr],
    sorting: list[exp.Expr],
    use: Use,
    having: list[exp.Expr],
    exact: Collection[str],
    dialect: str,
) -> bool:
    """Whether *use* reads one at most of the rows two sets of generators make.

    Those *grouped* by, in the keys *grouping*, and *sorting*, those run on
    each group: ``i.g < i.n`` may leave one of their pairs, where it says
    nothing of either alone. *keys* are those of a DISTINCT, None without.
    """
    tests = [test for test in (*use.tests, *having) if _own_generators(test)]

    def alone(after: bool) -> list[exp.Expr]:
        return [_without_generators(test, after) for test in tests]

    before = _steps_left(alone(False), grouped, dialect)
    later = _steps_left(alone(True), sorting, dialect)
    if before is None or later is None or len(before) * len(later) > _MOST_PAIRS:
        return False
    rows: list[_AtRow] = []
    merging: list[list[exp.Expr]] = []
    told = grouping if keys is None else _keys_left(keys, _ones(use))
    for step in before:
        for after in later:
            at = partial_call(_at_step, step=step, dialect=dialect, after=after)
            if any(value_of(at(test)) in (None, False) for test in tests):
                continue
            rows.append(at)
            # Without a DISTINCT each group has a row for each later one.
            place = [literal(after)] if keys is None else []
            merging.append([*map(at, told), *place])
    if len(rows) > _MOST_STEPS:
        return False
    return _are_one(
        rows,
        use,
        [node for node in use.present if _own_generators(node)],
        [n for n in (*use.grouped, *use.equated) if _own_generators(n)],
        lambda node: any(node is output for output in use.rounded),
        [merging, *([list(map(at, row)) for at in rows] for row in use.merged)],
        exact,
    )


def _without_generators(node: exp.Expr, after: bool) -> exp.Expr:
    """*node* with each generator but those that run *after*, or before, a value.

    One of its group where the others run after it, else one not known.
    """
    others = [
        g for g in _own_generators(node) if bool(g.meta.get(_RUNS_AFTER)) is not after
    ]
    if not others:
        return node
    held = exp.Tuple(expressions=[node.copy()])
    for generator in _own_generators(held):
        if bool(generator.meta.get(_RUNS_AFTER)) is after:
            continue
        name = generator.sql()
        generator.replace(
            exp.column(name, table="_oba_group", quoted=True)
            if after
            else exp.Anonymous(
                this="_oba_unknown", expressions=[exp.Literal.string(name)]
            )
        )
    written: exp.Expr = held.expressions[0]
    return written


def _ones(use: Use) -> list[exp.Expr]:
    """The windows *use* reads one value of: ``rank = 1``, ``rank <= 1``.

    Or one in each of its groups.
    """
    read = [*use.equated, *use.grouped]
    ones = [output for output in read if output.find(exp.Window)]
    for test in use.tests:
        for number, most in _bounds(test):
            if (
                isinstance(number, exp.Window)
                and isinstance(number.this, (exp.RowNumber, exp.Rank, exp.DenseRank))
                and most <= 1
            ):
                ones.append(number)
    return ones


def _keys_left(keys: Iterable[exp.Expr], ones: list[exp.Expr]) -> list[exp.Expr]:
    """What tells rows equal in *keys* apart, where the windows *ones* are fixed."""
    return [
        part
        for key in keys
        if key.find(exp.Window) is None or not _is_one_of(key, ones)
        for part in settling([key])
    ]


def _is_told_apart(node: exp.Expr) -> bool:
    """Whether each value of a generated range is one of its own to a FLOAT."""
    if not _is_series(node):
        return False
    series = _list_of(node)
    return is_told_apart(series if series is not None else node)


def _is_series(node: exp.Expr) -> bool:
    """Whether *node* generates a range, whose values are all different."""
    if type(node) is exp.Explode and not node.expressions:
        return isinstance(node.this, exp.GenerateSeries)
    if isinstance(node, exp.Unnest) and len(node.expressions) == 1:
        return isinstance(node.expressions[0], exp.GenerateSeries)
    return isinstance(node, exp.ExplodingGenerateSeries)


def _set_keys(
    query: exp.Expr, arg: str, rows: list[list[exp.Expr]] | None, told: bool
) -> None:
    """Write the keys of *query* that generate rows as what they come to.

    As their value where *rows*, theirs, is one; otherwise they stay where an
    output *told* apart is read, and are left out where it is not.
    """
    keys = _key_list(query, arg)
    generating = _keys_generating(query, arg)
    if keys is None or not generating:
        return
    values = dict(
        zip(
            map(id, generating),
            (
                rows[0]
                if rows and len(rows) == 1 and len(rows[0]) == len(generating)
                else []
            ),
            strict=False,
        )
    )
    kept = []
    for key in keys.expressions:
        if not _own_generators(key):
            kept.append(key)
        elif id(key) in values:
            value = values[id(key)]
            if value.find(exp.Column) is None:
                # A constant, but no output's position.
                constant = value.this if isinstance(value, exp.Ordered) else value
                written = exp.cast(constant.copy(), "text")
                if constant is value:
                    value = written
                else:
                    constant.replace(written)
            kept.append(value)
        elif told:
            kept.append(key)
    if kept:
        keys.set("expressions", kept)
    else:
        query.set(arg, None)


#: On a row generator, whether it runs after the grouping, on each group.
_RUNS_AFTER = "runs_after"


class _Rows(Enum):
    """What the row generators of a relation leave of its rows."""

    #: None: a list is empty, or no value passes.
    NONE = "none"
    #: Each reader is left one row per row it joins.
    ONE = "one"
    #: As many as there are without what merges them.
    UNMERGED = "unmerged"
    #: Several of each.
    REPEATED = "repeated"


def _write_merged(
    outputs: list[exp.Expr], keys: list[exp.Expr], rows: list[list[exp.Expr]] | None
) -> None:
    """Write each of *outputs* that is one of *keys* as its value, if it has one.

    ``SELECT DISTINCT order_id, UNNEST([7, 7]) AS n`` returns a row per order.
    """
    if rows is None or len(rows) != 1:
        return
    values = list(zip([key.copy() for key in keys], rows[0], strict=True))
    for output in outputs:
        value = next((v for key, v in values if key == output), None)
        if value is not None and output.parent is not None:
            named = isinstance(output.parent, exp.Alias)
            output.replace(value.copy() if named else exp.alias_(value, "unnest"))


def _stored(kind: str) -> frozenset[Held]:
    """What a column of a table of *kind* may hold (:data:`Kinds`)."""
    of = {"approx": Held.FLOAT, "text": Held.TEXT, "": Held.OPEN}
    return frozenset({of.get(kind, Held.EXACT)})


def _named_kinds(
    tree: exp.Expr, kinds: Kinds | None, narrow: Collection[str] = ()
) -> NamedKinds:
    """What the columns *tree* reads hold, by their names alone.

    Of each table with a column of the name, and of what *tree* itself gives
    the name to. Nothing where it gives names that are not written. *narrow*
    are the names whose columns hold integers of 32 bits at most.
    """
    tables = list(tree.find_all(exp.Table))
    if tree.find(exp.Pivot) or any(
        not isinstance(table.this, exp.Identifier) for table in tables
    ):
        return NamedKinds()
    #: What each name is given to, None for something not written.
    given: list[tuple[str, exp.Expr | None]] = []
    for alias in tree.find_all(exp.TableAlias):
        query = alias.parent.this if alias.parent is not None else None
        values: list[exp.Expr] = []
        if isinstance(query, exp.Select) and not query.is_star:
            values = [output.unalias() for output in query.selects]
        for at, column in enumerate(alias.args.get("columns") or []):
            given.append((column.name, values[at] if at < len(values) else None))
    for select in tree.find_all(exp.Select):
        given += [(o.alias, o.unalias()) for o in select.selects if o.alias]
    given += [(alias.alias, alias.this) for alias in tree.find_all(exp.Alias)]
    for union in tree.find_all(exp.SetOperation):
        # The outputs of the second go by the names of the first.
        first, second = union.this.unnest(), union.expression.unnest()
        while isinstance(first, exp.SetOperation):
            first = first.this.unnest()
        while isinstance(second, exp.SetOperation):
            second = second.this.unnest()
        if not all(isinstance(q, exp.Select) for q in (first, second)) or (
            first.is_star or second.is_star
        ):
            return NamedKinds()
        given += [
            (name, output.unalias())
            for name, output in zip(first.named_selects, second.selects, strict=False)
        ]
    held: dict[str, set[str]] = {}
    for tables_of in (kinds or {}).values():
        for columns in tables_of.values():
            for column, kind in columns.items():
                held.setdefault(column.lower(), set()).add(kind)
    renamed = [
        (name.lower(), value)
        for name, value in given
        if not isinstance(value, exp.Column) or value.name.lower() != name.lower()
    ]
    others = {name for name, _ in renamed}
    #: What the columns of tables hold, and nothing yet for a name given.
    holding = {name: any_of(map(_stored, of)) for name, of in held.items()}
    for name in narrow:
        if holding.get(name) == frozenset({Held.EXACT}):
            holding[name] = frozenset({Held.SMALL})
    stored = {name: [holding[name]] for name in others if name in holding}
    holding |= {name: stored.get(name, [frozenset()])[0] for name in others}
    given_to = {name: [value for of, value in renamed if of == name] for name in others}
    while True:
        # What each may hold only grows, so this ends.
        grown = {
            name: holding[name]
            | any_of(
                [
                    *stored.get(name, []),
                    *(
                        (
                            frozenset({Held.OPEN})
                            if value is None
                            else held_by(value, holding)
                        )
                        for value in given_to[name]
                    ),
                ]
            )
            for name in others
        }
        if all(holding[name] == of for name, of in grown.items()):
            break
        holding |= grown
    return NamedKinds(
        exact=frozenset(
            name
            for name, of in held.items()
            if name not in others and all(kind.startswith("exact") for kind in of)
        ),
        settled=frozenset(
            name
            for name, of in holding.items()
            if not of & {Held.FLOAT, Held.DOUBLE, Held.OPEN}
        ),
        held=holding,
    )


def _take_generators(
    query: exp.Expr,
    dialect: str,
    names: NamedKinds,
) -> tuple[_Rows | None, list[exp.Select]]:
    """Take the row generators out of *query*'s keys, and say what they leave.

    The generators of a grouping run before HAVING, QUALIFY and those of the
    outputs, the sort keys and ``DISTINCT ON``, and either in step: as many
    rows as the longest list has. A grouping and a DISTINCT merge the rows
    that are equal again. Rows still several are so for each use of the
    relation (:func:`uses`) that does not leave one of them; and where one is
    left per grouping key, the use has to fix those keys. None without any
    generator. And the relations that pass on several of them.
    """
    exact, settled = names.exact, names.settled
    inner = _sorted_query(query)
    select = inner if isinstance(inner, exp.Select) else None
    if select is not None:
        _write_placed_keys(select)
    ordering = _keys_generating(query, "order")
    if select is None:
        if not ordering:
            return None, []
        rows = _longest(_generators_in(ordering), dialect)
        _set_keys(
            query,
            "order",
            _in_step(ordering, [0], dialect) if rows == 1 else None,
            False,
        )
        several = 2 if rows is None else rows
        return {0: _Rows.NONE, 1: _Rows.ONE}.get(several, _Rows.REPEATED), []
    outputs = [output.unalias() for output in select.selects]
    grouping = _keys_generating(query, "group")
    distinct = select.args.get("distinct")
    on = _keys_generating(inner, "distinct")
    if not (grouping or on or ordering or _generators_in(outputs)):
        return None, []
    named = {o.alias_or_name.lower(): o.unalias() for o in select.selects}

    def written(clause: str) -> list[exp.Expr]:
        """The tests of a clause, an output's name written as the output."""
        tests = []
        for test in required(select.args.get(clause)):
            held = exp.Tuple(expressions=[test.copy()])
            for column in list(held.find_all(exp.Column)):
                output = named.get(column.name.lower())
                if not column.table and output is not None:
                    column.replace(exp.paren(output.copy()))
            tests += held.expressions
        return tests

    having = written("having")
    if any(value_of(test) in (False, None) for test in having):
        return _Rows.NONE, []
    grouped = _generators_in(grouping)
    steps = _steps_left(having, grouped, dialect)
    if steps == []:
        return _Rows.NONE, []
    groups = _in_step(grouping, steps, dialect)

    def runs_after(node: exp.Expr) -> bool:
        # A generator the rows are grouped by is read after, not run again.
        return any(not _is_grouped(n, grouping) for n in _own_generators(node))

    sorting = [
        n
        for n in _generators_in([*outputs, *on, *ordering])
        if not _is_grouped(n, grouping)
    ]
    for node in _generators_in([*outputs, *on, *ordering]):
        node.meta[_RUNS_AFTER] = not _is_grouped(node, grouping)
    longest = _longest(sorting, dialect)
    if longest == 0:
        return _Rows.NONE, []
    apart: list[list[exp.Expr]] | None = None
    after: list[exp.Expr] | None = None
    before = grouping
    distinct_keys: list[exp.Expr] = []
    if distinct is not None:
        # It merges again what the grouping and the sort keys repeat.
        distinct_keys = _distinct_keys(select)
        after = [key for key in distinct_keys if runs_after(key)]
        apart = _in_step(
            after, None if longest is None else list(range(longest)), dialect
        )
    elif longest == 1:
        apart = _in_step(ordering, [0], dialect)

    def of_group(node: exp.Expr) -> bool:
        return any(_is_grouped(n, grouping) for n in _own_generators(node))

    # An output that is no key of DISTINCT ON may pick another row of each key.
    hidden = any(of_group(o) and o not in distinct_keys for o in outputs)
    # What only generates rows in its outputs is judged as it is.
    merges = bool(ordering) or not keeps_rows(select, generating=True)
    windows = [
        window
        for clause in (*outputs, *written("qualify"))
        for window in clause.find_all(exp.Window)
    ]
    picked = _picked_by(written("qualify"), windows)
    # The generated keys HAVING requires to be one constant.
    tested = [
        side
        for test in having
        for side, other in equalities(test)
        if _own_generators(side)
        and value_of(other) is not UNKNOWN
        and (not may_round(other, settled) or _is_told_apart(side))
    ]
    left = _Rows.ONE
    through: list[exp.Select] = []
    for use in uses(
        query,
        [(o.alias_or_name.lower(), o.unalias()) for o in select.selects],
        names,
    ):
        # One number of each partition, or a group for each.
        numbers = [
            *use.tests,
            *(
                exp.EQ(this=output.copy(), expression=exp.Literal.number(1))
                for output in (*use.equated, *use.grouped)
            ),
        ]
        numbered = picked if picked is not None else _picked_by(numbers, windows)
        ones = _ones(use)
        # Several keys may be equal to one FLOAT.
        fixed = [o for o in use.equated if not any(o is other for other in use.rounded)]
        fixed += [*use.grouped, *ones]
        fixed += [o for o in use.equated if _is_told_apart(o.unnest())]
        fixed += tested

        def is_fixed(key: exp.Expr, fixed: list[exp.Expr] = fixed) -> bool:
            """Whether *key* is one value, by itself or by the columns it reads.

            Where one of the rows generated of each row is left.
            """
            return _is_one_of(key, fixed) or (
                key.find(exp.Query, exp.Window, exp.AggFunc, exp.Anonymous) is None
                and not is_volatile(key)
                and all(_is_one_of(c, fixed) for c in key.find_all(exp.Column))
            )

        # Numbered by a reader, the rows were repeated before.
        last = _picked_by(numbers, windows, by_reader=True)
        picks = numbered is not None and all(map(is_fixed, numbered))
        if distinct is not None:
            # What a window tells apart, a DISTINCT does not merge.
            before = [
                key
                for key in _keys_left(distinct_keys, ones)
                if (runs_after(key) and (hidden or of_group(key)))
                or (not runs_after(key) and (of_group(key) or key.find(exp.Window)))
            ]
        if (
            last is None
            and (
                (
                    before
                    and not picks
                    and (distinct is not None or numbered is None)
                    and not _leaves_one(
                        before, grouped, use, having, exact, settled, dialect
                    )
                )
                or (
                    merges
                    and sorting
                    and after != []
                    and not _leaves_one(
                        after, sorting, use, [], exact, settled, dialect, after=True
                    )
                )
            )
            and not (
                grouped
                and merges
                and sorting
                and _pairs_leave_one(
                    distinct_keys if distinct is not None else None,
                    grouping,
                    grouped,
                    sorting,
                    use,
                    having,
                    exact,
                    dialect,
                )
            )
        ):
            left = _Rows.REPEATED
            through += use.through
            continue
        identities = [last] if last is not None else []
        if last is None and not picks:
            identities = _identities(select, numbered)
        if identities and not any(
            all(map(is_fixed, _keys_left(keys, ones))) for keys in identities
        ):
            left = max(left, _Rows.UNMERGED, key=list(_Rows).index)
            if not any(
                all(map(is_fixed, _keys_left(keys, ones))) for keys in use.merged
            ):
                through += use.through
    if left is not _Rows.REPEATED:
        for node in (*grouped, *(sorting if merges else ())):
            node.meta[ONE_READ] = True
    if longest == 1:
        for node in _generators_in(select.selects):
            if node.parent is not select and not _is_grouped(node, grouping):
                node.replace(_at_step(node, 0, dialect))
    if distinct is not None and after and not distinct.args.get("on"):
        _write_merged(after, after, apart)
    _write_merged(outputs, grouping, groups)
    shown = any(_is_grouped(n, grouping) for n in _generators_in(outputs))
    _set_keys(query, "group", groups, bool(grouping) and shown)
    _set_keys(inner, "distinct", apart, True)
    _set_keys(query, "order", apart if distinct is None else None, False)
    if groups is not None and len(groups) == 1:
        # Its one value is what the outputs return of such a key.
        for key, value in zip(grouping, groups[0], strict=True):
            for output in select.selects:
                for node in list(output.find_all(type(key))):
                    if node is not output and node == key:
                        node.replace(value.copy())
    if any(map(_own_generators, having)):
        tests = [test for test in having if not _own_generators(test)]
        select.set("having", exp.Having(this=exp.and_(*tests)) if tests else None)
    return left, through


def _distinct_keys(select: exp.Select) -> list[exp.Expr]:
    """What the DISTINCT of *select* returns one row per value of."""
    on = select.args["distinct"].args.get("on")
    if on:
        return list(on.expressions)
    return [output.unalias() for output in select.selects]


def _identities(
    select: exp.Select, numbered: list[exp.Expr] | None
) -> list[list[exp.Expr]]:
    """What *select* returns one row per value of, each way it merges rows."""
    group = select.args.get("group")
    found = [_distinct_keys(select)] if select.args.get("distinct") is not None else []
    if numbered is not None and not found:
        found.append(numbered)
    if group is None or not group.expressions or (found and _generators_in([group])):
        return found
    outputs = select.selects
    keys = []
    for key in group.expressions:
        if isinstance(key, exp.Literal) and key.is_int:
            at = int(key.this) - 1
            key = outputs[at].unalias() if 0 <= at < len(outputs) else key
        keys.append(key)
    return [*found, keys]


#: Aggregates that return a value one of the rows has.
_PICKING = (exp.Max, exp.Min, exp.AnyValue, exp.First, exp.Last)


def _ungrouped(query: exp.Expr) -> exp.Expr:
    """*query* with the rows it merges kept apart, for its repeats to be judged.

    Each row it returns comes several times, whatever it merges: its
    grouping only hid the relationship its rows are joined by. A value the
    merged rows make together is NULL.
    """
    if isinstance(query, exp.Subquery):
        query.set("this", _ungrouped(query.this))
    elif isinstance(query, (exp.Except, exp.Intersect)):
        return _ungrouped(query.this)
    elif isinstance(query, exp.Union):
        query.set("distinct", False)
        for side in ("this", "expression"):
            query.set(side, _ungrouped(query.args[side]))
    elif isinstance(query, exp.Select):
        _filter_before_grouping(query)
        for arg in ("group", "having", "distinct", "qualify"):
            query.set(arg, None)
        outputs = exp.Tuple(expressions=query.expressions)
        for node in list(outputs.find_all(exp.AggFunc, exp.Window)):
            if node.find_ancestor(exp.Query) is None:
                picks = isinstance(node, _PICKING) and node.this is not None
                node.replace(node.this.copy() if picks else exp.Null())
        for call in list(outputs.walk(prune=lambda n: isinstance(n, exp.Query))):
            # sqlglot writes in no relation with an output of another value each time.
            if is_volatile_call(call):
                call.replace(exp.Null())
        query.set("expressions", outputs.expressions)
        for relation in _relation_holders_read(query):
            if isinstance(relation, exp.Subquery):
                relation.set("this", _ungrouped(relation.this))
    # What a LIMIT leaves of the repeats it does not say.
    if row_limit(query) != 0:
        query.set("limit", None)
        query.set("offset", None)
    return query


def _filter_before_grouping(select: exp.Select) -> None:
    """Write what HAVING tests of the grouping keys, and no aggregate, in WHERE."""
    having = select.args.get("having")
    if having is None:
        return
    aliases = {o.alias.lower() for o in select.selects if isinstance(o, exp.Alias)}
    condition = having.this
    for test in condition.flatten() if isinstance(condition, exp.And) else [condition]:
        if test.find(exp.AggFunc, exp.Window, exp.Query) is None and not any(
            not column.table and column.name.lower() in aliases
            for column in test.find_all(exp.Column)
        ):
            select.where(test.copy(), copy=False)


def _one_at_most(query: exp.Expr) -> bool:
    """Whether a LIMIT of *query*, or in its parentheses, leaves it one row."""
    while True:
        limit = row_limit(query)
        if limit is not None and limit <= 1:
            return True
        if not isinstance(query, exp.Subquery):
            return False
        query = query.this


def _merges_nothing(query: exp.Expr) -> bool:
    """Whether *query* groups by a value no two rows share: ``uuid()``."""
    if not isinstance(query, exp.Select) or query.args.get("qualify"):
        return False
    keys = [k for a in ("group", "distinct") if (k := _key_list(query, a)) is not None]
    merged = [key for held in keys for key in held.expressions]
    distinct = query.args.get("distinct")
    if distinct is not None and not distinct.args.get("on"):
        merged += query.selects
    return any(is_volatile(key) for key in merged)


def _write_named_windows(tree: exp.Expr) -> None:
    """Write each window of a ``WINDOW`` clause where it is named: ``OVER w``."""
    for select in tree.find_all(exp.Select):
        named: dict[str, exp.Window] = {}
        for window in select.args.get("windows") or []:
            _write_window(window, named)
            named[window.name.lower()] = window
        if not named:
            continue
        for window in list(select.find_all(exp.Window)):
            if window.find_ancestor(exp.Select) is select:
                _write_window(window, named)
        select.set("windows", None)


def _write_window(window: exp.Window, named: Mapping[str, exp.Window]) -> None:
    """Write in *window* what the one it names states."""
    source = named.get(window.alias.lower()) if window.args.get("alias") else None
    if source is None:
        return
    for arg in ("partition_by", "order", "spec"):
        value = source.args.get(arg)
        if value and not window.args.get(arg):
            copied = [v.copy() for v in value] if isinstance(value, list) else None
            window.set(arg, copied if copied is not None else value.copy())
    window.set("alias", None)


def _repeats_beside(
    tree: exp.Expr,
    dialect: str,
    kinds: Kinds | None = None,
    narrow: Collection[str] = (),
) -> None:
    """Write each relation a sort key repeats the rows of as one beside repeats.

    ``SELECT order_id FROM order_items ORDER BY UNNEST([1, 2])`` returns
    every row twice, as with the UNNEST in an output, and so do one in
    ``DISTINCT ON`` and in ``GROUP BY``, and one that sorts a union or a
    query in parentheses. Without such keys (:func:`_take_generators`) and
    what merges rows (:func:`_ungrouped`) the relation is read beside an
    UNNEST of two rows (:func:`_mark_repeats`). One whose keys generate no
    row returns none. The statement's own keys repeat its answer, and are
    judged as written.
    """
    if tree.find(*ROW_GENERATORS) is None:
        return
    readers: list[exp.Select] = []
    names = _named_kinds(tree, kinds, narrow)
    # Innermost first: what is put around a query then holds it as rewritten.
    for query in reversed(list(tree.find_all(exp.Query))):
        if not is_relation(query):
            continue
        try:
            left, through = _take_generators(query, dialect, names)
        except _MISTAKES as error:
            # What was not worked out is not one row for that.
            logger.warning("Could not follow the generated rows: %r", error)
            left, through = _Rows.REPEATED, []
        if left is _Rows.NONE:
            query.set("limit", exp.Limit(expression=exp.Literal.number(0)))
        if _one_at_most(query):
            continue
        readers += through
        if left is not _Rows.REPEATED:
            if left is _Rows.UNMERGED or _merges_nothing(query):
                merged = _ungrouped(query)
                if left is _Rows.UNMERGED and isinstance(merged, exp.Select):
                    _write_made_of(merged)
            continue
        beside = exp.Select(
            expressions=[
                exp.Column(this=exp.Star(), table=exp.to_identifier(SORTED)),
            ]
        )
        held = query.copy()
        if isinstance(held, exp.Subquery):
            # A relation keeps its name; what it holds is put beside.
            alias = held.args.get("alias")
            held.set("alias", None)
        else:
            alias = None
        merged = _ungrouped(held)
        if isinstance(merged, exp.Select):
            _write_made_of(merged)
        relation = exp.Subquery(
            this=merged, alias=exp.TableAlias(this=exp.to_identifier(SORTED))
        )
        beside.set(_key(beside, "from"), exp.From(this=relation))
        _mark_repeats(beside, True)
        in_place = isinstance(query.parent, (exp.CTE, exp.Subquery))
        query.replace(beside if in_place else exp.Subquery(this=beside, alias=alias))
    for reader in readers:
        # One that keeps the repeats apart, by grouping by them too, hides them.
        if not any(
            node.find_ancestor(exp.Select) is reader
            and not isinstance(node, (*_PICKING, exp.RowNumber))
            and not isinstance(node.parent, exp.Window)
            for node in reader.find_all(exp.AggFunc)
        ):
            _ungrouped(reader)


def _qualified(
    parsed: exp.Expr,
    dialect: str,
    schema: Schema | None,
    visible: Visible | None = None,
    columns_first: bool = False,
    kinds: Kinds | None = None,
    narrow: Collection[str] = (),
) -> exp.Expr | None:
    """*parsed* with every column qualified by its relation, or None.

    The outputs that generate one row are written out first (:func:`_spread`),
    so a reader's column of a struct's field resolves. In DuckDB and
    ClickHouse, a relation that returns a name twice has its outputs named
    apart (:func:`_qualified_apart`); a reader's ``i.item_id_1`` is unknown to
    sqlglot until then, so where the query does not qualify as it is, it is
    tried again leaving such a name to be found once they are.
    """
    attempts = (schema, None) if schema else (None,)
    repeating = dialect in _REPEATING
    for attempt in attempts:
        for partial in (False, True) if repeating else (False,):
            try:
                qualified = _qualified_apart(
                    partial_call(
                        _prepared,
                        parsed,
                        dialect,
                        attempt,
                        visible,
                        columns_first,
                        kinds,
                        narrow,
                    ),
                    dialect,
                    _sqlglot_schema(attempt, visible, dialect) if attempt else None,
                    partial,
                )
                _align_by_name(qualified)
                _write_star_keys(qualified)
                _plain_folds(qualified, dialect, kinds)
                return qualified
            except _FAILURES as error:
                logger.debug("Could not qualify the query: %s", error)
    return None


#: The key of a ``COALESCE``'s ``meta`` marking it one the query wrote, as
#: against one sqlglot wrote for a folded column (:func:`_plain_folds`).
_WRITTEN_COALESCE = "oba_written_coalesce"

#: Dialects whose column a ``USING`` or ``NATURAL`` join folds holds the
#: values of the one it is: DuckDB returns the left column as it is (the
#: right one of a ``RIGHT`` join), ClickHouse casts it to a type both fit
#: without loss and refuses a join of two that have none (Int64 and
#: Float64). Both verified live.
_FOLDS_KEEP_VALUES = frozenset({"duckdb", "clickhouse"})


def _plain_folds(tree: exp.Expr, dialect: str, kinds: Kinds | None) -> None:
    """Each column a join folds, as sqlglot writes it, written as the column.

    sqlglot writes the column ``a JOIN b USING (k)`` folds -- and a
    ``NATURAL`` join's -- as ``COALESCE(a.k, b.k)``: an expression, which
    ties no later join to a foreign key and keys no group, so a query joining
    such a relation by ``k`` looked like a fan-out. Under the join's
    equality it holds one column's values: of an inner or ``LEFT`` join the
    first (left) one's, of a ``RIGHT`` join the joined one's -- where the
    database keeps them (:data:`_FOLDS_KEEP_VALUES`), and elsewhere where
    both columns hold one kind of value (*kinds*): an integer and a float
    are cast to a float, in which 16777216 and 16777217 are one value. A
    ``FULL`` join's is both. A ``COALESCE`` the query wrote stays one: of
    an integer and a float it is the float.
    """
    # A table name a CTE may shadow names no table of known kinds: the CTE
    # may cast the column (``item_id::double precision AS item_id``).
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for select in tree.find_all(exp.Select):
        relations = {
            relation.alias_or_name: relation
            for relation in _relation_holders_read(select)
        }
        kept: dict[frozenset[str], exp.Column] = {}
        for join in select.args.get("joins") or []:
            side = (join.side or "").upper()
            if (join.kind or "").upper() not in (
                "",
                "INNER",
                "OUTER",
            ) or side == "FULL":
                continue
            joined = join.this.alias_or_name
            for conjunct in conjuncts(join.args.get("on")):
                if not (
                    isinstance(conjunct, exp.EQ)
                    and isinstance(conjunct.this, exp.Column)
                    and isinstance(conjunct.expression, exp.Column)
                ):
                    continue
                first, second = conjunct.this, conjunct.expression
                if first.table == joined:
                    first, second = second, first
                if second.table != joined or first.table == joined:
                    continue
                if dialect not in _FOLDS_KEEP_VALUES and not _one_kind(
                    first, second, relations, kinds, ctes
                ):
                    continue
                pair = frozenset((first.sql(), second.sql()))
                kept[pair] = second if side == "RIGHT" else first
        if not kept:
            continue
        for coalesce in list(select.find_all(exp.Coalesce)):
            arguments = [coalesce.this, *coalesce.expressions]
            if (
                not coalesce.meta.get(_WRITTEN_COALESCE)
                and len(arguments) == 2
                and all(isinstance(a, exp.Column) for a in arguments)
                and coalesce.find_ancestor(exp.Select) is select
            ):
                column = kept.get(frozenset(a.sql() for a in arguments))
                if column is not None:
                    coalesce.replace(column.copy())


def _one_kind(
    first: exp.Column,
    second: exp.Column,
    relations: Mapping[str, exp.Expr],
    kinds: Kinds | None,
    ctes: Collection[str] = (),
) -> bool:
    """Whether *first* and *second* are known to hold one kind of value."""
    found = [_kind_of(c, relations, kinds, ctes) for c in (first, second)]
    return bool(common_kind(found))


#: The key of a table's ``meta`` marking it one of another database, which is
#: not the one *schema* and *kinds* describe under its name.
ELSEWHERE = "oba_elsewhere"


def _kind_of(
    column: exp.Column,
    relations: Mapping[str, exp.Expr],
    kinds: Kinds | None,
    ctes: Collection[str] = (),
) -> str:
    """The kind of value *column* of a table holds; "" if not known.

    Not known of a relation that may be a CTE: one of the name of *ctes*,
    unqualified, whatever table it shadows.
    """
    relation = relations.get(column.table)
    if (
        kinds is None
        or not isinstance(relation, exp.Table)
        or (not relation.db and relation.name.lower() in ctes)
        or relation.meta.get(ELSEWHERE)
    ):
        return ""
    holders = [
        tables[relation.name]
        for db, tables in kinds.items()
        if relation.name in tables and (not relation.db or db == relation.db)
    ]
    if len(holders) != 1:
        return ""
    return holders[0].get(column.name, "")


#: The dialects that name apart the outputs a relation repeats
#: (:func:`_name_repeats_apart`).
_REPEATING = ("duckdb", "clickhouse")

#: The most times a query is qualified again with its relations' outputs
#: named apart: a relation reading one so named may then show a name twice.
_MAX_APART_ROUNDS = 4


def _prepared(
    parsed: exp.Expr,
    dialect: str,
    schema: Schema | None,
    visible: Visible | None,
    columns_first: bool = False,
    kinds: Kinds | None = None,
    narrow: Collection[str] = (),
) -> exp.Expr:
    """A copy of *parsed*, written as sqlglot is to qualify it.

    The outputs that generate one row written out (:func:`_spread`), sort
    keys that generate several beside them (:func:`_repeats_beside`),
    ``COLUMNS()`` written out (:func:`_write_columns`), ClickHouse's
    aliases read (:func:`_read_as_aliases`) -- with *columns_first*, as
    under ``prefer_column_name_to_alias`` -- a relation's outputs that
    repeat a name named apart (:func:`_write_repeats_apart`) and grouping
    keys by position with them (:func:`_unplace_positions`).
    """
    tree = parsed.copy()
    star_known = _star_known(schema, visible)
    star_columns = _star_columns(schema, visible)
    all_columns = _star_columns(schema, None)
    judge = _StarJudge(
        _ctes_of(tree),
        star_known,
        places=False,
        dialect=dialect,
        star_columns=star_columns,
    )
    _tested_apart(tree, dialect, lambda read: judge.columns_of(read, all_columns))
    _write_quantifiers(tree)
    _name_generators(tree)
    _open_parentheses(tree)
    _write_named_windows(tree)
    _repeats_beside(tree, dialect, kinds, narrow)
    _spread(tree, dialect)
    if dialect == "duckdb":
        _write_matched_stars(tree)
    _align_by_name(tree)
    for coalesce in tree.find_all(exp.Coalesce):
        coalesce.meta[_WRITTEN_COALESCE] = True
    _write_columns(tree, star_known, star_columns, all_columns, dialect)
    if dialect == "clickhouse":
        judge = _StarJudge(
            _ctes_of(tree),
            star_known,
            places=False,
            dialect=dialect,
            star_columns=star_columns,
        )
        for select in reversed(list(tree.find_all(exp.Select))):
            _read_as_aliases(
                select,
                _column_owner(select, judge, all_columns) if columns_first else None,
            )
    if dialect in _REPEATING:
        _write_repeats_apart(tree, star_known, star_columns, dialect)
    _unplace_positions(tree, star_known, dialect, star_columns)
    return tree


def _align_by_name(tree: exp.Expr) -> None:
    """Write each ``UNION ... BY NAME`` of *tree* as a union by position.

    ``SELECT order_id, qty ... UNION ALL BY NAME SELECT qty, item_id ...``
    returns ``order_id``, ``qty`` and ``item_id``, each NULL in a branch
    without it: the branches are written so, each output at its place. One
    with a star is left until the star is written out, and as it is where it
    cannot be. Inner unions first, whose outputs an outer one aligns.
    """
    for union in reversed(list(tree.find_all(exp.Union))):
        if not union.args.get("by_name") or union.args.get("on"):
            continue
        left, right = _leaves(union.left), _leaves(union.right)
        if not left or not right or union.side or union.kind:
            continue
        lists = [_output_names(left[0]), _output_names(right[0])]
        if any(names is None for names in lists):
            continue
        ours, theirs = (names or [] for names in lists)
        if any(len(leaf.expressions) != len(ours) for leaf in left) or any(
            len(leaf.expressions) != len(theirs) for leaf in right
        ):
            continue
        first = {name.lower(): name for name in reversed([*ours, *theirs])}
        order = list(dict.fromkeys(name.lower() for name in [*ours, *theirs]))
        for leaves, names in ((left, ours), (right, theirs)):
            places = {name.lower(): i for i, name in reversed(list(enumerate(names)))}
            for leaf in leaves:
                outputs = list(leaf.expressions)
                leaf.set(
                    "expressions",
                    [
                        (
                            exp.alias_(outputs[places[name]].unalias(), first[name])
                            if name in places
                            else exp.alias_(exp.Null(), first[name])
                        )
                        for name in order
                    ],
                )
        union.set("by_name", None)


def _leaves(query: exp.Expr) -> list[exp.Select]:
    """The SELECTs of a chain of set operations by position; empty if other."""
    while isinstance(query, exp.Subquery):
        query = query.this
    if isinstance(query, exp.SetOperation):
        if query.args.get("by_name"):
            return []
        left, right = _leaves(query.left), _leaves(query.right)
        return [*left, *right] if left and right else []
    return [query] if isinstance(query, exp.Select) else []


def _output_names(select: exp.Select) -> list[str] | None:
    """The names of *select*'s outputs; None with a star or ``COLUMNS()``.

    An output without one is called by its text, as good as any here.
    """
    if any(
        projection.find(exp.Star, exp.Columns) is not None
        and projection.find(exp.AggFunc) is None
        for projection in select.expressions
    ):
        return None
    return [p.alias_or_name or p.sql() for p in select.expressions]


def _write_matched_stars(tree: exp.Expr) -> None:
    """Write each output ``COLUMNS(* ...)`` of *tree* as the star it is.

    DuckDB returns for ``SELECT COLUMNS(* REPLACE (1 AS item_id))`` what
    ``SELECT * REPLACE (1 AS item_id)`` does. Inside a function or under an
    alias it is no star, and stays.
    """
    for select in tree.find_all(exp.Select):
        for projection in list(select.expressions):
            matcher = projection.unnest()
            if not isinstance(matcher, exp.Columns) or matcher.args.get("unpack"):
                continue
            star = matcher.this
            if isinstance(star, exp.Star) or (
                isinstance(star, exp.Column) and isinstance(star.this, exp.Star)
            ):
                projection.replace(star)


def _ctes_of(tree: exp.Expr) -> dict[str, list[exp.Expr]]:
    """Each CTE body of *tree*, by its lower-cased name."""
    ctes: dict[str, list[exp.Expr]] = {}
    for cte in tree.find_all(exp.CTE):
        ctes.setdefault(cte.alias_or_name.lower(), []).append(cte.this)
    return ctes


def _write_repeats_apart(
    tree: exp.Expr,
    star_known: Callable[[exp.Table], bool | None],
    star_columns: Callable[[exp.Table], tuple[str, ...] | None],
    dialect: str,
) -> None:
    """Each CTE or derived table returning a name twice, its outputs apart.

    Written out -- its stars as the columns they surely return -- each under
    the name the database gives it (:meth:`_StarJudge.output_names`): ``SELECT
    item_id, qty AS item_id`` as ``item_id, qty AS item_id_1`` in DuckDB.
    sqlglot then finds every name of it once, and a relation reading it --
    ``SELECT * EXCLUDE (item_id) FROM x``, joined ``USING (order_id)`` --
    qualifies, which it did not while the name was there twice. Only where
    every output is known: of the others, the qualified query's outputs are
    named apart instead (:func:`_name_repeats_apart`). Rounds repeat while
    one is written, for a relation reading one so written.
    """
    for _ in range(len(_relation_holders(tree)) + 1):
        judge = _StarJudge(
            _ctes_of(tree),
            star_known,
            places=False,
            dialect=dialect,
            star_columns=star_columns,
        )
        wrote = False
        for holder in _relation_holders(tree):
            body = holder.this
            while isinstance(body, (exp.SetOperation, exp.Subquery)):
                body = body.left if isinstance(body, exp.SetOperation) else body.this
            if not isinstance(body, exp.Select):
                continue
            outputs, complete = judge.outputs(body)
            if not complete or any(value is None for _, value, _ in outputs):
                continue
            names = judge.output_names(outputs)
            if names == [name.name for name, _, _ in outputs]:
                continue
            if dialect == "clickhouse" and any(
                isinstance(
                    star.this if isinstance(star, exp.Column) else star, exp.Star
                )
                and len(_relation_holders_read(body)) > 1
                for star in body.selects
            ):
                # Its join names a column two relations have otherwise.
                continue
            body.set(
                "expressions",
                [
                    _written_output(name, value, unique)
                    for (name, value, _), unique in zip(outputs, names)
                ],
            )
            wrote = True
        if not wrote:
            return


def _relation_holders_read(select: exp.Select) -> list[exp.Expr]:
    """The relations *select* reads: its ``FROM`` and each join's."""
    from_ = _arg(select, "from")
    return ([from_.this] if from_ is not None else []) + [
        join.this for join in select.args.get("joins") or []
    ]


def _written_output(
    name: exp.Identifier, value: exp.Expr | None, unique: str
) -> exp.Expr:
    """An output written out under *unique* (:func:`_write_repeats_apart`)."""
    assert value is not None
    if isinstance(value, exp.Alias):
        if unique == name.name:
            return value
        renamed = exp.alias_(value.this.copy(), exp.to_identifier(unique))
        renamed.meta.update(value.meta)
        return renamed
    if unique == name.name:
        if isinstance(value, exp.Column) and value.name == unique:
            return value
        return exp.alias_(value.copy(), name.copy())
    return exp.alias_(value.copy(), exp.to_identifier(unique))


def _qualify(
    tree: exp.Expr, dialect: str, schema: MappingSchema | None, partial: bool
) -> exp.Expr:
    qualified: exp.Expr = qualify(
        tree,
        dialect=dialect,
        schema=schema,
        validate_qualify_columns=False,
        quote_identifiers=False,
        identify=False,
        allow_partial_qualification=partial,
    )
    return qualified


def _qualified_apart(
    prepare: Callable[[], exp.Expr],
    dialect: str,
    schema: MappingSchema | None,
    partial: bool,
) -> exp.Expr:
    """The query *prepare* writes, qualified, each relation's outputs apart.

    sqlglot writes out no star reading a relation that returns a name twice,
    and has by then written each ``USING`` and ``NATURAL`` join as an
    ``ON``: qualified again, that star would return the column such a join
    folds twice. So each relation whose outputs were named apart
    (:func:`_name_repeats_apart`) is put, as qualified, into the query as
    prepared anew, and that is qualified -- again, while a relation reading
    one so named shows a name twice, at most :data:`_MAX_APART_ROUNDS`
    times. With *partial*, a name sqlglot does not know is left; once the
    outputs are apart, the query is qualified once more without.
    """
    qualified = _qualify(prepare(), dialect, schema, partial)
    if dialect not in _REPEATING:
        return qualified
    # Every relation named apart in any round: put in anew each round, as a
    # relation reading one is qualified against it.
    apart: set[int] = set()
    for _ in range(_MAX_APART_ROUNDS):
        holders = _relation_holders(qualified)
        renamed = _name_repeats_apart(qualified, dialect)
        if not renamed:
            break
        apart.update(renamed)
        fresh = prepare()
        anew = _relation_holders(fresh)
        if [type(h) for h in anew] != [type(h) for h in holders] or any(
            isinstance(h, exp.CTE) and h.alias_or_name != n.alias_or_name
            for h, n in zip(holders, anew)
        ):
            # Not the same relations: qualified again as it is.
            qualified = _qualify(qualified, dialect, schema, partial)
            break
        for number in sorted(apart):
            anew[number].set("this", holders[number].this.copy())
        qualified = _qualify(fresh, dialect, schema, partial)
    else:
        qualified = _qualify(qualified, dialect, schema, partial)
    if partial:
        qualified = _qualify(qualified, dialect, schema, False)
    return qualified


def _relation_holders(tree: exp.Expr) -> list[exp.Expr]:
    """The CTEs and the derived tables of *tree*: each holds its query."""
    return [*tree.find_all(exp.CTE)] + [
        subquery
        for subquery in tree.find_all(exp.Subquery)
        if isinstance(subquery.parent, (exp.From, exp.Join))
    ]


class _StarSchema(MappingSchema):
    """A schema whose star returns, of some tables, only some of the columns.

    sqlglot has its own ``visible`` columns for that, but finds them under
    the name the query writes: ``FROM orders`` finds a schema named
    ``orders``, not the table, and its star then returns no column -- a
    reader of the CTE ``SELECT * FROM orders`` was left reading columns
    nothing returned. Here a star's columns are found under the table the
    name resolves to, as the table's columns are.
    """

    def __init__(
        self,
        tables: dict[str, object],
        stars: Mapping[tuple[str, str], Collection[str]],
        dialect: str,
    ) -> None:
        super().__init__(tables, dialect=dialect)
        self._stars = {
            (self._spelled(db), self._spelled(table)): {
                self._spelled(column, is_table=False) for column in columns
            }
            for (db, table), columns in stars.items()
        }

    def _spelled(
        self,
        name: str | exp.Identifier,
        is_table: bool = True,
        dialect: DialectType = None,
        normalize: bool | None = None,
    ) -> str:
        """*name* as this schema spells its own names (``normalize_name``)."""
        return normalize_name(
            name,
            dialect=dialect or self.dialect,
            is_table=is_table,
            normalize=self.normalize if normalize is None else normalize,
        ).name

    def column_names(
        self,
        table: exp.Table | str,
        only_visible: bool = False,
        dialect: DialectType = None,
        normalize: bool | None = None,
    ) -> list[str]:
        columns = super().column_names(table, dialect=dialect, normalize=normalize)
        if not only_visible or not columns:
            return columns
        node = exp.to_table(table, dialect=dialect or self.dialect)
        name = self._spelled(node.this, dialect=dialect, normalize=normalize)
        db = node.args.get("db")
        # A name without its schema is the one table of that name, as sqlglot
        # finds its columns.
        found = (
            [self._spelled(db, dialect=dialect, normalize=normalize)]
            if db
            else [
                schema
                for schema, tables in self.mapping.items()
                if isinstance(tables, dict) and name in tables
            ]
        )
        star = self._stars.get((found[0], name)) if len(found) == 1 else None
        return columns if star is None else [c for c in columns if c in star]


def _sqlglot_schema(
    schema: Schema, visible: Visible | None, dialect: str
) -> MappingSchema:
    """*schema* as sqlglot reads it, a star returning the columns it returns.

    Those *visible* gives, and every column of a table it does not name
    (:data:`Visible`).
    """
    tables: dict[str, object] = {
        db: {table: dict(columns) for table, columns in db_tables.items()}
        for db, db_tables in schema.items()
    }
    if not visible:
        return MappingSchema(tables, dialect=dialect)
    stars = {
        (db, table): columns
        for db, db_tables in visible.items()
        for table, columns in db_tables.items()
    }
    return _StarSchema(tables, stars, dialect)


def _star_known(
    schema: Schema | None, visible: Visible | None
) -> Callable[[exp.Table], bool | None]:
    """Whether a star over a table returns columns whose number is known.

    Those of a table *visible* names (:data:`Visible`) -- or of any table of
    *schema*, when it gives none -- and a table named without its schema
    where every table of that name is one. None for a name no table of
    *schema* has; without *schema* no star is written out.
    """
    full: dict[tuple[str, str], bool] = {}
    alone: dict[str, bool] = {}
    for db, tables in (schema or {}).items():
        for table in tables:
            known = visible is None or table in (visible.get(db) or {})
            key = (db.lower(), table.lower())
            full[key] = full.get(key, True) and known
            alone[table.lower()] = alone.get(table.lower(), True) and known

    def star_known(table: exp.Table) -> bool | None:
        name = table.name.lower()
        if table.db:
            return full.get((table.db.lower(), name))
        return alone.get(name)

    return star_known


def _star_columns(
    schema: Schema | None, visible: Visible | None
) -> Callable[[exp.Table], tuple[str, ...] | None]:
    """The columns a star over a table returns, where :func:`_star_known` knows.

    As *schema* spells them; None for a table whose star is not known, or
    named without its schema where more than one table has the name.
    """
    full: dict[tuple[str, str], tuple[str, ...] | None] = {}
    alone: dict[str, list[tuple[str, ...] | None]] = {}
    for db, tables in (schema or {}).items():
        for table, columns in tables.items():
            if visible is None:
                names: tuple[str, ...] | None = tuple(columns)
            else:
                shown = (visible.get(db) or {}).get(table)
                names = None if shown is None else tuple(shown)
            full[(db.lower(), table.lower())] = names
            alone.setdefault(table.lower(), []).append(names)

    def star_columns(table: exp.Table) -> tuple[str, ...] | None:
        name = table.name.lower()
        if table.db:
            return full.get((table.db.lower(), name))
        found = alone.get(name) or []
        return found[0] if len(found) == 1 else None

    return star_columns


def _name_repeats_apart(tree: exp.Expr, dialect: str = "duckdb") -> list[int]:
    """Name each output a CTE or derived table repeats apart, as DuckDB does.

    ``SELECT order_id, qty, order_id`` is read as ``order_id``, ``qty`` and
    ``order_id_1`` -- a third as ``order_id_2``, one already called
    ``order_id_1`` as ``order_id_1_1`` -- and ``i.order_id`` is the first.
    sqlglot finds the name twice and writes no star reading it out: such a
    relation was never written into its reader, and a total summed across
    it passed. Of a union, the first branch names the outputs. ClickHouse
    returns both under the name -- a name it read as an alias already is the
    alias's value (:func:`_read_as_aliases`) -- but a column beside an alias
    of its name, qualified or of a star (``SELECT s.item_id, qty AS
    item_id``), under its relation's: ``s.item_id`` and ``item_id``, the
    alias, as a reader's ``i.item_id`` reads it.

    Returns:
        The positions, in :func:`_relation_holders`, of those renamed.
    """
    renamed: list[int] = []
    for number, holder in enumerate(_relation_holders(tree)):
        body = holder.this
        while isinstance(body, (exp.SetOperation, exp.Subquery)):
            body = body.left if isinstance(body, exp.SetOperation) else body.this
        if not isinstance(body, exp.Select):
            continue
        changed = False
        if dialect == "clickhouse":
            columns_named = _columns_apart_from_aliases(body)
            if columns_named is None:
                continue
            changed = columns_named
        names = [projection.alias_or_name for projection in body.expressions]
        uniques = _apart(names, dialect)
        if uniques != names:
            outputs: list[exp.Expr] = []
            for projection, name, unique in zip(body.expressions, names, uniques):
                if unique != name:
                    node = (
                        projection.this
                        if isinstance(projection, exp.Alias)
                        else projection
                    )
                    projection = exp.alias_(node.copy(), unique)
                outputs.append(projection)
            body.set("expressions", outputs)
            changed = True
        if changed:
            renamed.append(number)
    return renamed


def _apart(names: list[str], dialect: str) -> list[str]:
    """*names* with each repeat named apart (:func:`_name_repeats_apart`)."""
    # ClickHouse tells Item_ID from item_id; DuckDB does not.
    fold = _exact if dialect == "clickhouse" else str.lower
    used: set[str] = set()
    unique_names: list[str] = []
    for name in names:
        unique, suffix = name, 0
        while fold(unique) in used and name:
            suffix += 1
            unique = f"{name}_{suffix}"
        used.add(fold(unique))
        unique_names.append(unique)
    return unique_names


def _exact(name: str) -> str:
    return name


#: The most nodes ClickHouse's aliases may grow a SELECT's outputs by, read
#: through (:func:`_read_as_aliases`): a chain of aliases each reading the one
#: before twice doubles at every link.
_MAX_ALIAS_NODES = 2_000

#: The key of a ClickHouse output's ``meta`` that marks it an alias the query
#: wrote, as against one sqlglot gave a column (:func:`_read_as_aliases`).
_WRITTEN_ALIAS = "oba_written_alias"


def _read_as_aliases(
    select: exp.Select, owner: Callable[[str], str | None] | None = None
) -> bool:
    """Each name *select* reads that ClickHouse reads as an alias, written as it.

    ClickHouse reads a name, wherever an output reads it, as an alias of the
    same SELECT before a column, case and all: ``SELECT item_id AS k, qty AS
    item_id`` returns ``qty`` twice, ``... qty AS Item_ID`` each its own, and
    ``s.item_id``, qualified, is the column. Within an alias's own value, and
    one it was read through, the name is the column: ``SELECT order_id AS
    qty, qty AS order_id`` returns each column under its own name. sqlglot
    reads an alias declared after its reader in one version and not the
    other, and refuses a cycle in one, so each name is written here as what
    ClickHouse reads -- a column so read qualified by the SELECT's one
    relation. Left as it is -- for sqlglot to read -- where two aliases of a
    name have two values (ClickHouse refuses the query), where such a
    column has more than one relation to come from, or past
    :data:`_MAX_ALIAS_NODES`. Every alias the query wrote is marked
    (:data:`_WRITTEN_ALIAS`): ``s.item_id AS item_id`` is one, and a column
    beside it is named apart (:func:`_columns_apart_from_aliases`).

    With *owner* -- the relation a column of a name comes from, None where
    no relation has one (:func:`_column_owner`) -- a name is read as
    ClickHouse reads it under ``prefer_column_name_to_alias``: a column
    where there is one, in the outputs, ``WHERE``, ``GROUP BY`` and
    ``HAVING``, and an alias only where there is none. A column output so
    read keeps its name (:data:`_KEEPS_NAME`).

    Returns:
        Whether any name was read as an alias -- or, with *owner*, as a
        column where an alias of the name stands beside it.
    """
    aliases: dict[str, exp.Expr] = {}
    clash = False
    for projection in select.expressions:
        if isinstance(projection, exp.Alias) and projection.alias:
            projection.meta[_WRITTEN_ALIAS] = True
            if aliases.setdefault(projection.alias, projection.this) != projection.this:
                clash = True
    if clash or not aliases:
        return False
    sole = _sole_relation(select)
    left = [_MAX_ALIAS_NODES]
    read_any = [False]

    def column_of(name: str) -> str | None:
        return owner(name) if owner is not None else None

    def read(value: exp.Expr, through: frozenset[str], depth: int) -> exp.Expr:
        value = value.copy()
        for column in list(value.find_all(exp.Column)):
            if (
                column.table
                or column.name not in aliases
                or column.find_ancestor(exp.Query, exp.Lambda) is not None
            ):
                continue
            relation = column_of(column.name)
            if relation is not None:
                read_any[0] = True
                column.set("table", exp.to_identifier(relation))
                continue
            if column.name in through:
                if sole is not None:
                    column.set("table", exp.to_identifier(sole))
                elif depth:
                    # Read into another output, sqlglot would read it as
                    # the alias again.
                    raise _Abandon(f"{column.name} has more than one relation")
                continue
            read_any[0] = True
            alias = read(aliases[column.name], through | {column.name}, depth + 1)
            left[0] -= _nodes(alias)
            if left[0] < 0:
                raise _Abandon("aliases read through grow too large")
            if column is value:
                return alias
            column.replace(alias)
        return value

    values: list[exp.Expr | None] = []
    pinned: list[tuple[exp.Column, str]] = []
    try:
        for projection in select.expressions:
            if isinstance(projection, exp.Alias):
                values.append(read(projection.this, frozenset({projection.alias}), 0))
            elif isinstance(projection, exp.Star) or projection.find(exp.Star):
                values.append(None)
            else:
                values.append(read(projection, frozenset(), 0))
        if owner is not None:
            for clause in ("where", "group", "having"):
                node = select.args.get(clause)
                for column in node.find_all(exp.Column) if node else ():
                    if (
                        not column.table
                        and column.name in aliases
                        and column.find_ancestor(exp.Select) is select
                    ):
                        relation = column_of(column.name)
                        if relation is not None:
                            pinned.append((column, relation))
    except _Abandon as error:
        logger.debug("Leaving ClickHouse's aliases to sqlglot: %s", error)
        return False
    for column, relation in pinned:
        read_any[0] = True
        column.set("table", exp.to_identifier(relation))
    written: list[exp.Expr] = []
    for projection, value in zip(select.expressions, values):
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if value is None or value == node:
            written.append(projection)
        elif isinstance(projection, exp.Alias):
            projection.set("this", value)
            written.append(projection)
        elif isinstance(projection, exp.Column):
            # A name read as an alias returns the alias's value, by its name;
            # read as a column, the column, by its own.
            read_alias = exp.alias_(value, projection.this.copy())
            keeps = isinstance(value, exp.Column) and value.name == projection.name
            read_alias.meta[_KEEPS_NAME if keeps else _WRITTEN_ALIAS] = True
            written.append(read_alias)
        else:
            written.append(value)
    select.set("expressions", written)
    return read_any[0]


#: The key of a ClickHouse output's ``meta`` that marks a column read under
#: ``prefer_column_name_to_alias`` beside an alias of its name: it keeps its
#: name, as the column it is (:func:`_read_as_aliases`).
_KEEPS_NAME = "oba_keeps_name"


def _column_owner(
    select: exp.Select,
    judge: _StarJudge,
    all_columns: Callable[[exp.Table], tuple[str, ...] | None],
) -> Callable[[str], str | None]:
    """The relation of *select* a column of a name comes from, or None.

    None where no relation has a column of the name, which needs them all
    known; :class:`_Abandon` where two have one, or one may.
    """
    from_ = _arg(select, "from")
    relations = ([from_.this] if from_ is not None else []) + [
        join.this for join in select.args.get("joins") or []
    ]
    known: list[tuple[str, set[str], bool]] = []
    for relation in relations:
        names, complete = judge.columns_of(relation, all_columns)
        known.append((relation.alias_or_name, {n.name for n in names}, complete))

    def owner(name: str) -> str | None:
        holders = [relation for relation, names, _ in known if name in names]
        if len(holders) > 1:
            raise _Abandon(f"{name} is a column of {len(holders)} relations")
        if holders and not holders[0]:
            raise _Abandon(f"{name} is a column of a relation without a name")
        if holders:
            return holders[0]
        if all(complete for _, _, complete in known):
            return None
        raise _Abandon(f"{name} may be a column")

    return owner


def _sole_relation(select: exp.Select) -> str | None:
    """The name *select*'s columns are qualified by, if it reads one relation."""
    from_ = _arg(select, "from")
    if from_ is None or select.args.get("joins") or select.args.get("laterals"):
        return None
    relation = from_.this
    if isinstance(relation, exp.Table) and not relation.args.get("pivots"):
        return relation.alias_or_name or None
    if isinstance(relation, exp.Subquery) and relation.alias:
        return relation.alias
    return None


def _columns_apart_from_aliases(select: exp.Select) -> bool | None:
    """Name each column ClickHouse returns beside an alias of its name apart.

    *select* qualified: ``SELECT s.item_id, qty AS item_id`` returns
    ``s.item_id`` -- the column, under its relation's name, as of a star or
    a ``COLUMNS()`` -- and ``item_id``, the alias; so do ``SELECT *,
    s.item_id AS item_id``, the alias being of the same column. Every name
    ClickHouse read as an alias was already written as its value, and every
    alias the query wrote marked (:func:`_read_as_aliases`).

    Returns:
        Whether a column was renamed; None where two aliases of a name have
        two values, which ClickHouse refuses.
    """
    values: dict[str, exp.Expr] = {}
    for projection in select.expressions:
        if _is_column_output(projection) or projection.meta.get(_KEEPS_NAME):
            continue
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if values.setdefault(projection.alias_or_name, node) != node:
            return None
    written: list[exp.Expr] = []
    renamed = False
    for projection in select.expressions:
        name = projection.alias_or_name
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if name in values and _is_column_output(projection) and node.table:
            projection = exp.alias_(
                node.copy(), exp.to_identifier(f"{node.table}.{name}", quoted=True)
            )
            renamed = True
        written.append(projection)
    if renamed:
        select.set("expressions", written)
    return renamed


def _is_column_output(projection: exp.Expr) -> bool:
    """Whether *projection* is a column under its own name, no alias written."""
    if projection.meta.get(_WRITTEN_ALIAS) or projection.meta.get(_KEEPS_NAME):
        return False
    node = projection.this if isinstance(projection, exp.Alias) else projection
    return isinstance(node, exp.Column) and node.name == projection.alias_or_name


def _write_columns(
    tree: exp.Expr,
    star_known: Callable[[exp.Table], bool | None],
    star_columns: Callable[[exp.Table], tuple[str, ...] | None],
    all_columns: Callable[[exp.Table], tuple[str, ...] | None],
    dialect: str = "",
) -> None:
    """Each ``COLUMNS('...')`` output written out as the columns it returns.

    sqlglot reads ``SELECT COLUMNS('order_id|qty') FROM order_items`` as one
    output, ``_col_0``, which no reader can follow to a column: a CTE so made
    was never written into the query reading it, and an order's total summed
    across its lines passed. Written out -- ``order_items.order_id,
    order_items.qty`` -- it is a CTE like any other. Only an output that is
    the matcher itself, unaliased (an alias is a template in DuckDB), with a
    pattern Python reads as RE2 does (:func:`~src.group_grain.as_re2`), over
    relations whose columns are all known (:meth:`_StarJudge._surely`) --
    in ClickHouse, which matches a column ``*`` leaves out too, tables with
    none -- and joined by no ``USING``, ``NATURAL``, ``SEMI`` or ``ANTI``.
    """
    ctes = _ctes_of(tree)
    selects = list(tree.find_all(exp.Select))
    # Inner queries first: an outer one may read what they write out. A CTE
    # may read one declared before it, which comes later here: round again
    # until nothing more is written out -- each round that writes one out
    # has one fewer to write.
    while _wrote_columns(selects, ctes, star_known, star_columns, all_columns, dialect):
        pass


def _wrote_columns(
    selects: list[exp.Select],
    ctes: dict[str, list[exp.Expr]],
    star_known: Callable[[exp.Table], bool | None],
    star_columns: Callable[[exp.Table], tuple[str, ...] | None],
    all_columns: Callable[[exp.Table], tuple[str, ...] | None],
    dialect: str,
) -> bool:
    """One round of :func:`_write_columns`; whether it wrote any out."""
    wrote = False
    for select in reversed(selects):
        joins = list(select.args.get("joins") or [])
        if any(
            join.args.get("using")
            or join.args.get("method")
            or (join.kind or "").upper() in ("SEMI", "ANTI")
            for join in joins
        ):
            continue
        from_ = _arg(select, "from")
        relations = ([from_.this] if from_ is not None else []) + [
            join.this for join in joins
        ]
        judge = _StarJudge(
            ctes, star_known, places=False, dialect=dialect, star_columns=star_columns
        )
        written: list[exp.Expr] = []
        changed = False
        for projection in select.expressions:
            columns = _columns_of(projection, relations, judge, all_columns, dialect)
            if columns is None:
                written.append(projection)
            else:
                written += columns
                changed = True
        if changed:
            select.set("expressions", written)
            wrote = True
    return wrote


def _columns_of(
    projection: exp.Expr,
    relations: list[exp.Expr],
    judge: _StarJudge,
    all_columns: Callable[[exp.Table], tuple[str, ...] | None],
    dialect: str,
) -> list[exp.Expr] | None:
    """The columns ``COLUMNS('...')`` *projection* returns (:func:`_write_columns`)."""
    table = matched_table(projection)
    if table is None or projection.args.get("unpack"):
        return None
    pattern = matcher_pattern(projection)
    if pattern is None:
        return None
    if table:
        relations = [
            r for r in relations if (r.alias_or_name or "").lower() == table.lower()
        ]
        if len(relations) != 1:
            return None
    columns: list[exp.Expr] = []
    for relation in relations:
        alias = relation.args.get("alias")
        name = alias.this if isinstance(alias, exp.TableAlias) else relation.this
        if not isinstance(name, exp.Identifier):
            return None
        names, complete = judge._surely(relation)
        if not complete:
            return None
        if dialect == "clickhouse" and isinstance(relation, exp.Table):
            every = all_columns(relation)
            if every is not None and len(every) != len(names):
                return None
        columns += [
            exp.Column(this=column.copy(), table=name.copy())
            for column in names
            if pattern.search(column.name)
        ]
    return columns or None


def _unplace_positions(
    tree: exp.Expr,
    star_known: Callable[[exp.Table], bool | None],
    dialect: str = "",
    star_columns: Callable[[exp.Table], tuple[str, ...] | None] | None = None,
) -> None:
    """Mark the grouping keys that a star of unknown width leaves open.

    sqlglot writes a star out and reads ``GROUP BY 7`` as the seventh output
    of what it wrote -- right only where it knows how many columns the star
    returns. Where it does not (:func:`_star_known`), a key behind it may be
    any output (:func:`src.group_grain.unplace`), as when the query is
    judged as written: ``SELECT *, arrayJoin(...) AS a ... GROUP BY 1, ...,
    7`` groups by the generator where ``*`` returns six columns, and by a
    column where it returns seven.

    ``GROUP BY ALL`` groups by the columns the star returns, wherever they
    stand: a ``USING`` or ``NATURAL`` join moves them, it keeps them known.
    Over a table whose star is not known they are not: written out from
    every column, they would take in a key that ClickHouse computes and
    ``*`` leaves out. Such a grouping becomes one by the outputs that are
    plain columns, the columns of each star that is known, and a key for
    the rest that fixes none (:func:`_group_by_columns`): what those columns
    and the WHERE fix still holds.

    Each CTE and query is judged once (:class:`_StarJudge`).
    """
    ctes: dict[str, list[exp.Expr]] = {}
    for cte in tree.find_all(exp.CTE):
        ctes.setdefault(cte.alias_or_name.lower(), []).append(cte.this)
    places = _StarJudge(ctes, star_known, places=True, dialect=dialect)
    columns = _StarJudge(
        ctes, star_known, places=False, dialect=dialect, star_columns=star_columns
    )
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if group is None:
            continue
        if group.args.get("all") and not any(
            v for k, v in group.args.items() if k != "all"
        ):
            if any(
                expands(p, dialect) and not columns.known(p, select)
                for p in select.selects
            ):
                _group_by_columns(select, group, columns, dialect)
            continue
        if not group.expressions:
            continue
        first = next(
            (
                n
                for n, p in enumerate(select.selects)
                if expands(p, dialect) and not places.known(p, select)
            ),
            None,
        )
        if first is None:
            continue
        keys = []
        for key in group.expressions:
            place = grouping_position(key)
            # 1 to first are the outputs before the star; -1 counts from
            # the end, past it.
            behind = place is not None and (place < 0 or place > first)
            keys.append(unplace(key.copy()) if behind else key)
        group.set("expressions", keys)


def _group_by_columns(
    select: exp.Select, group: exp.Group, stars: _StarJudge, dialect: str
) -> None:
    """*group*, a ``GROUP BY ALL``, as a grouping by *select*'s columns.

    Every output that is a column, however aliased or parenthesised; each
    star *stars* knows the columns of, which :func:`_write_star_keys` writes
    out once sqlglot has, and of each it does not, the columns it surely
    returns (:meth:`_StarJudge.named`); and a key that stands for the rest
    (:func:`src.group_grain.unplace`): the other columns of a star not known
    -- or of ``COLUMNS(...)`` -- and expressions, which fix no column.
    """
    keys: list[exp.Expr] = []
    for projection in select.selects:
        if expands(projection, dialect):
            if holds_star(projection) and stars.known(projection, select):
                keys.append(
                    exp.Anonymous(this=_STAR_KEYS, expressions=[projection.copy()])
                )
            else:
                keys += stars.named(projection, select)
            continue
        node = projection.this if isinstance(projection, exp.Alias) else projection
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.Column):
            keys.append(node.copy())
    group.set("all", None)
    group.set("expressions", [*keys, unplace(exp.Star())])


#: A grouping key standing for the columns sqlglot writes a star out as
#: (:func:`_group_by_columns`).
_STAR_KEYS = "_oba_star_keys"


def _write_star_keys(tree: exp.Expr) -> None:
    """Each key for a star's columns as those sqlglot wrote it out as.

    The outputs that are columns of the star's table -- ``i.*`` -- or, for
    ``*``, of any: a known ``*`` is over known tables only, so every column
    output is one it returns or one named beside it, a key either way.
    """
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        if group is None or not any(
            isinstance(key, exp.Anonymous) and key.name.lower() == _STAR_KEYS
            for key in group.expressions
        ):
            continue
        columns = []
        for projection in select.selects:
            node = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(node, exp.Column) and not isinstance(node.this, exp.Star):
                columns.append(node)
        keys: list[exp.Expr] = []
        for key in group.expressions:
            if not (isinstance(key, exp.Anonymous) and key.name.lower() == _STAR_KEYS):
                keys.append(key)
                continue
            star = key.expressions[0]
            if isinstance(star, exp.Column):
                keys += [
                    c.copy() for c in columns if c.table.lower() == star.table.lower()
                ]
            elif isinstance(star, exp.Star):
                keys += [c.copy() for c in columns]
        group.set("expressions", keys)


#: An output of a relation (:meth:`_StarJudge.outputs`): its name as written,
#: the value to write it as (None where none can be), and the relation of a
#: column -- None for an alias.
_Output = tuple[exp.Identifier, "exp.Expr | None", "str | None"]


class _StarJudge:
    """Whether sqlglot writes a star out as the columns the database returns.

    With *places*, in their number and order, so that a grouping key by
    position behind it names the output it lands on: a plain ``*`` or
    ``t.*`` over tables whose star is known (:func:`_star_known`), over CTEs
    and derived tables whose own stars are, and joined without ``USING``,
    ``NATURAL`` or a SEMI or ANTI join, whose columns a star reads
    differently by dialect. Without, only which columns: a ``USING`` or
    ``NATURAL`` join folds two into one, of the same value, and a
    ``COLUMNS(...)`` -- which sqlglot leaves as one output, an expression --
    is no column it could take for another.

    Each CTE and query is judged once: a chain of CTEs, each reading the one
    before twice, is judged in steps rather than along every path through
    it. A CTE read while it is being judged reads itself (``RECURSIVE``) or
    the table of its name, and its star is not taken as known.
    """

    def __init__(
        self,
        ctes: Mapping[str, list[exp.Expr]],
        star_known: Callable[[exp.Table], bool | None],
        places: bool,
        dialect: str = "",
        star_columns: Callable[[exp.Table], tuple[str, ...] | None] | None = None,
    ) -> None:
        self._ctes = ctes
        self._star_known = star_known
        self._star_columns = star_columns or (lambda table: None)
        self._places = places
        self._dialect = dialect
        self._queries: dict[int, bool] = {}
        self._judged: dict[str, bool] = {}
        self._judging: set[str] = set()
        # What each query surely returns (_returned), and those being found.
        self._returned_by: dict[int, tuple[list[exp.Identifier], bool]] = {}
        self._returning: set[int] = set()

    def known(self, projection: exp.Expr, select: exp.Select) -> bool:
        """Whether *projection*, a star of *select*, is written out as returned."""
        from_ = _arg(select, "from")
        joins = list(select.args.get("joins") or [])
        relations = ([from_.this] if from_ is not None else []) + [
            join.this for join in joins
        ]
        if isinstance(projection, exp.Star) and not any(projection.args.values()):
            return (
                bool(relations)
                and all(
                    (
                        not self._places
                        or not (join.args.get("using") or join.args.get("method"))
                    )
                    and (join.kind or "").upper() not in ("SEMI", "ANTI")
                    for join in joins
                )
                and all(self._relation(r) for r in relations)
            )
        if (
            isinstance(projection, exp.Column)
            and isinstance(projection.this, exp.Star)
            and not any(projection.this.args.values())
            and projection.table
        ):
            named = [
                r
                for r in relations
                if (r.alias_or_name or "").lower() == projection.table.lower()
            ]
            return len(named) == 1 and self._relation(named[0])
        # COLUMNS(...); a star with EXCEPT or REPLACE, a pattern, APPLY.
        return not self._places and not holds_star(projection)

    def named(self, projection: exp.Expr, select: exp.Select) -> list[exp.Expr]:
        """Grouping keys for *projection*, a star of *select* not known.

        The columns it surely returns: all of each relation whose star is
        known (a :data:`_STAR_KEYS` key, written out once sqlglot has), and
        of each other those :meth:`_surely` finds -- ``item_id`` of ``SELECT
        item_id, * EXCLUDE (item_id) ...``. Of a star with ``EXCLUDE`` or
        ``EXCEPT``, ``REPLACE`` or ``RENAME``, those less what it leaves out
        or replaces (a renamed column groups as itself); of a pattern
        (``ILIKE``) or ``APPLY``, none. Not one a ``USING`` join folds
        into another, nor one of a relation a ``SEMI`` or ``ANTI`` join tests
        for, which DuckDB's ``*`` leaves out. A ``NATURAL`` join folds each
        name two relations have, and an equality across types (an integer
        and a float) may hold of two keys: there a column counts only where
        each other relation's columns are all known and none has its name.
        """
        from_ = _arg(select, "from")
        joins = list(select.args.get("joins") or [])
        relations = ([from_.this] if from_ is not None else []) + [
            join.this
            for join in joins
            if (join.kind or "").upper() not in ("SEMI", "ANTI")
        ]
        natural = any(
            (join.args.get("method") or "").upper() == "NATURAL" for join in joins
        )
        folded = {
            column.name.lower()
            for join in joins
            for column in join.args.get("using") or []
        }
        star = projection.this if isinstance(projection, exp.Column) else projection
        if not isinstance(star, exp.Star) or {
            key for key, value in star.args.items() if value
        } - {"except_", "replace", "rename"}:
            return []
        left_out = self._left_out(star)
        if left_out is None:
            return []
        replaced = {
            alias.alias.lower()
            for alias in star.args.get("replace") or []
            if isinstance(alias, exp.Alias)
        }
        modified = any(star.args.values())
        if isinstance(projection, exp.Star):
            pass
        elif isinstance(projection, exp.Column) and projection.table:
            relations = [
                r
                for r in relations
                if (r.alias_or_name or "").lower() == projection.table.lower()
            ]
            if len(relations) != 1:
                return []
            natural, folded = False, set()
        else:
            return []
        read = [(relation, *self._surely(relation)) for relation in relations]
        keys: list[exp.Expr] = []
        for relation, names, _ in read:
            alias = relation.args.get("alias")
            table = alias.this if isinstance(alias, exp.TableAlias) else relation.this
            if not isinstance(table, exp.Identifier):
                continue
            if natural:
                others = [other for other in read if other[0] is not relation]
                if not all(complete for _, _, complete in others):
                    continue
                left = folded | {
                    name.name.lower() for _, theirs, _ in others for name in theirs
                }
            elif not modified and self._relation(relation):
                every = exp.Column(this=exp.Star(), table=table.copy())
                keys.append(exp.Anonymous(this=_STAR_KEYS, expressions=[every]))
                continue
            else:
                left = folded
            keys += [
                exp.Column(this=name.copy(), table=table.copy())
                for name in names
                if name.name.lower() not in left | replaced and not left_out(name.name)
            ]
        return keys

    def _surely(self, relation: exp.Expr) -> tuple[list[exp.Identifier], bool]:
        """The columns a star over *relation* surely returns, and if all are.

        Of a table whose star is known, its columns, all of them; of a CTE or
        derived table, what its query surely returns (:meth:`_returned`);
        under a column alias list, the names it gives. None of a name that
        may be read as either of two CTEs.
        """
        listed = _listed(relation.args.get("alias"))
        if listed is not None:
            return listed, False
        if isinstance(relation, exp.Subquery):
            return self._returned(relation.this)
        if not (
            isinstance(relation, exp.Table)
            and isinstance(relation.this, exp.Identifier)
        ):
            return [], False
        if not relation.db:
            ctes = [
                body.parent
                for body in self._ctes.get(relation.name.lower()) or []
                if isinstance(body.parent, exp.CTE) and _sees(relation, body.parent)
            ]
            if len(ctes) > 1:
                return [], False
            if ctes:
                listed = _listed(ctes[0].args.get("alias"))
                if listed is not None:
                    return listed, False
                return self._returned(ctes[0].this)
        columns = self._star_columns(relation) if self._star_known(relation) else None
        if columns is None:
            return [], False
        return [exp.to_identifier(c, quoted=True) for c in columns], True

    def _returned(self, query: exp.Expr) -> tuple[list[exp.Identifier], bool]:
        """The outputs *query* surely returns, by name, and if those are all.

        Each it names -- an alias, a column -- and those its stars surely
        return (:meth:`_surely`): of a star with ``EXCLUDE`` or ``EXCEPT``,
        less those, with ``RENAME``, renamed, with ``REPLACE``, all (of
        other values). A union's, its first branch's. Not those of a pattern
        (``* ILIKE``, ``COLUMNS(...)``), of ``APPLY``, or of a relation a
        ``SEMI`` or ``ANTI`` join tests for, nor an expression's, which the
        database names: with any of those they are not all. Each query is
        read once.
        """
        key = id(query)
        if key in self._returned_by:
            return self._returned_by[key]
        if key in self._returning:
            return [], False
        self._returning.add(key)
        try:
            found = self._returns(query)
        finally:
            self._returning.discard(key)
        self._returned_by[key] = found
        return found

    def _returns(self, query: exp.Expr) -> tuple[list[exp.Identifier], bool]:
        outputs, complete = self.outputs(query)
        return [
            name if unique == name.name else exp.to_identifier(unique, quoted=True)
            for (name, _, _), unique in zip(outputs, self.output_names(outputs))
        ], complete

    def columns_of(
        self,
        relation: exp.Expr,
        all_columns: Callable[[exp.Table], tuple[str, ...] | None],
    ) -> tuple[list[exp.Identifier], bool]:
        """Every column a name of *relation* may read, and if those are all.

        Of a table, all its columns, a star's or not; of a CTE or derived
        table, what its query surely returns (:meth:`_surely`).
        """
        if (
            isinstance(relation, exp.Table)
            and not relation.db
            and any(
                isinstance(body.parent, exp.CTE) and _sees(relation, body.parent)
                for body in self._ctes.get(relation.name.lower()) or []
            )
        ):
            return self._surely(relation)
        if isinstance(relation, exp.Table) and isinstance(
            relation.this, exp.Identifier
        ):
            columns = all_columns(relation)
            if columns is None:
                return [], False
            return [exp.to_identifier(c, quoted=True) for c in columns], True
        return self._surely(relation)

    def outputs(self, query: exp.Expr) -> tuple[list[_Output], bool]:
        """What *query* surely returns, as it writes each, and if those are all.

        Each output's name as written; its value -- a star's column written
        as ``rel.col``, ``REPLACE``'s value, None for a column a ``USING`` or
        ``NATURAL`` join folds, whose value is no one relation's -- and the
        relation of a column, None for an alias. Under a ``USING`` or
        ``NATURAL`` join a ``*`` returns a folded column once, and where it
        folds any, which it folds is not certain: not all.
        """
        while isinstance(query, exp.Subquery):
            query = query.this
        if isinstance(query, exp.SetOperation):
            return self.outputs(query.left)
        if not isinstance(query, exp.Select):
            return [], False
        from_ = _arg(query, "from")
        joins = list(query.args.get("joins") or [])
        relations = ([from_.this] if from_ is not None else []) + [
            join.this
            for join in joins
            if (join.kind or "").upper() not in ("SEMI", "ANTI")
        ]
        fold = _exact if self._dialect == "clickhouse" else str.lower
        using = {
            fold(column.name)
            for join in joins
            for column in join.args.get("using") or []
        }
        natural = any(
            (join.args.get("method") or "").upper() == "NATURAL" for join in joins
        )
        outputs: list[_Output] = []
        complete = len(relations) == len(joins) + (from_ is not None)
        for output in query.selects:
            star = output.this if isinstance(output, exp.Column) else output
            if isinstance(star, exp.Star):
                read = relations
                if isinstance(output, exp.Column):
                    read = [
                        r
                        for r in relations
                        if (r.alias_or_name or "").lower() == output.table.lower()
                    ]
                left_out = self._left_out(star)
                if star.args.get("ilike") or len(read) < 1 or left_out is None:
                    complete = False
                    continue
                if isinstance(output, exp.Column) and len(read) != 1:
                    complete = False
                    continue
                renamed = {
                    alias.this.name.lower(): alias.args["alias"]
                    for alias in star.args.get("rename") or []
                    if isinstance(alias, exp.Alias)
                    and isinstance(alias.args.get("alias"), exp.Identifier)
                }
                replaced = {
                    alias.alias.lower(): alias.this
                    for alias in star.args.get("replace") or []
                    if isinstance(alias, exp.Alias)
                }
                folding = (
                    isinstance(output, exp.Star)
                    and len(read) > 1
                    and (bool(using) or natural)
                )
                seen: set[str] = set()
                for relation in read:
                    theirs, whole = self._surely(relation)
                    complete = complete and whole and not folding
                    alias = relation.args.get("alias")
                    table = (
                        alias.this
                        if isinstance(alias, exp.TableAlias)
                        else relation.this
                    )
                    for name in theirs:
                        if left_out(name.name):
                            continue
                        key = fold(name.name)
                        if folding and key in seen and (natural or key in using):
                            continue
                        seen.add(key)
                        value: exp.Expr | None = None
                        if folding or not isinstance(table, exp.Identifier):
                            value = None
                        elif name.name.lower() in replaced:
                            value = replaced[name.name.lower()].copy()
                        else:
                            value = exp.Column(this=name.copy(), table=table.copy())
                        outputs.append(
                            (
                                renamed.get(name.name.lower(), name).copy(),
                                value,
                                relation.alias_or_name,
                            )
                        )
            elif expands(output, self._dialect):
                complete = False
            elif isinstance(output, exp.Alias) and isinstance(
                output.args.get("alias"), exp.Identifier
            ):
                outputs.append((output.args["alias"].copy(), output, None))
            elif isinstance(output, exp.Column) and isinstance(
                output.this, exp.Identifier
            ):
                outputs.append((output.this.copy(), output, output.table))
            else:
                complete = False
        return outputs, complete

    def output_names(self, outputs: list[_Output]) -> list[str]:
        """The names a reader reads *outputs* under, in this dialect.

        In ClickHouse a column beside an alias of its name under its
        relation's (:func:`_columns_apart_from_aliases`); in DuckDB and
        ClickHouse a name repeated under another (:func:`_name_repeats_apart`).
        """
        names = [name.name for name, _, _ in outputs]
        if self._dialect == "clickhouse":
            aliases = {
                name
                for name, (_, _, relation) in zip(names, outputs)
                if relation is None
            }
            names = [
                f"{relation}.{name}" if relation and name in aliases else name
                for name, (_, _, relation) in zip(names, outputs)
            ]
        if self._dialect in _REPEATING:
            names = _apart(names, self._dialect)
        return names

    def _left_out(self, star: exp.Star) -> Callable[[str], bool] | None:
        """Whether *star*'s ``EXCEPT`` or ``EXCLUDE`` leaves a column out.

        In ClickHouse by its name, case and all, or by a pattern found
        anywhere in it, case and all too (``* EXCEPT ('^item_id$')``);
        elsewhere by its name, and where the dialect is not known by a string
        both ways. None where such a pattern is not read here
        (:func:`~src.group_grain.as_re2`): which it leaves is not known.
        """
        exact: set[str] = set()
        names: set[str] = set()
        patterns: list[re.Pattern[str]] = []
        for entry in star.args.get("except_") or []:
            literal = isinstance(entry, exp.Literal) and entry.is_string
            if literal and self._dialect != "duckdb":
                pattern = as_re2(entry.name)
                if pattern is None:
                    return None
                patterns.append(pattern)
            if self._dialect == "clickhouse":
                if not literal:
                    exact.add(entry.name)
            else:
                names.add(entry.name.lower())
        return lambda name: (
            name in exact
            or name.lower() in names
            or any(p.search(name) for p in patterns)
        )

    def _query(self, query: exp.Expr) -> bool:
        if id(query) not in self._queries:
            self._queries[id(query)] = self._judge(query)
        return self._queries[id(query)]

    def _judge(self, query: exp.Expr) -> bool:
        if isinstance(query, exp.Subquery):
            return self._query(query.this)
        if isinstance(query, exp.SetOperation):
            return self._query(query.left) and self._query(query.right)
        if not isinstance(query, exp.Select):
            return False
        return all(
            self.known(p, query) for p in query.selects if expands(p, self._dialect)
        )

    def _cte(self, name: str) -> bool:
        if name in self._judging:
            return False
        if name not in self._judged:
            self._judging.add(name)
            self._judged[name] = all(self._query(body) for body in self._ctes[name])
            self._judging.discard(name)
        return self._judged[name]

    def _relation(self, node: exp.Expr) -> bool:
        if isinstance(node, exp.Subquery):
            return self._query(node.this)
        if not isinstance(node, exp.Table) or not isinstance(node.this, exp.Identifier):
            return False
        name = node.name.lower()
        table = self._star_known(node)
        if not node.db and name in self._ctes:
            # Whichever CTE of the name it reads, or the table, if it is one.
            return table is not False and self._cte(name)
        return table is True


def _listed(alias: exp.Expr | None) -> list[exp.Identifier] | None:
    """The names *alias* gives a relation's columns (``AS x(a, b)``), or None."""
    if not isinstance(alias, exp.TableAlias) or not alias.args.get("columns"):
        return None
    return [
        c.copy() if isinstance(c, exp.Identifier) else exp.to_identifier(c.name)
        for c in alias.args["columns"]
    ]


def _sees(relation: exp.Expr, cte: exp.CTE) -> bool:
    """Whether *relation* may read *cte*.

    Only inside the query its WITH belongs to, and there not inside a CTE of
    that WITH declared before it, which sees only those before itself.
    """
    with_ = cte.parent
    if not isinstance(with_, exp.With) or with_.parent is None:
        return False
    node: exp.Expr | None = relation
    while node is not None and node is not with_.parent:
        if isinstance(node, exp.CTE) and node.parent is with_:
            order = [id(c) for c in with_.expressions]
            return order.index(id(node)) > order.index(id(cte))
        node = node.parent
    return node is not None


def _expand_ctes(tree: exp.Expr) -> None:
    """Every reference to a non-recursive CTE becomes a copy of its body.

    Scoped as SQL scopes the names: a WITH's CTEs are expanded in the order
    they are declared, each seeing only those before it -- in ``WITH x AS
    (SELECT total FROM orders), orders AS (...)``, ``x`` reads the table --
    and the query the WITH belongs to sees all of them, nested subqueries
    and nested WITHs included, an inner name hiding an outer one. A body is
    expanded before it is copied, so no copy is ever resolved again out of
    its place. A recursive WITH is left as it is, and its names hide outer
    ones of the same name.

    A reference with a column alias list (``FROM x AS y(t)``) renames the
    body's outputs, by position, to its columns.

    Raises:
        _Abandon: When the copies would make the query more than
            :data:`MAX_GROWTH` times larger (or :data:`MAX_NODES` nodes), or a
            column list cannot be put on the body.
    """
    size = _nodes(tree)
    budget = _Budget(min(MAX_GROWTH * size + 1_000, MAX_NODES) - size)
    _expand(tree, {}, budget)


class _Budget:
    """Nodes the copies of CTE bodies may still add."""

    def __init__(self, left: int) -> None:
        self.left = left
        self._sizes: dict[int, int] = {}

    def spend(self, body: exp.Expr) -> None:
        size = self._sizes.get(id(body))
        if size is None:
            size = self._sizes[id(body)] = _nodes(body)
        self.left -= size
        if self.left < 0:
            raise _Abandon("CTE expansion over budget")


def _nodes(node: exp.Expr) -> int:
    return sum(1 for _ in node.walk())


def _rename_outputs(query: exp.Expr, names: list[str]) -> None:
    """Give *query*'s first outputs *names*, as a column alias list does.

    A union's outputs are named by its first branch, so that is renamed.

    Raises:
        _Abandon: When the outputs cannot be named so: a star among them, or
            fewer outputs than names.
    """
    while isinstance(query, exp.Union):
        query = query.left
    if not isinstance(query, exp.Select):
        raise _Abandon("column list on a query that is no SELECT")
    selects = query.selects
    if len(names) > len(selects) or any(
        isinstance(p, exp.Star) or isinstance(p.this, exp.Star) for p in selects
    ):
        raise _Abandon("column list the outputs cannot take")
    query.set(
        "expressions",
        [
            (
                exp.alias_(p.this if isinstance(p, exp.Alias) else p, names[i])
                if i < len(names)
                else p
            )
            for i, p in enumerate(selects)
        ],
    )


def _expand(node: exp.Expr, env: dict[str, exp.Expr | None], budget: _Budget) -> None:
    """Expand the CTE references under *node*; *env* maps a name to its body.

    A name mapped to None is a recursive CTE's: in sight, never written in.
    """
    with_ = _arg(node, "with")
    if isinstance(with_, exp.With):
        env = dict(env)
        ctes = [c for c in with_.expressions if isinstance(c, exp.CTE)]
        if with_.args.get("recursive"):
            for cte in ctes:
                env[cte.alias_or_name.lower()] = None
            for cte in ctes:
                _expand(cte.this, env, budget)
        else:
            for cte in ctes:
                _expand(cte.this, env, budget)
                env[cte.alias_or_name.lower()] = cte.this
            with_.pop()
    if (
        isinstance(node, exp.Table)
        and node.name
        and not node.args.get("db")
        and not node.args.get("catalog")
    ):
        body = env.get(node.name.lower())
        if body is not None:
            budget.spend(body)
            copied = body.copy()
            alias = node.args.get("alias")
            columns = alias.columns if isinstance(alias, exp.TableAlias) else []
            if columns:
                _rename_outputs(copied, [c.name for c in columns])
            node.replace(
                exp.Subquery(
                    this=copied,
                    alias=exp.TableAlias(
                        this=exp.to_identifier(node.alias or node.name)
                    ),
                )
            )
        return
    for child in list(node.iter_expressions()):
        _expand(child, env, budget)


def _union_variants(
    tree: exp.Expr,
    depth: int = 0,
    kinds: Kinds | None = None,
    dialect: str = "",
) -> Iterator[exp.Expr]:
    """*tree* once per choice of a branch for each UNION ALL read as a relation.

    The outermost union first: its chosen branch takes its place, under the
    union's column names (its first branch's), and the unions that branch
    reads are chosen for in turn -- so a union that reads another through a
    CTE has both boundaries removed. Depth first and lazy, so a caller
    taking a few variants pays for a few. A query reading no union is
    yielded as it is. *depth* is how many unions were chosen for already: it
    names this one on the tables of its branch (:data:`BRANCH_OF`), since the
    rows of its other branches are beside that branch's, unseen: a branch
    fixed to one row does not fix the union to one.

    A union at the top of the query is read by nothing: each of its branches
    is a query of its own, judged as such. Nor is one that limits its rows
    (``LIMIT``, ``OFFSET``, ``FETCH``) replaced by a branch, which would drop
    the limit.

    A union returns one type per output, to which it casts every branch's:
    beside ``0::FLOAT``, two integer keys may be one value. So a column is
    written cast where another branch, read or not, may return another kind
    of value (:func:`_casts_columns`); *kinds* and *dialect* tell.
    """
    for index, subquery in enumerate(tree.find_all(exp.Subquery)):
        branches = _branches(subquery.this)
        if len(branches) < 2 or _limits(subquery):
            continue
        names = [projection.alias_or_name for projection in branches[0].selects]
        if any(len(branch.selects) != len(names) for branch in branches):
            continue
        cast = _casts_columns(tree, branches, kinds, dialect)
        every = branches
        # The rows of a branch no join can match are read by nothing.
        branches = [
            branch for branch in branches if not _is_unread(subquery, branch, names)
        ] or branches
        labels = _labels(branches, every)
        for branch in branches:
            variant = tree.copy()
            target = list(variant.find_all(exp.Subquery))[index]
            renamed = branch.copy()
            renamed.set(
                "expressions",
                [
                    exp.alias_(
                        (
                            exp.cast(p.unalias(), "double")
                            if at in cast
                            and isinstance(p.unalias().unnest(), exp.Column)
                            else p.unalias()
                        ),
                        name,
                    )
                    for at, (p, name) in enumerate(
                        zip(renamed.selects, names, strict=True)
                    )
                ],
            )
            for at in labels:
                label = renamed.expressions[at].unalias()
                label.meta[LABEL_OF] = label.meta.get(LABEL_OF, frozenset()) | {depth}
            marked = [
                *renamed.find_all(exp.Table),
                *(v for p in renamed.expressions for v in p.find_all(exp.Literal)),
            ]
            for node in marked if len(branches) > 1 else []:
                node.meta[BRANCH_OF] = node.meta.get(BRANCH_OF, frozenset()) | {depth}
            target.set("this", renamed)
            yield from _union_variants(variant, depth + 1, kinds, dialect)
        return
    yield tree


def _casts_columns(
    tree: exp.Expr, branches: list[exp.Select], kinds: Kinds | None, dialect: str
) -> set[int]:
    """The outputs for which a union of *branches* may cast a column's values.

    Those of which two branches may return another kind of value. A bare NULL
    takes any type; ``NULL::FLOAT`` has its own. Without *kinds*, none.
    """
    if kinds is None:
        return set()
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    return {
        at
        for at in range(len(branches[0].expressions))
        if (
            found := {
                _returned(branch.expressions[at], branch, kinds, ctes, dialect)
                for branch in branches
                if not isinstance(branch.expressions[at].unalias().unnest(), exp.Null)
            }
        )
        and not common_kind(found)
    }


def _returned(
    value: exp.Expr,
    select: exp.Select,
    kinds: Kinds,
    ctes: Collection[str],
    dialect: str,
) -> str:
    """What says the type of *value*, an output of *select*.

    Its kind, where known; else the column of the table it is, or its text:
    two outputs of one answer are of types a union casts between without
    making two values one.
    """
    value = value.unalias().unnest()
    if isinstance(value, exp.Cast):
        return _type_kind(value.to, dialect) or value.sql()
    if isinstance(value, exp.Neg):
        value = value.this.unnest()
    if isinstance(value, exp.Literal):
        return literal_kind(value, dialect) or value.sql()
    if not isinstance(value, exp.Column):
        return f"{value.sql()} of {select.sql()}"
    relation = next(
        (r for r in _relation_holders_read(select) if r.alias_or_name == value.table),
        None,
    )
    if isinstance(relation, exp.Table):
        kind = _kind_of(value, {value.table: relation}, kinds, ctes)
        path = ".".join(part.name for part in relation.parts)
        return kind or f"{value.name} of {path}".lower()
    inner = _branches(relation.this) if isinstance(relation, exp.Subquery) else []
    names = [p.alias_or_name for p in inner[0].expressions] if inner else []
    if names.count(value.name) == 1 and all(
        len(branch.expressions) == len(names) for branch in inner
    ):
        at = names.index(value.name)
        found = {
            _returned(branch.expressions[at], branch, kinds, ctes, dialect)
            for branch in inner
            if not isinstance(branch.expressions[at].unalias().unnest(), exp.Null)
        }
        if kind := common_kind(found):
            return kind
    return f"{value.sql()} of {select.sql()}"


def _type_kind(to: exp.Expr, dialect: str) -> str:
    """The kind of value a cast to *to* returns; "" where a union may merge it."""
    if not isinstance(to, exp.DataType):
        return ""
    types = exp.DataType.Type
    if to.this in (types.INT128, types.UINT128, types.INT256, types.UINT256):
        return ""
    if to.this in exp.DataType.INTEGER_TYPES:
        return "exact"
    if to.this == types.DECIMAL:
        digits = [size.name for size in to.expressions]
        if not all(size.isdigit() for size in digits):
            return ""
        if not digits:
            # DECIMAL alone is DuckDB's DECIMAL(18,3), PostgreSQL's any number.
            return decimal_kind(18, 3) if dialect == "duckdb" else "exact"
        return decimal_kind(int(digits[0]), int(digits[1]) if digits[1:] else 0)
    if to.this in (types.FLOAT, types.DOUBLE):
        return "approx"
    if to.this in exp.DataType.TEXT_TYPES:
        return "text"
    return "date" if to.this == types.DATE else ""


def _is_unread(subquery: exp.Subquery, branch: exp.Select, names: list[str]) -> bool:
    """Whether the rows of *branch* change nothing in the query reading *subquery*.

    It returns NULL where another branch returns the ``order_id`` the lines
    are joined by (``UNION ALL BY NAME`` fills it in), and NULL equals none.
    """
    for name, projection in zip(names, branch.expressions, strict=True):
        value = _uncast(projection.unalias())
        if isinstance(value, exp.Null) and _drops_null(subquery, name):
            return True
    return False


def _uncast(value: exp.Expr) -> exp.Expr:
    """*value* out of its casts and parentheses: NULL if and as it is."""
    value = value.unnest()
    while isinstance(value, exp.Cast) and not isinstance(value, exp.TryCast):
        value = value.this.unnest()
    return value


def _drops_null(relation: exp.Subquery, column: str) -> bool:
    """Whether the rows of *relation* with a NULL *column* change nothing.

    Its reader keeps none: ``WHERE`` or the ``ON`` of a join that keeps no
    unmatched row of it requires *column* to equal something. Or it passes
    *column* on to a reader that keeps none.
    """
    holder = relation.parent
    select = holder.parent if isinstance(holder, (exp.From, exp.Join)) else None
    alias = relation.args.get("alias")
    if not isinstance(select, exp.Select) or (alias and alias.args.get("columns")):
        return False
    name = relation.alias_or_name
    joins = select.args.get("joins") or []

    def requires(condition: exp.Expr | None) -> bool:
        for test in conjuncts(condition):
            if not isinstance(test, exp.EQ):
                continue
            sides = [_uncast(side) for side in (test.this, test.expression)]
            if all(isinstance(s, (exp.Column, exp.Literal)) for s in sides) and any(
                isinstance(s, exp.Column) and s.table == name and s.name == column
                for s in sides
            ):
                return True
        return False

    if isinstance(holder, exp.Join):
        # Joined by it, such a row matches none before it.
        if (holder.side or "").upper() in ("", "LEFT") and requires(
            holder.args.get("on")
        ):
            return True
        if not _plain_pairing(holder):
            return False  # it may be the one row matched, in another's place
    if any((join.args.get("method") or "").upper() == "POSITIONAL" for join in joins):
        return False
    where = _arg(select, "where")
    if requires(where.this if where is not None else None):
        return True
    behind = isinstance(holder, exp.From)
    for join in joins:
        if join is holder:
            behind = True
        elif (
            behind
            and (join.side or "").upper() in ("", "RIGHT")
            and (join.kind or "").upper() != "ANTI"
            and requires(join.args.get("on"))
        ):
            return True
    if not keeps_rows(select) or not isinstance(select.parent, exp.Subquery):
        return False
    return any(
        isinstance(value := projection.unalias().unnest(), exp.Column)
        and value.table == name
        and value.name == column
        and _drops_null(select.parent, projection.alias_or_name)
        for projection in select.expressions
    )


def _plain_pairing(join: exp.Join) -> bool:
    """Whether *join* pairs a row with every row it matches, inner or outer."""
    return not join.args.get("method") and (join.kind or "").upper() in (
        "",
        "INNER",
        "CROSS",
        "OUTER",
    )


def _labels(branches: list[exp.Select], every: list[exp.Select]) -> list[int]:
    """The outputs in which every one of *branches* returns another constant.

    ``'web' AS source`` and ``'store'``. All texts, compared as the loosest
    collation would -- case and padding aside, and ASCII only -- or all
    whole numbers short enough for any type to hold exactly: any other may be
    equal where the database compares them. The union's other branches, of
    *every* one, return a constant of that type there too, or a bare NULL:
    beside a number, a database may make ``'01'`` and ``'1'`` numbers.
    """
    found = []
    for at in range(len(branches[0].expressions)):
        values = [branch.expressions[at].unalias() for branch in branches]
        if not all(isinstance(value, exp.Literal) for value in values):
            continue
        texts = {value.is_string for value in values}
        names = {value.name.strip().lower() for value in values}
        if len(texts) != 1 or len(names) != len(values):
            continue
        beside = [branch.expressions[at].unalias().unnest() for branch in every]
        if not all(
            isinstance(value, exp.Null)
            or (isinstance(value, exp.Literal) and value.is_string in texts)
            for value in beside
        ):
            continue
        if all(
            name.isascii()
            and (
                True in texts
                or (name.isdigit() and len(name) < 8 and name == str(int(name)))
            )
            for name in names
        ):
            found.append(at)
    return found


def _limits(node: exp.Expr) -> bool:
    """Whether *node* caps or skips rows: ``LIMIT``, ``OFFSET``, ``FETCH``."""
    return any(node.args.get(arg) for arg in ("limit", "offset", "fetch"))


def _branches(query: exp.Expr) -> list[exp.Select]:
    """The SELECTs of a UNION ALL chain; empty if anything else is in it.

    Empty too when a union in the chain limits its rows: no branch alone
    stands for what reaches its reader then. A branch in parentheses is what
    they hold.
    """
    while isinstance(query, exp.Subquery) and not any(
        value for name, value in query.args.items() if name != "this"
    ):
        query = query.this
    if isinstance(query, exp.Union) and not query.args.get("distinct"):
        if _limits(query):
            return []
        left, right = _branches(query.left), _branches(query.right)
        return [*left, *right] if left and right else []
    return [query] if isinstance(query, exp.Select) else []


def _generates_rows(query: exp.Select) -> bool:
    """Whether an output of *query* turns each of its rows into several.

    ``SELECT order_id, UNNEST([1, 2]) AS tag`` returns every row twice. The
    forms that return it once are written out before this is asked
    (:func:`_spread`), so any generator left counts.
    """
    return any(
        node.find_ancestor(exp.Select) is query
        for projection in query.expressions
        for node in projection.find_all(*ROW_GENERATORS)
    )


def _is_mark(join: exp.Join) -> bool:
    """Whether *join* is the UNNEST :func:`_mark_repeats` adds."""
    return isinstance(join.this, exp.Unnest) and _is_repeats(join.this)


def _is_repeats(rows: exp.Unnest) -> bool:
    """Whether *rows* is that UNNEST, also as sqlglot renames a second one."""
    return rows.alias_or_name.startswith(REPEATS)


def keeps_rows(query: exp.Expr, generating: bool = False) -> bool:
    """Whether *query* passes on every row its joins produce, once each.

    Its own aggregates and windows decide, not a subquery's: ``WHERE
    added_at >= (SELECT MAX(added_at) ...)`` filters rows and merges none.
    An output that generates rows (:func:`_generates_rows`) repeats them,
    unless *generating* lets it.
    """
    if not isinstance(query, exp.Select):
        return False
    if not generating and _generates_rows(query):
        return False
    return not (
        query.args.get("group")
        or query.args.get("distinct")
        or query.args.get("limit")
        or query.args.get("having")
        or query.args.get("qualify")
        or any(
            node.find_ancestor(exp.Select) is query
            for node in query.find_all(exp.AggFunc, exp.Window)
        )
    )


def _filtered_table(
    query: exp.Expr, dialect: str = ""
) -> tuple[exp.Table, exp.Expr | None, dict[str, exp.Expr | None], bool] | None:
    """The table *query* reads and the filter it applies, if that is all it does.

    A SELECT of one table that keeps its rows (:func:`keeps_rows`), narrowed
    at most by ``WHERE`` and by SEMI and ANTI joins, which only test for rows
    elsewhere -- they are left out, a filter being no fan-out. Its outputs
    may rename the table's columns or compute from them. None for anything
    else.

    ClickHouse's SEMI and ANTI joins show the tested relation's columns after
    them (:func:`only_tests`). There what may read one -- a column qualified
    otherwise, or not at all, which qualify leaves so when the table has no
    column of that name -- is no column of the table: such an output stands
    for nothing the reader may read, and such a conjunct of WHERE is left
    out of the filter, which only narrows what proves rows kept once. A
    star or ``COLUMNS(...)`` there, which may stand for any of its columns,
    makes it None.

    Returns:
        The table, the filter, what each output that is not a column of its
        own name stands for (an expression over the table's columns, or None
        for one the reader may not read), and whether an output generates
        rows (:func:`_generates_rows`), so that each of the table's rows
        comes several times. Of two outputs of one name the first keeps it,
        as DuckDB names the second ``amount_1``; after a star, which may
        hold a column of that name, none is read.
    """
    if not isinstance(query, exp.Select) or not keeps_rows(query, generating=True):
        return None
    if _arg(query, "with") is not None:
        return None
    from_ = _arg(query, "from")
    table = from_.this if from_ is not None else None
    if not isinstance(table, exp.Table) or not table.name:
        return None
    marked = shown = False
    for join in query.args.get("joins") or []:
        if _is_mark(join):
            # A relation it reads, written in, repeats the table's rows.
            marked = True
            continue
        if (
            (join.args.get("kind") or "").upper() not in ("SEMI", "ANTI")
            or (join.side or "").upper() not in ("", "LEFT")
            or join.args.get("method")
        ):
            return None
        shown = shown or not only_tests(join, dialect)
    name = table.alias_or_name.lower()
    where = query.args.get("where")
    condition = where.this if where is not None else None
    if shown and condition is not None:
        conjuncts = (
            list(condition.flatten()) if isinstance(condition, exp.And) else [condition]
        )
        kept = [c for c in conjuncts if not _may_read_another(c, query, name)]
        condition = exp.and_(*kept) if kept else None
    outputs: dict[str, exp.Expr | None] = {}
    seen: set[str] = set()
    starred = False
    for projection in query.expressions:
        value = projection.this if isinstance(projection, exp.Alias) else projection
        if shown and any(
            isinstance(node, exp.Columns) or not isinstance(node.parent, exp.Column)
            for node in value.find_all(exp.Star, exp.Columns)
            if node.find_ancestor(exp.Select) is query
        ):
            return None
        # Every column it reads is the table's: a SEMI or ANTI join shows
        # none of its own -- but ClickHouse's.
        unread = shown and _may_read_another(value, query, name)
        if not unread and any(
            column.table.lower() not in ("", name)
            for column in value.find_all(exp.Column)
            if column.find_ancestor(exp.Select) is query
        ):
            return None
        if isinstance(value, exp.Star) or (
            isinstance(value, exp.Column) and isinstance(value.this, exp.Star)
        ):
            starred = True
            continue
        generator = next(value.find_all(*ROW_GENERATORS), None)
        output = projection.alias_or_name.lower() if projection.alias else ""
        if generator is not None and not output:
            # Unnamed, its output is read under no name of the table's.
            continue
        output = output or projection.alias_or_name.lower()
        if not output:
            return None
        if output in seen:
            continue
        seen.add(output)
        if unread:
            # After a star too: the table may have no column of its name.
            outputs[output] = None
            continue
        if starred or (isinstance(value, exp.Column) and value.name.lower() == output):
            continue
        # A generator's output too stands for the generator: read under its
        # name, a column of the table (UNNEST(x) AS item_id) would be a key.
        outputs[output] = value
    return table, condition, outputs, marked or _generates_rows(query)


def _may_read_another(node: exp.Expr, query: exp.Select, name: str) -> bool:
    """Whether a column *node* reads in *query* may be another relation's.

    Qualified by another name or by none: beside a relation ClickHouse's
    SEMI join shows (:func:`_filtered_table`), its columns too.
    """
    return any(
        column.table.lower() != name
        for column in node.find_all(exp.Column)
        if column.find_ancestor(exp.Select) is query
    )


def _relation_names(
    select: exp.Select, at: exp.Expr | None = None, dialect: str = ""
) -> set[str]:
    """The names *select*'s relations go by where *at* stands, lower-cased.

    In a join's ``ON``, ``FROM`` and the joins up to that one; inside a
    joined relation itself -- a LATERAL subquery or an UNNEST, which may
    read the relations before it -- ``FROM`` and the joins before it, not
    the relation being defined nor any after it; inside the ``FROM``
    relation, none; anywhere else, all of them. A relation a SEMI or ANTI
    join tests for is seen in that join's ``ON`` only: DuckDB reads
    ``r.user_id`` in the ``WHERE`` after ``SEMI JOIN orders r`` as an
    enclosing query's ``r`` -- ClickHouse as the join's (:func:`only_tests`).
    With *at* None, every relation *select* declares.
    """
    joins = select.args.get("joins") or []
    from_ = _arg(select, "from")
    nodes = [from_.this] if from_ is not None else []
    if at is None:
        nodes += [join.this for join in joins]
        return {node.alias_or_name.lower() for node in nodes if node.alias_or_name}
    position = None
    inside = None
    child, parent = at, at.parent
    while parent is not None and parent is not select:
        if isinstance(parent, exp.Join):
            index = next((i for i, j in enumerate(joins) if j is parent), None)
            if index is not None and child is parent.args.get("on"):
                position = index
            elif index is not None and child is parent.this:
                inside = index
        elif parent is from_ and from_ is not None and child is from_.this:
            return set()
        child, parent = parent, parent.parent
    if inside is not None:
        last, position = inside - 1, inside
    else:
        last = len(joins) - 1 if position is None else position
    for index, join in enumerate(joins[: last + 1]):
        if only_tests(join, dialect) and (position is None or index < position):
            continue
        nodes.append(join.this)
    return {node.alias_or_name.lower() for node in nodes if node.alias_or_name}


def _call(relation: exp.Expr, name: str) -> None:
    """Give *relation* the alias *name*, keeping a column alias list it has."""
    alias = relation.args.get("alias")
    if isinstance(alias, exp.TableAlias):
        alias.set("this", exp.to_identifier(name))
    else:
        relation.set("alias", exp.TableAlias(this=exp.to_identifier(name)))


def _free_alias(node: exp.Expr, target: str, dialect: str = "") -> None:
    """Rename, in *node*, every subquery relation called *target*.

    The relation's columns, once called *target* where the filter goes,
    must not be read from a subquery's own relation of that name: ``(SELECT
    MAX(i.id) FROM order_items i WHERE i.product_id = z.product_id)`` keeps
    its ``i`` as ``i_1``, with every column it binds.
    """
    taken = {identifier.name.lower() for identifier in node.find_all(exp.Identifier)}
    for scope in list(node.find_all(exp.Select)):
        if target not in _relation_names(scope, dialect=dialect):
            continue
        number = 1
        while f"{target}_{number}" in taken:
            number += 1
        fresh = f"{target}_{number}"
        taken.add(fresh)
        for column in list(scope.find_all(exp.Column)):
            if column.table.lower() != target:
                continue
            owner = column.find_ancestor(exp.Select)
            while owner is not None and target not in _relation_names(
                owner, column, dialect
            ):
                owner = owner.find_ancestor(exp.Select)
            if owner is scope:
                column.set("table", exp.to_identifier(fresh))
        from_ = _arg(scope, "from")
        relations = [from_.this] if from_ is not None else []
        relations += [join.this for join in scope.args.get("joins") or []]
        for relation in relations:
            if (relation.alias_or_name or "").lower() == target:
                _call(relation, fresh)


def _requalified(
    node: exp.Expr, inner: str, alias: str, dialect: str = ""
) -> exp.Expr | None:
    """A copy of *node* that reads the relation's table as *alias*, or None.

    A column of *inner* is the table's wherever no SELECT between it and
    *node* shows it a relation of that name (:func:`_relation_names`) -- a
    subquery's correlated
    ``o.user_id`` too, which, left as it was, would read whatever the reader
    calls ``o``. Unqualified at the top it is the table's as well, a SEMI or
    ANTI join showing no columns of its own; in a subquery, the subquery's.
    None when the copy could not say the same: a column that reads another
    relation of the body, or one a subquery would read from a relation of
    its own called *alias*.
    """
    node = node.copy()
    target = alias.lower()
    _free_alias(node, target, dialect)
    for column in list(node.find_all(exp.Column)):
        scopes = []
        scope = column.find_ancestor(exp.Select)
        while scope is not None:
            scopes.append(_relation_names(scope, column, dialect))
            scope = scope.find_ancestor(exp.Select)
        qualifier = column.table.lower()
        if not qualifier:
            if scopes:
                continue
        elif qualifier != inner:
            if any(qualifier in names for names in scopes):
                continue
            return None
        elif any(inner in names for names in scopes):
            continue
        if any(target in names for names in scopes):
            return None
        column.set("table", exp.to_identifier(alias))
    return node


def _write_in(
    select: exp.Select, node: exp.Expr, dialect: str = ""
) -> tuple[exp.Table, exp.Expr | None, bool] | None:
    """*node*, a relation that only filters a table, as that table.

    The table under the relation's name, and its filter over it -- none for
    a relation that repeats the table's rows, which no filter makes one per
    key. The
    SELECT's references to an output that renames or computes are written
    as what it stands for: ``x.amt`` as ``x.amount``, and a column list on
    the relation names its outputs by position. A column list on the table
    (``order_items AS t(real_id, amount)``) stays with it. None, and nothing
    changed, when *node* does more than filter a table, or when its filter
    or outputs cannot be read in the SELECT (:func:`_requalified`).
    """
    if not isinstance(node, exp.Subquery) or not node.alias:
        return None
    body = node.this
    listed = node.args["alias"].columns
    if listed:
        # The relation's column list names its outputs by position.
        body = body.copy()
        try:
            _rename_outputs(body, [column.name for column in listed])
        except _Abandon:
            return None
    found = _filtered_table(body, dialect)
    if found is None:
        return None
    table, condition, outputs, repeats = found
    if repeats:
        # Each of the table's rows comes several times: a filter fixing one
        # per key would prove what is not so, and left out it narrows
        # nothing the verdict needs.
        condition = None
    alias = node.alias
    inner = table.alias_or_name.lower()
    stands: dict[str, exp.Expr] = {}
    for name, value in outputs.items():
        if value is None:
            if any(
                column.table.lower() == alias.lower()
                and column.name.lower() == name
                and _reads_relation(column, select, alias.lower(), dialect)
                for column in select.find_all(exp.Column)
            ):
                # It reads what is no column of the table.
                return None
            continue
        read = _requalified(value, inner, alias, dialect)
        if read is None:
            return None
        stands[name] = read
    filter_ = None
    if condition is not None:
        filter_ = _requalified(condition, inner, alias, dialect)
        if filter_ is None:
            return None
    for column in list(select.find_all(exp.Column)):
        if (
            column.table.lower() == alias.lower()
            and column.name.lower() in stands
            and column.find_ancestor(exp.Select) is select
        ):
            value = stands[column.name.lower()].copy()
            column.replace(value if isinstance(value, exp.Column) else exp.paren(value))
    # The table's own column list, if it has one, still names its columns.
    written = table.copy()
    _call(written, alias)
    return written, filter_, repeats


def _reads_relation(
    column: exp.Column, select: exp.Select, name: str, dialect: str = ""
) -> bool:
    """Whether *column*, qualified by *name*, reads *select*'s relation of it.

    Not when a SELECT between them has a relation of that name of its own
    where the column stands (:func:`_relation_names`): ``WHERE o.id IN
    (SELECT i.id FROM orders i ...)`` reads the subquery's ``i``.
    """
    scope = column.find_ancestor(exp.Select)
    while scope is not None and scope is not select:
        if name in _relation_names(scope, column, dialect):
            return False
        scope = scope.find_ancestor(exp.Select)
    return scope is select


def _mark_repeats(select: exp.Select, repeated: bool) -> None:
    """Join *select* to an UNNEST of two rows, if a relation repeated rows.

    Written in as its table, a relation that repeats the table's rows would
    look like the table, and a key compared in the reader (``ON ... AND
    i.item_id = 1``) like one row per key. Beside an UNNEST the SELECT
    proves no table kept once; the relationships still judge the joins.
    """
    if not repeated or any(_is_mark(j) for j in select.args.get("joins") or []):
        return
    rows = exp.Unnest(
        expressions=[
            exp.Array(expressions=[exp.Literal.number(1), exp.Literal.number(2)])
        ],
        alias=exp.TableAlias(this=exp.to_identifier(REPEATS)),
    )
    select.append("joins", exp.Join(this=rows, kind="CROSS"))


def marks_repeats(tree: exp.Expr) -> bool:
    """Whether a rewrite marked a relation of *tree* as repeating rows."""
    return any(_is_repeats(node) for node in tree.find_all(exp.Unnest))


def _generators_joined(tree: exp.Expr, dialect: str = "") -> None:
    """Write the row generators of a relation that joins tables as a join.

    ``SELECT i.order_id, UNNEST([1, 2]) AS n FROM order_items i JOIN orders
    m ...`` is no filter of one table (:func:`_filtered_table`), and sqlglot
    writes in no relation whose output generates rows. Its rows are those of
    its joins, each several times, as beside an UNNEST of two rows
    (:func:`_mark_repeats`): so joined, it is written in like any relation
    of joins. In its output an array of the columns it reads stands for the
    generator: made of what it was, and no key. (Not a function of them:
    sqlglot takes one it does not know for a generator itself.)
    """
    for subquery in tree.find_all(exp.Subquery):
        query = subquery.this
        if (
            not isinstance(subquery.parent, (exp.From, exp.Join))
            or not isinstance(query, exp.Select)
            or not query.args.get("joins")
            or not keeps_rows(query, generating=True)
            or not _generates_rows(query)
            or _filtered_table(query, dialect) is not None
        ):
            continue
        _write_made_of(query)
        _mark_repeats(query, True)


def _write_made_of(query: exp.Select) -> None:
    """Write each generator in an output as an array of the columns it reads."""
    for projection in query.expressions:
        for node in list(projection.find_all(*ROW_GENERATORS)):
            if node.find_ancestor(exp.Select) is not query:
                continue
            made_of = exp.Array(
                expressions=[c.copy() for c in _own_columns(node, query)]
            )
            if node is projection:
                # Unnamed, it is read under no name a rewrite knows.
                node.replace(exp.alias_(made_of, GENERATED))
            else:
                node.replace(made_of)


def _constants_ungrouped(tree: exp.Expr) -> None:
    """Group no SELECT by a constant a relation it reads returns.

    ``SELECT SUM(o.total) ... JOIN (SELECT order_id, 3 AS item_id ...) i ...
    GROUP BY i.item_id`` makes one group of every row, as without the key.
    sqlglot writes no such relation in: the key would become ``3``, a
    position. So a key or an ``ORDER BY`` that is such an output becomes the
    constant cast, which is none, and a ``GROUP BY ALL`` with no other key
    is written with those.
    """
    for select in tree.find_all(exp.Select):
        group = select.args.get("group")
        order = select.args.get("order")
        read = [n for clause in (group, order) if clause for n in _columns_in(clause)]
        for column in read:
            constant = _constant(column, select)
            if constant is not None:
                column.replace(exp.cast(constant.copy(), "text"))
        if group is None or not group.args.get("all") or group.expressions:
            continue
        keys = [
            projection
            for projection in select.expressions
            if projection.find(exp.AggFunc) is None
        ]
        if not keys:
            group.pop()  # One group of every row.
            continue
        constants = [_constant_key(key.unalias(), select) for key in keys]
        if all(constant is not None for constant in constants):
            group.set("all", None)
            group.set(
                "expressions",
                [c for c in constants if c is not None],
            )


def _constant_key(key: exp.Expr, select: exp.Select) -> exp.Expr | None:
    """*key* of *select* as a constant no position is read from, if it is one.

    An expression of constants is one too, here or in a relation read:
    ``CAST(i.source AS INTEGER)``.
    """
    constant = _constant(key, select)
    if constant is not None:
        return exp.cast(constant.copy(), "text")
    if isinstance(key, exp.Column):
        found = _output_read(key, select)
        return _constant_key(*found) if found is not None else None
    if isinstance(key, exp.Literal) or key.find(
        exp.Query, exp.Star, exp.AggFunc, exp.Window, *ROW_GENERATORS
    ):
        return None
    written = key.copy()
    for column, copied in zip(
        list(key.find_all(exp.Column)), list(written.find_all(exp.Column)), strict=True
    ):
        # A literal as it is: cast to text, a number is no number.
        value = _constant(column, select) or _constant_key(column, select)
        if value is None:
            return None
        copied.replace(exp.paren(value.copy()))
    return written


def _output_read(
    column: exp.Column, select: exp.Select
) -> tuple[exp.Expr, exp.Select] | None:
    """The output *column* of *select* reads, and the relation's SELECT it is of."""
    for relation in _relation_holders_read(select):
        if column.table and relation.alias_or_name == column.table:
            query = relation.this if isinstance(relation, exp.Subquery) else None
            if not isinstance(query, exp.Select):
                return None
            for projection in query.expressions:
                if projection.alias_or_name == column.name:
                    return projection.unalias(), query
            return None
    return None


def _columns_in(clause: exp.Expr) -> list[exp.Column]:
    select = clause.find_ancestor(exp.Select)
    return [
        column
        for column in clause.find_all(exp.Column)
        if column.find_ancestor(exp.Select) is select
    ]


def _constant(value: exp.Expr, select: exp.Select) -> exp.Expr | None:
    """The literal *value* is in *select*, through the relations it reads."""
    while isinstance(value, exp.Column):
        found = _output_read(value, select)
        if found is None:
            return None
        value, select = found
    return value if isinstance(value, exp.Literal) or value.is_number else None


def _own_columns(node: exp.Expr, query: exp.Select) -> list[exp.Column]:
    """The columns *node* reads in *query* itself, not in a subquery."""
    return [
        column
        for column in node.find_all(exp.Column)
        if column.find_ancestor(exp.Select) is query
    ]


def _repeats(node: exp.Expr, dialect: str = "") -> bool:
    """Whether *node* is a relation of one table that repeats its rows.

    sqlglot would write it in across an inner join, or from ``FROM``, and
    drop an unused output that generates rows -- and with it the repeats.
    """
    if not isinstance(node, exp.Subquery):
        return False
    found = _filtered_table(node.this, dialect)
    return found is not None and found[3]


def _plain(join: exp.Join) -> bool:
    """Whether *join* is an inner or cross join by its condition alone."""
    return (
        not join.side
        and (join.kind or "").upper() in ("", "INNER", "CROSS")
        and not join.args.get("method")
        and _PAIRING not in join.meta
    )


def _copies_in_place(select: exp.Select, dialect: str = "") -> None:
    """Write a relation that only filters one table in where it stands.

    sqlglot writes a relation in from ``FROM`` alone, and not across an
    outer join, and :func:`_derived_to_from` moves one to ``FROM`` only
    across inner joins, whose order does not matter. An outer, ASOF, SEMI or
    ANTI join means what it does by its place and its method, so a relation
    joined that way stayed -- and the rows it repeats went unjudged. One
    that only filters a table (:func:`_filtered_table`) is that table under
    the relation's name: the table takes its place, in the same join, and
    the filter goes to that join's ``ON``, which narrows the relation's side
    alone as the relation did -- to ``WHERE`` for the side a RIGHT join
    keeps. In ``FROM``, before such a join, it goes to ``WHERE``, or to the
    first join's ``ON`` when that join may fill it with NULLs (RIGHT,
    FULL). A join by USING or NATURAL stays as written, naming columns by
    the relation's outputs. A relation that repeats its table's rows by an
    output (:func:`_generates_rows`) is written in this way across any join,
    an inner one too, without its filter, and the SELECT is marked as
    repeating rows (:func:`_mark_repeats`).
    """
    joins = select.args.get("joins") or []
    if any(
        join.args.get("using") or join.args.get("method") == "NATURAL" for join in joins
    ):
        return
    outer = not all(_plain(join) for join in joins)
    repeated = False
    for join in joins:
        if _plain(join) and not _repeats(join.this, dialect):
            continue
        found = _write_in(select, join.this, dialect)
        if found is None:
            continue
        written, filter_, repeats = found
        repeated = repeated or repeats
        join.set("this", written)
        if filter_ is None:
            continue
        if (join.side or "").upper() == "RIGHT":
            select.where(filter_, copy=False)
        else:
            on = join.args.get("on")
            join.set("on", exp.and_(on, filter_) if on is not None else filter_)
    from_ = _arg(select, "from")
    found = (
        _write_in(select, from_.this, dialect)
        if from_ is not None and (outer or _repeats(from_.this, dialect))
        else None
    )
    if found is None:
        _mark_repeats(select, repeated)
        return
    written, filter_, repeats = found
    _mark_repeats(select, repeated or repeats)
    assert from_ is not None
    from_.set("this", written)
    if filter_ is None:
        return
    first = joins[0] if joins else None
    if first is not None and (first.side or "").upper() in ("RIGHT", "FULL"):
        on = first.args.get("on")
        first.set("on", exp.and_(on, filter_) if on is not None else filter_)
    else:
        select.where(filter_, copy=False)


def _derived_to_from(select: exp.Select) -> None:
    """Move a derived table joined by an inner join to ``FROM``.

    sqlglot writes a derived table into its reader from ``FROM`` alone. The
    order of inner and cross joins does not matter: the first derived table
    so joined that keeps its rows becomes the ``FROM``, and the other
    relations follow in their order. Each condition of those joins goes to
    the ``ON`` of the first of them after which every relation it reads is
    there -- kept in an ``ON``, since which columns a join compares is what
    says which relationship it uses.

    A ``LEFT``, ``ASOF``, ``SEMI`` or ``ANTI`` join among them stays as it
    is: it adds to each row before it, or drops it, by relations that still
    come before it. A condition that is complete only there goes to
    ``WHERE``, never to its ``ON``.

    Nothing happens when ``FROM`` already holds one, beside a ``RIGHT`` or
    ``FULL`` join, or when a condition reads something other than the
    relations of *select* by their names.
    """
    joins = select.args.get("joins") or []
    from_ = _arg(select, "from")
    if not joins or from_ is None:
        return
    if isinstance(from_.this, exp.Subquery) and keeps_rows(from_.this.this):
        return
    if any(
        (j.side or "").upper() not in ("", "LEFT") or j.args.get("using")
        # NATURAL joins by columns it does not name.
        or j.args.get("method")
        for j in joins
    ):
        return
    position = next(
        (
            i + 1
            for i, j in enumerate(joins)
            if _plain(j)
            and isinstance(j.this, exp.Subquery)
            and keeps_rows(j.this.this)
        ),
        None,
    )
    if position is None:
        return
    relations = [from_.this, *(j.this for j in joins)]
    names = [r.alias_or_name.lower() for r in relations]
    if not all(names) or len(set(names)) != len(names):
        return
    stated: list[exp.Expr] = []
    for join in joins:
        on = join.args.get("on")
        if on is not None and _plain(join):
            on = on.unnest()
            stated += list(on.flatten()) if isinstance(on, exp.And) else [on]
    reads: list[set[str]] = []
    for conjunct in stated:
        # Of a query in it, what it reads from outside.
        read = {column.table.lower() for column in columns_read(conjunct)}
        if not read <= set(names):
            return
        reads.append(read)
    order = [position, *(i for i in range(len(relations)) if i != position)]
    there = {names[position]}
    pending = list(range(len(stated)))
    rejoined = []
    after: list[exp.Expr] = []
    for i in order[1:]:
        there.add(names[i])
        mine = [k for k in pending if reads[k] <= there]
        pending = [k for k in pending if k not in mine]
        own = [stated[k].copy() for k in mine]
        if i and not _plain(joins[i - 1]):
            rejoined.append(joins[i - 1].copy())
            after += own
            continue
        join = exp.Join(this=relations[i].copy())
        if own:
            join.set("on", exp.and_(*own))
        rejoined.append(join)
    select.set(_key(select, "from"), exp.From(this=relations[position].copy()))
    select.set("joins", rejoined)
    if after:
        select.where(*after, copy=False)
