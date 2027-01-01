# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""How many rows of a relation meet one row of what it is joined to.

A CTE or derived table that groups, de-duplicates, numbers or limits its rows
is not written into its reader (:mod:`src.derived_inlining`): the rewrite
would undo the pre-aggregation that makes the join safe. But only some are::

    FROM orders o JOIN (SELECT order_id, SUM(qty) ... GROUP BY order_id) i
    FROM orders o JOIN (SELECT order_id, product_id ... GROUP BY 1, 2) i

joined by ``order_id``, the first has one row per order, the second one per
product of it. :func:`missing` tells them apart: the columns the join fixes,
and what follows from them by the keys of the tables read, have to fix the
relation's grouping keys, its outputs if it is DISTINCT, or a whole row of
every table it reads if it merges none.

Where that is not so, :func:`loosen` writes the relation as one that keeps
its rows, for the rewrite to write in and the fan-trap rules to judge by the
tables' relationships. A ``LIMIT`` takes rows away as a WHERE does, and
promises nothing about the rest.

What cannot be read here (None) is not judged: that is no evidence of a
fan-out.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from math import ceil, floor
from typing import Any

from sqlglot import exp
from sqlglot.errors import ParseError

from .constant_values import (
    UNKNOWN,
    is_volatile,
    kind_of,
    limited_by,
    list_size,
    row_limit,
    value_of,
)
from .group_grain import ONE_READ, ROW_GENERATORS
from .null_logic import opened, quantifier_of, stating
from .relation_uses import is_distinct, settling

#: A column of a relation in a SELECT: (its alias, the column), lower-cased.
Ref = tuple[str, str]


@dataclass(frozen=True)
class TableKeys:
    """What the schema says of a table's rows."""

    #: Each set of columns no two rows share: its primary key, and columns a
    #: foreign key refers to.
    unique: tuple[frozenset[str], ...]
    #: Columns that name a thing: of its primary key, or of a foreign key.
    naming: frozenset[str]
    #: The kind of value each column holds, as :mod:`src.group_grain` names
    #: them, but "float" or "double" for an "approx" of known width; "" or
    #: none where that is not known.
    kinds: Mapping[str, str] = field(default_factory=dict)
    #: Columns of integers of 32 bits at most.
    small: frozenset[str] = frozenset()
    #: The type of each integer column, where the database's own is known.
    types: Mapping[str, exp.DType] = field(default_factory=dict)
    #: Columns that are never NULL.
    present: frozenset[str] = frozenset()


#: The keys of the table a reference reads; None for no table of the schema.
KeysOf = Callable[[exp.Table], TableKeys | None]


@dataclass
class Missing:
    """What the join leaves open: the relation may have a row for each value."""

    columns: set[str] = field(default_factory=set)
    #: Whether a column of these names a thing, or rows are plainly several.
    #: An attribute (``customer_name`` beside ``customer_id``) may well have
    #: one value only, though no key says so.
    certain: bool = False
    #: The table whose own rows it repeats (:func:`doubled`).
    doubled: str = ""

    #: Those that only may be, for one aggregate beside others that are sure.
    unsure: set[str] = field(default_factory=set)

    def __bool__(self) -> bool:
        return bool(self.columns) or self.certain

    def add(self, other: Missing) -> None:
        """Leave open what *other* does too."""
        self.columns |= other.columns
        self.certain |= other.certain


def _conjuncts(condition: exp.Expr | None) -> Iterator[exp.Expr]:
    if isinstance(condition, (exp.Where, exp.Paren, exp.Qualify, exp.Having)):
        yield from _conjuncts(condition.this)
    elif isinstance(condition, exp.And):
        yield from _conjuncts(condition.this)
        yield from _conjuncts(condition.expression)
    elif condition is not None:
        yield condition


def _bare(node: exp.Expr) -> exp.Expr:
    """*node* out of parentheses, casts, its alias, and a COALESCE with a constant.

    But for those that may make one value of two (:func:`mark_lossy`).
    """
    while not node.meta.get(_LOSSY) and (
        isinstance(node, (exp.Alias, exp.Cast, exp.Paren))
        or (isinstance(node, exp.Coalesce) and all(map(_is_constant, node.expressions)))
    ):
        node = node.this
    return node


def _is_constant(node: exp.Expr) -> bool:
    """Whether *node* is one value of a known type: ``0``, ``-1``, ``0::BIGINT``."""
    if isinstance(node.unnest(), exp.Literal):
        return True
    return (
        kind_of(node) is not None
        and node.find(
            exp.Column, exp.Query, exp.AggFunc, exp.Window, exp.Anonymous, exp.Star
        )
        is None
        and not is_volatile(node)
    )


#: On a cast, a COALESCE or a sum, that two values of what it is given may be one.
_LOSSY = "oba_lossy"


def search_cases(tree: exp.Expr) -> None:
    """Write ``CASE x WHEN 1 ...`` in *tree* as ``CASE WHEN x = 1 ...``.

    Its tests are then found, and marked (:func:`mark_lossy`), as any other.
    """
    for case in list(tree.find_all(exp.Case)):
        operand = case.this
        if (
            operand is None
            or case.find_ancestor(exp.AggFunc) is None
            or operand.find(exp.Query) is not None
            or is_volatile(operand)
        ):
            continue
        for branch in case.args.get("ifs") or []:
            equal = exp.EQ(this=_side(operand), expression=_side(branch.this))
            branch.set("this", equal)
        case.set("this", None)


def _side(node: exp.Expr) -> exp.Expr:
    copied = node.copy()
    return exp.paren(copied, copy=False) if isinstance(node, exp.Binary) else copied


def mark_lossy(tree: exp.Expr, keys_of: KeysOf) -> None:
    """Mark what of *tree* may make one value of two: ``order_id::FLOAT``."""
    # Inner ones first: what is around them asks if they are.
    nodes = list(tree.find_all(exp.Cast, exp.Coalesce, exp.Add, exp.Sub))
    for node in reversed(nodes):
        if _is_lossy(node, keys_of):
            node.meta[_LOSSY] = True
    for test in tree.find_all(*_EQUATING):
        # One of a range too: a >= b beside a <= b is a = b.
        ranges = isinstance(test, (exp.GTE, exp.LTE))
        if ranges:
            compared = _one_compared(test.this), _one_compared(test.expression)
            sides = [side for side in compared if side is not None]
        else:
            sides = [side for pair in _equated(test) for side in pair]
        for own, other in zip(sides, sides[1:] + sides[:1], strict=True):
            failing = (
                isinstance(test, exp.NullSafeEQ)
                and _may_be_null(other, keys_of)
                and _may_fail(own, keys_of)
            )
            if len(sides) == 2 and (failing or _rounds(own, other, keys_of)):
                other.meta[_ROUNDS] = True


#: The tests :func:`_equated` reads an equality in.
_EQUATING = (exp.EQ, exp.NullSafeEQ, exp.In, exp.Between, exp.GTE, exp.LTE)


#: On what a column is compared with, that two of its values may equal it:
#: ``i.order_id = o.order_id::FLOAT`` compares i.order_id as a FLOAT too.
_ROUNDS = "oba_rounds"


def _unshifted(node: exp.Expr) -> exp.Expr:
    """*node* without a whole number added: ``month + 1`` is another per month."""
    node = _bare(node)
    while isinstance(node, (exp.Add, exp.Sub)) and not node.meta.get(_LOSSY):
        if _is_whole_number(node.expression):
            node = _bare(node.this)
        elif isinstance(node, exp.Add) and _is_whole_number(node.this):
            node = _bare(node.expression)
        else:
            break
    return node


def _is_whole_number(node: exp.Expr) -> bool:
    return kind_of(node) == "int" and value_of(node) not in (UNKNOWN, None)


def _rounds(own: exp.Expr, other: exp.Expr, keys_of: KeysOf) -> bool:
    """Whether two values of column *own* may equal one value of *other*."""
    by = _held(other, keys_of)
    own = own.unnest()
    of = _held(own.this, keys_of) if isinstance(own, exp.Cast) else ""
    if isinstance(own, exp.Cast) and kind_of(own) == "text" and of != "text":
        # A number as a text is read as a number again.
        if by in ("float", "approx"):
            # '1.0000000000000002' is 1 as a FLOAT, unlike the DOUBLE it is of.
            return of != "float"
        if by == "double":
            return of not in ("float", "double", "approx") and not _is_small(
                own.this, keys_of
            )
        time = _time_of(other, keys_of)
        if time is not None:
            return not _keeps_time(_time_of(own.this, keys_of), time)
        if by == "" and (of == "decimal" or of.startswith(("int", "exact"))):
            return _places(own.this, keys_of) != 0  # It may be of an integer.
        if not (by == "decimal" or by.startswith(("int", "exact"))):
            return False
        if not (of == "decimal" or of.startswith(("int", "exact"))):
            return of != "boolean"
        return not _fits(_places(own.this, keys_of), _places(other, keys_of))
    own = _unshifted(own)
    if not isinstance(own, exp.Column):
        return False
    of = _held(own, keys_of)
    if of == "text" and not isinstance(other.unnest(), _UNTYPED):
        # Read as what it is compared with, 'true' is '1' and '01' is '1'; and
        # as a text, 'S' may be 's'.
        return by != "text" or _is_collated(other)
    time, beside = _time_of(own, keys_of), _time_of(other, keys_of)
    if beside is not None:
        # Beside a time of a zone, read as one: the clock may skip an hour of
        # it, or the calendar a day.
        return beside.zoned and not (time and time.zoned)
    if time is not None and not time.zoned and not time.other:
        # What is not known may be of a zone.
        return by == "" and not isinstance(other.unnest(), _GIVEN)
    of = _KINDS.get(of, of) if of not in ("float", "double") else of
    if _places(own, keys_of) == 0 and _is_one_integer(other, by):
        return False
    if by in ("float", "approx"):
        return of not in ("float", "double", "approx")
    if by == "double":
        exact = of in ("float", "double", "approx") or _is_small(own, keys_of)
        return not exact
    return False


def _is_one_integer(node: exp.Expr, kind: str) -> bool:
    """Whether *node* is a constant that equals one integer at most, rounded.

    A DOUBLE holds each integer below 2**53, a FLOAT below 2**24.
    """
    value = value_of(node.unnest())
    most = 2**53 if kind == "double" else 2**24
    return isinstance(value, Decimal) and abs(value) < most


def _is_collated(node: exp.Expr, depth: int = 0) -> bool:
    """Whether a text equal to *node* may be written otherwise: COLLATE NOCASE."""
    if depth > _MAX_DEPTH:
        return True
    for part in node.find_all(exp.Collate):
        name = part.expression.sql().strip("'\"`").lower()
        if name not in _EXACT_COLLATIONS and not name.endswith(("_bin", "_bin2")):
            return True
    return any(
        _is_collated(output, depth + 1)
        for column in node.find_all(exp.Column)
        for output in _outputs_read(column)
    )


#: Collations that tell any two texts apart.
_EXACT_COLLATIONS = frozenset({"binary", "c", "posix", "ucs_basic"})

#: What is of no type of its own.
_UNTYPED = (exp.Null, exp.Placeholder, exp.Parameter)

#: What takes the type of what it is compared with.
_GIVEN = (exp.Literal, exp.Null, exp.Placeholder, exp.Parameter)


def _is_small(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> bool:
    """Whether *node* is an integer a DOUBLE holds, whichever it is."""
    node = node.unnest()
    if depth > _MAX_DEPTH:
        return False
    if isinstance(node, exp.Column):
        column = _stored(node, keys_of)
        if column is not None:
            return column[1] in column[0].small
        read = _outputs_read(node)
        return bool(read) and all(_is_small(n, keys_of, depth + 1) for n in read)
    if isinstance(node, exp.Cast):
        return node.to.this in _SMALL_TYPES or (
            kind_of(node) == "int" and _is_small(node.this, keys_of, depth + 1)
        )
    if isinstance(node, (exp.Count, exp.RowNumber, exp.Rank, exp.DenseRank)):
        return True
    if isinstance(node, exp.Literal):
        value = value_of(node)
        whole = isinstance(value, Decimal) and value == value.to_integral_value()
        return whole and abs(value) < 2**31
    if isinstance(node, (exp.Add, exp.Sub, *_KEEP_KIND)):
        parts = _values_of(node)
        return bool(parts) and all(_is_small(n, keys_of, depth + 1) for n in parts)
    return False


#: Integer types of 32 bits at most, whatever a database calls them.
_SMALL_TYPES = frozenset(
    {
        exp.DataType.Type.INT,
        exp.DataType.Type.UINT,
        exp.DataType.Type.MEDIUMINT,
        exp.DataType.Type.SMALLINT,
        exp.DataType.Type.USMALLINT,
        exp.DataType.Type.TINYINT,
        exp.DataType.Type.UTINYINT,
    }
)


def _held(node: exp.Expr, keys_of: KeysOf) -> str:
    """The kind of number *node* is, by the columns and casts it is made of."""
    node = node.unnest()
    if isinstance(node, exp.Column):
        column = _stored(node, keys_of)
        if column is not None:
            return column[0].kinds.get(column[1], "")
        # Of a UNION, a text if one of its queries returns one.
        read = {_held(output, keys_of) for output in _outputs_read(node)}
        return "text" if "text" in read else read.pop() if len(read) == 1 else ""
    if isinstance(node, (exp.Cast, exp.Predicate)):
        return kind_of(node) or ""
    if isinstance(node, _APPROXIMATE):
        return "double"
    if isinstance(node, _TEXTS):
        return "text"
    if isinstance(node, _WHOLE):
        return "int"
    if isinstance(node, exp.Collate):
        return _held(node.this, keys_of)
    kinds = [_held(part, keys_of) for part in _values_of(node)]
    if isinstance(node, exp.Div) and not node.args.get("typed"):
        # A quotient of two integers is no integer, but where / divides them so.
        return "float" if "float" in kinds and "double" not in kinds else "double"
    # A FLOAT beside a DOUBLE is made one; a call may return either.
    merges = isinstance(node, (exp.Binary, exp.Case, exp.If, exp.Coalesce))
    order = ("double", "approx", "float") if merges else ("float", "approx", "double")
    for kind in order:
        if kind in kinds:
            return kind
    if kinds and isinstance(node, (*_KEEP_KIND, exp.Binary)):
        return next((kind for kind in kinds if kind), "")
    return kind_of(node) or ""


#: What returns a text of anything.
_TEXTS = (
    exp.Concat,
    exp.ConcatWs,
    exp.DPipe,
    exp.Left,
    exp.Lower,
    exp.Pad,
    exp.RegexpReplace,
    exp.Replace,
    exp.Right,
    exp.SplitPart,
    exp.Substring,
    exp.TimeToStr,
    exp.ToChar,
    exp.Trim,
    exp.Upper,
)

#: What returns an integer of anything.
_WHOLE = (
    exp.Ascii,
    exp.Count,
    exp.DateDiff,
    exp.Day,
    exp.DayOfMonth,
    exp.DayOfWeek,
    exp.DayOfYear,
    exp.DenseRank,
    exp.Hour,
    exp.Length,
    exp.Levenshtein,
    exp.Minute,
    exp.Month,
    exp.Quarter,
    exp.Rank,
    exp.RowNumber,
    exp.StrPosition,
    exp.Week,
    exp.Year,
)

#: What returns a DOUBLE of any number.
_APPROXIMATE = (exp.Avg, exp.Sqrt, exp.Exp, exp.Ln, exp.Log, exp.Pow, exp.Stddev)

#: What returns a value of the kind it is given.
_KEEP_KIND = (
    exp.Neg,
    exp.Abs,
    exp.Coalesce,
    exp.Case,
    exp.If,
    exp.Nullif,
    exp.Greatest,
    exp.Least,
    exp.Max,
    exp.Min,
    exp.AnyValue,
    exp.Query,
)


def _values_of(node: exp.Expr) -> list[exp.Expr]:
    """What *node* may return, or works its value out of: not its conditions."""
    if isinstance(node, exp.SetOperation):
        legs = (node.this.unnest(), node.expression.unnest())
        return [value for leg in legs for value in _values_of(leg)]
    if isinstance(node, exp.Query):
        return [output.unalias() for output in node.selects[:1]]
    if isinstance(node, exp.Case):
        values = [branch.args.get("true") for branch in node.args["ifs"]]
        values.append(node.args.get("default"))
    elif isinstance(node, exp.If):
        values = [node.args.get("true"), node.args.get("false")]
    elif isinstance(node, exp.Nullif):
        values = [node.this]  # The other is only compared with it.
    else:
        values = list(node.iter_expressions())
    return [value for value in values if isinstance(value, exp.Expr)]


def _is_lossy(node: exp.Expr, keys_of: KeysOf) -> bool:
    if isinstance(node, (exp.Add, exp.Sub)):
        # 1e-8 + 1 and 2e-8 + 1 are one FLOAT, '1' + 1 and '01' + 1 one number.
        whole = _is_whole_number(node.expression)
        added_to = _held(node.this if whole else node.expression, keys_of)
        return added_to in ("float", "double", "approx", "text", "")
    if isinstance(node, exp.Coalesce):
        # NULL and the constant are one.
        if _may_be_null(node.this, keys_of):
            return True
        return any(_merges_as(node.this, o, keys_of) for o in node.expressions)
    of = _held(node.this, keys_of)
    of = _KINDS.get(of, of)
    to = kind_of(node)
    if to == "float":
        return True
    if to == "double":
        return of not in ("approx", "boolean", "date") and not _is_small(
            node.this, keys_of
        )
    if to in ("int", "decimal"):
        # 1.01 and 1.02 are one integer and one DECIMAL(9, 1), '1' and '01'
        # one number.
        if not of.startswith("exact"):
            return of not in ("boolean", "date")
        return not _fits(_places(node.this, keys_of), _places(node, keys_of))
    if to == "text":
        # VARCHAR(3) may cut two texts to one.
        return bool(node.args["to"].expressions) and not of.startswith("exact")
    if to == "bool":
        return of != "boolean"
    if of == "text":
        # '2024-1-1' and '2024-01-01' are one day, 'A0' and 'a0' one UUID.
        return True
    into = node.args["to"]
    if into.this not in exp.DataType.TEMPORAL_TYPES:
        return False
    return not _keeps_time(_time_of(node.this, keys_of), _time_as(into))


def _merges_as(column: exp.Expr, default: exp.Expr, keys_of: KeysOf) -> bool:
    """Whether two values of *column* may be one in its type beside *default*."""
    kind = kind_of(default)
    if kind in ("float", "double"):
        # 2^53 and 2^53 + 1 are one DOUBLE, 2^24 and 2^24 + 1 one FLOAT.
        approximate = _held(column, keys_of) in ("float", "double", "approx")
        whole = kind == "double" and _is_small(column, keys_of)
        if not approximate and not whole:
            return True
    if kind == "decimal" and _drops_places(column, default, keys_of):
        return True
    return _is_of_another(column, default, keys_of)


#: The digits of the widest decimal, and before the point of one of no size.
_MOST_DIGITS = 38
_WHOLE_DIGITS = 15


def _drops_places(column: exp.Expr, default: exp.Expr, keys_of: KeysOf) -> bool:
    """Whether the decimal of *column* and *default* has no room for all places.

    1.01 and 1.02 of a DECIMAL(12, 2) are both 1 beside a DECIMAL(38, 0): its
    38 digits before the point leave none after it.
    """
    places = _places(column, keys_of)
    if places == 0:
        return False
    node = default.unnest()
    while isinstance(node, (exp.Neg, exp.Abs)):
        node = node.this.unnest()
    if isinstance(node, exp.Literal):
        whole = len(node.name.partition(".")[0])
        return places is not None and places + whole > _MOST_DIGITS
    if not isinstance(node, exp.Cast):
        return True
    given = [int(size.name) for size in node.to.expressions if size.name.isdigit()]
    whole = given[0] - sum(given[1:2]) if given else _WHOLE_DIGITS
    return places is None or places + whole > _MOST_DIGITS


def _is_of_another(column: exp.Expr, default: exp.Expr, keys_of: KeysOf) -> bool:
    """Whether *column* is read as another kind of type beside *default*.

    A literal takes the type of the column, and a number stays one beside any
    other.
    """
    kind = kind_of(default)
    if isinstance(default.unnest(), exp.Literal) or kind == "null":
        return False
    of = _held(column, keys_of)
    if kind in ("int", "decimal", "float", "double", "bool"):
        if of == "boolean":
            return kind != "bool"
        return of in ("text", "date") or _time_of(column, keys_of) is not None
    if kind == "text":
        return of != "text"
    own, beside = _time_of(column, keys_of), _time_of(default, keys_of)
    # A day beside a timestamp is one, and a timestamp beside a day stays one.
    return not (_keeps_time(own, beside) or _keeps_time(beside, own))


@dataclass(frozen=True)
class _Time:
    """What a type of dates or times holds."""

    #: Digits of a second, -1 for a day.
    digits: int
    zoned: bool
    #: The type, where it is of neither days nor timestamps.
    other: str = ""


#: Types of days and timestamps -> the digits of a second each has.
_DIGITS = {
    exp.DataType.Type.DATE: -1,
    exp.DataType.Type.DATE32: -1,
    exp.DataType.Type.SMALLDATETIME: -1,
    exp.DataType.Type.TIMESTAMP_S: 0,
    exp.DataType.Type.TIMESTAMP_MS: 3,
    exp.DataType.Type.TIMESTAMP: 6,
    exp.DataType.Type.TIMESTAMPNTZ: 6,
    exp.DataType.Type.DATETIME: 6,
    exp.DataType.Type.TIMESTAMPTZ: 6,
    exp.DataType.Type.TIMESTAMPLTZ: 6,
    exp.DataType.Type.TIMESTAMP_NS: 9,
}

_ZONED = (exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ)


def _time_as(to: exp.Expr | None) -> _Time | None:
    """What type *to* holds, None if it is of no date or time."""
    if not isinstance(to, exp.DataType) or to.this not in exp.DataType.TEMPORAL_TYPES:
        return None
    if to.this not in _DIGITS:
        return _Time(0, False, to.sql())
    given = [param.name for param in to.expressions]
    digits = int(given[0]) if given and given[0].isdigit() else _DIGITS[to.this]
    return _Time(digits, to.this in _ZONED)


def time_kind(sql_type: str, dialect: str = "") -> str:
    """The name of a column's *sql_type* if it is of times, else ""."""
    try:
        to = exp.DataType.build(sql_type, dialect=dialect or None)
    except ParseError:
        return ""
    time = _time_as(to)
    if time is None:
        return ""
    return f"{_TIME}{time.digits} {'zoned' if time.zoned else ''} {time.other}"


#: What the kind of a column of times starts with (:func:`time_kind`).
_TIME = "time "


def _time_of(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> _Time | None:
    """What date or time *node* is, None if it is none or that is not known."""
    node = node.unnest()
    if depth > _MAX_DEPTH:
        return None
    if isinstance(node, exp.Cast):
        return _time_as(node.args["to"])
    if isinstance(node, exp.CurrentDate):
        return _Time(-1, False)
    now = isinstance(node, exp.Anonymous) and node.name.lower() == "now"
    if now or isinstance(node, exp.CurrentTimestamp):
        return _Time(6, True)
    if isinstance(node, exp.Column):
        column = _stored(node, keys_of)
        if column is not None:
            return _named_time(column[0].kinds.get(column[1], ""))
        parts = _outputs_read(node)
    elif isinstance(node, _SHIFTED):
        # By a number or an interval: a day may be an hour of it then.
        of = _time_of(node.this, keys_of, depth + 1)
        if of is None and isinstance(node, exp.Add):
            of = _time_of(node.expression, keys_of, depth + 1)
        return replace(of, digits=max(of.digits, 6)) if of is not None else None
    elif isinstance(node, _KEEP_KIND):
        parts = [part for part in _values_of(node) if not isinstance(part, _GIVEN)]
    else:
        return None
    each = [_time_of(part, keys_of, depth + 1) for part in parts]
    known = [time for time in each if time is not None]
    if not known or len(known) < len(each):
        return None
    if len(set(known)) == 1:
        return known[0]
    # Of several types, the one that holds each.
    if any(time.other for time in known):
        return None
    return _Time(max(t.digits for t in known), any(t.zoned for t in known))


#: What returns a time of the type it is given, or of an hour of a day given.
_SHIFTED = (
    exp.Add,
    exp.Sub,
    exp.DateAdd,
    exp.DateSub,
    exp.TimestampAdd,
    exp.TimestampSub,
    exp.DateTrunc,
    exp.TimestampTrunc,
)


def _named_time(kind: str) -> _Time | None:
    """The time a column's *kind* names (:func:`time_kind`)."""
    if kind == "date":
        return _Time(-1, False)
    if not kind.startswith(_TIME):
        return None
    digits, zoned, other = kind[len(_TIME) :].split(" ", 2)
    return _Time(int(digits), bool(zoned), other)


def _keeps_time(of: _Time | None, into: _Time | None) -> bool:
    """Whether two times of *of* are two of *into* as well.

    Out of or into a time zone, two are one where its clock is set back or
    forward, and two days where its calendar skipped one: 30 December 2011 in
    Samoa.
    """
    if of is None or into is None:
        return False
    if of.other or into.other:
        return of == into
    return of.digits <= into.digits and of.zoned == into.zoned


def _may_fail(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> bool:
    """Whether two values of *node* may be NULL for a cast that failed.

    ``TRY_CAST(300 AS TINYINT) IS NOT DISTINCT FROM NULL``, and so for 301.
    """
    node = node.unnest()
    if depth > _MAX_DEPTH:
        return True
    if isinstance(node, exp.Column):
        return any(_may_fail(n, keys_of, depth + 1) for n in _outputs_read(node))
    if isinstance(node, exp.TryCast) and not _always_fits(node, keys_of):
        return True
    if isinstance(node, (exp.Cast, exp.Coalesce, exp.Add, exp.Sub)):
        return any(_may_fail(n, keys_of, depth + 1) for n in _values_of(node))
    return False


def _may_be_null(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> bool:
    """Whether *node* may be NULL: not a constant, nor a key no outer join leaves out.

    Nor a cast of one that cannot fail, nor what a relation returns where it is
    none there.
    """
    node = node.unalias().unnest()
    if isinstance(node, exp.Cast):
        if isinstance(node, exp.TryCast) and not _always_fits(node, keys_of):
            return True
        return _may_be_null(node.this, keys_of, depth)
    if isinstance(node, exp.Coalesce):
        parts = (node.this, *node.expressions)
        return all(_may_be_null(part, keys_of, depth) for part in parts)
    if value_of(node) not in (None, UNKNOWN):
        return False
    relation = _relation_of(node) if isinstance(node, exp.Column) else None
    if relation is None or depth > _MAX_DEPTH or _is_left_out(node, relation):
        return True
    name = node.name.lower()
    if isinstance(relation, exp.Table):
        keys = keys_of(relation)
        return keys is None or name not in keys.present
    inner = relation.this
    if not isinstance(inner, exp.Select) or _groups_apart(inner):
        return True
    read = [p for p in inner.selects if p.alias_or_name.lower() == name]
    return len(read) != 1 or _may_be_null(read[0], keys_of, depth + 1)


def _is_left_out(node: exp.Expr, relation: exp.Expr) -> bool:
    """Whether an outer join returns rows without *relation* that *node* reads.

    Its own, if that is a LEFT or FULL one, or a RIGHT or FULL one after it. Of
    the joins before it only, if *node* is in the ON of one.
    """
    reading = {id(node)}
    around = node.parent
    while around is not None:
        reading.add(id(around))
        around = around.parent
    within: exp.Expr | None = None
    holder: exp.Expr | None = relation  # It has joins itself in (a JOIN b).
    while holder is not None:
        joins = holder.args.get("joins") or []
        entered = not any(join is within for join in joins)
        for join in joins:
            on = join.args.get("on")
            if on is not None and id(on) in reading:
                break
            side = (join.side or "").upper()
            if join is within:
                entered = True
                if side in ("LEFT", "FULL"):
                    return True
            elif entered and side in ("RIGHT", "FULL"):
                return True
        if isinstance(holder, exp.Select):
            break
        within, holder = holder, holder.parent
    return bool(relation.args.get("pivots"))


def _groups_apart(select: exp.Select) -> bool:
    """Whether *select* groups by some of its keys at a time, the others NULL."""
    group = select.args.get("group")
    return group is not None and (
        any(group.args.get(a) for a in ("rollup", "cube", "grouping_sets", "totals"))
        or group.find(exp.Rollup, exp.Cube, exp.GroupingSets) is not None
    )


def _always_fits(node: exp.TryCast, keys_of: KeysOf) -> bool:
    """Whether no value is too large for the type *node* casts it to."""
    if not node.to.expressions and _is_of_type(node.this, node.to.this, keys_of):
        return True
    of, to = _held(node.this, keys_of), kind_of(node)
    of = _KINDS.get(of, of)
    if to == "text":
        return not node.to.expressions
    if to == "time":
        return _keeps_time(_time_of(node.this, keys_of), _time_as(node.to))
    if to in ("float", "double"):
        return of.startswith("exact") or of == to
    if to not in ("int", "decimal") or not of.startswith("exact"):
        return False
    if to == "int":
        if node.to.this in _LONGEST_TYPES and _places(node.this, keys_of) == 0:
            digits = _whole_digits(node.this, keys_of)
            return digits is not None and digits <= 20  # Of 64 bits.
        return node.to.this in _LONG_TYPES and _is_small(node.this, keys_of)
    whole = _whole_digits(node.this, keys_of)
    given = [int(p.name) for p in node.to.expressions if p.name.isdigit()]
    most = given[0] - (given[1] if len(given) > 1 else 0) if given else 0
    return whole is not None and most >= whole


def _is_of_type(node: exp.Expr, to: exp.DType, keys_of: KeysOf, depth: int = 0) -> bool:
    """Whether *node* is an integer of type *to* already."""
    node = node.unalias().unnest()
    if depth > _MAX_DEPTH or to not in exp.DataType.INTEGER_TYPES:
        return False
    if isinstance(node, exp.Cast):
        return bool(node.to.this == to)
    if not isinstance(node, exp.Column):
        return False
    column = _stored(node, keys_of)
    if column is not None:
        return column[0].types.get(column[1]) == to
    read = _outputs_read(node)
    return bool(read) and all(_is_of_type(n, to, keys_of, depth + 1) for n in read)


def _whole_digits(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> int | None:
    """How many digits number *node* has before its point at most, if known."""
    node = node.unnest()
    if depth > _MAX_DEPTH:
        return None
    if isinstance(node, exp.Literal):
        value = value_of(node)
        return len(str(abs(int(value)))) if isinstance(value, Decimal) else None
    if isinstance(node, (exp.Add, exp.Sub)):
        # 99 + 1 has a digit more.
        each = [
            _whole_digits(n, keys_of, depth + 1) for n in (node.this, node.expression)
        ]
        known = [digits for digits in each if digits is not None]
        return max(known) + 1 if len(known) == 2 else None
    column = _stored(node, keys_of)
    if column is None:
        return None
    kind = column[0].kinds.get(column[1], "")
    digits = re.match(r"exact\((\d+),", kind)
    if digits is not None:
        return int(digits[1])
    if kind != "exact":
        return None
    return 10 if _is_small(node, keys_of) else 20


#: Integer types that hold every integer of 32 bits, signed or not.
_LONG_TYPES = (
    exp.DataType.Type.BIGINT,
    exp.DataType.Type.INT128,
    exp.DataType.Type.INT256,
)


_LONGEST_TYPES = (exp.DataType.Type.INT128, exp.DataType.Type.INT256)


#: The kinds :mod:`src.constant_values` names, as a table's columns' are.
_KINDS = {"int": "exact", "decimal": "exact", "float": "approx", "double": "approx"}


def _fits(places: int | None, into: int | None) -> bool:
    """Whether numbers of *places* after the point keep them all in *into*."""
    return places == 0 or (places is not None and into is not None and places <= into)


def _places(node: exp.Expr, keys_of: KeysOf, depth: int = 0) -> int | None:
    """How many digits number *node* has after its point at most, if known."""
    node = node.unnest()
    if depth > _MAX_DEPTH:
        return None
    if isinstance(node, exp.Column):
        column = _stored(node, keys_of)
        if column is not None:
            kind = column[0].kinds.get(column[1], "")
            if kind == "exact":
                return 0
            digits = re.fullmatch(r"exact\(\d+,(\d+)\)", kind)
            return int(digits[1]) if digits is not None else None
        parts = _outputs_read(node)
    elif isinstance(node, exp.Cast):
        if kind_of(node) == "int":
            return 0
        given = [param.name for param in node.to.expressions]
        if kind_of(node) != "decimal" or not given or not all(map(str.isdigit, given)):
            return None
        return int(given[1]) if len(given) > 1 else 0
    elif isinstance(node, exp.Literal):
        value = value_of(node)
        if not isinstance(value, Decimal):
            return None
        exponent = value.as_tuple().exponent
        return max(-exponent, 0) if isinstance(exponent, int) else None
    elif isinstance(node, (exp.Count, exp.RowNumber, exp.Rank, exp.DenseRank)):
        return 0
    elif isinstance(node, (exp.Add, exp.Sub, exp.Mul, *_KEEP_KIND)):
        parts = _values_of(node)
    else:
        return None
    each = [_places(part, keys_of, depth + 1) for part in parts]
    known = [places for places in each if places is not None]
    if not known or len(known) < len(each):
        return None
    return sum(known) if isinstance(node, exp.Mul) else max(known)


def _relation_of(column: exp.Column) -> exp.Expr | None:
    """The relation *column* is of: of its SELECT, or of one around that."""
    select = column.find_ancestor(exp.Select)
    while select is not None:
        for relation in relations(select):
            if relation.alias_or_name.lower() == column.table.lower():
                return relation
        select = select.find_ancestor(exp.Select)
    return None


def _stored(
    node: exp.Expr, keys_of: KeysOf, depth: int = 0
) -> tuple[TableKeys, str] | None:
    """The table and column *node* is, read through the relations it is of."""
    node = node.unnest()
    if not isinstance(node, exp.Column) or depth > _MAX_DEPTH:
        return None
    relation = _relation_of(node)
    if isinstance(relation, exp.Table):
        keys = keys_of(relation)
        return None if keys is None else (keys, node.name.lower())
    inner = relation.this if relation is not None else None
    for output in inner.selects if isinstance(inner, exp.Select) else []:
        if output.alias_or_name.lower() == node.name.lower():
            return _stored(output.unalias(), keys_of, depth + 1)
    return None


def _outputs_read(column: exp.Column) -> list[exp.Expr]:
    """What the queries of the relation *column* is of return as it."""
    relation = _relation_of(column)
    if not isinstance(relation, exp.Subquery):
        return []
    outputs = [name.lower() for name in relation.this.named_selects]
    if column.name.lower() not in outputs:
        return []
    at = outputs.index(column.name.lower())
    queries, found = [relation.this], []
    while queries:
        query = queries.pop().unnest()
        if isinstance(query, exp.SetOperation):
            queries += [query.this, query.expression]
        elif isinstance(query, exp.Select) and at < len(query.selects):
            found.append(query.selects[at].unalias())
    return found


#: How many relations deep a column is followed to its table.
_MAX_DEPTH = 20


def _ref(node: exp.Expr) -> Ref | None:
    node = _bare(node)
    if isinstance(node, exp.Column) and node.table and not node.is_star:
        return node.table.lower(), node.name.lower()
    return None


def _refs(node: exp.Expr) -> set[Ref]:
    return {ref for column in node.find_all(exp.Column) if (ref := _ref(column))}


def value_columns(node: exp.Expr | None) -> list[exp.Column]:
    """The columns *node*'s value is made of, not those a condition in it reads.

    In ``CASE WHEN a.flag THEN b.amount ELSE 0 END`` the value is
    ``b.amount``, and ``a.flag`` only decides whether it is taken; the operand
    of a CASE is half of a comparison. Nor those an aggregate sorts or filters
    by, or a window orders its rows by.
    """
    if isinstance(node, exp.Column):
        return [node]
    return [c for value in _value_children(node) for c in value_columns(value)]


def _value_children(node: exp.Expr | None) -> list[exp.Expr]:
    """The parts of *node* its value is made of (:func:`value_columns`)."""
    if node is None:
        return []
    values: list[exp.Expr | None]
    if isinstance(node, exp.Case):
        values = [branch.args.get("true") for branch in node.args.get("ifs") or []]
        values.append(node.args.get("default"))
    elif isinstance(node, exp.If):
        values = [node.args.get("true"), node.args.get("false")]
    elif isinstance(node, (exp.Filter, exp.HavingMax, exp.Order, exp.Window)):
        values = [node.this]
    else:
        values = [
            item
            for value in node.args.values()
            for item in (value if isinstance(value, list) else [value])
            if isinstance(item, exp.Expr)
        ]
    return [value for value in values if value is not None]


def _counted_by(node: exp.Expr) -> set[Ref]:
    """The columns whose repeats aggregate *node* counts.

    Of its value, or where that is a constant, of the conditions: ``SUM(CASE
    WHEN o.total > 5 THEN 1 END)`` counts orders.
    """
    return _values_read(node) or _refs(node) or _refs_filtered(node)


def _values_read(node: exp.Expr) -> set[Ref]:
    return {
        ref
        for column in value_columns(node)
        if (ref := _ref(column)) and not _is_tested(column, node)
    }


def _refs_filtered(node: exp.Expr) -> set[Ref]:
    """What the FILTER of aggregate *node* reads: ``COUNT(*) FILTER (...)``."""
    held = node.parent
    if isinstance(held, exp.Filter) and held.this is node:
        return _refs(held.expression)
    return set()


def _counted_apart(node: exp.Expr) -> list[set[Ref]]:
    """:func:`_counted_by`, of each value aggregate *node* adds up alone.

    ``COALESCE(o.total, l.qty)`` is one or the other, and ``o.total - l.off``
    adds up both: an order's total is repeated by its lines in either. In
    ``o.total * l.qty`` it is not, which is a value of the line.
    """
    return _apart_in(node.this) or [_counted_by(node)]


#: How many values :func:`_apart_in` tells apart in a product.
_MOST_APART = 64


def _apart_in(node: exp.Expr | None) -> list[set[Ref]]:
    found: list[set[Ref]] = []
    for leaf in _added_values(node):
        if isinstance(leaf, exp.Div):
            parts = [_apart_in(leaf.this), [_values_read(leaf.expression)]]
        elif isinstance(leaf, (exp.Column, exp.AggFunc, exp.Window, exp.Query)):
            parts = [[_values_read(leaf)]]
        elif isinstance(leaf, _TESTS):
            continue
        else:
            # Of a product, or any function, each choice of what it is given.
            parts = [_apart_in(part) for part in _value_children(leaf)]
        choices: list[set[Ref]] = [set()]
        for part in parts:
            given = part or [set()]
            choices = _each_once(one | other for one in choices for other in given)
            if len(choices) > _MOST_APART:
                choices = [_values_read(leaf)]
                break
        found += choices
    return _each_once(refs for refs in found if refs)


def _each_once(found: Iterable[set[Ref]]) -> list[set[Ref]]:
    """*found* without repeats: a CASE may return one column in 200 branches."""
    return [set(refs) for refs in dict.fromkeys(map(frozenset, found))]


def _added_values(node: exp.Expr | None) -> list[exp.Expr]:
    """The values *node* is one of, or the sum of: of a CASE, what it returns."""
    if node is None:
        return []
    if isinstance(node, (exp.Case, exp.If)):
        values = _values_of(node)
    elif isinstance(node, (exp.Coalesce, exp.Greatest, exp.Least)):
        values = [node.this, *node.expressions]
    elif isinstance(node, (exp.Add, exp.Sub)):
        values = [node.this, node.expression]
    elif isinstance(node, exp.Distinct):
        values = list(node.expressions)
    elif isinstance(node, _KEEP_ADDED) or (
        isinstance(node, (exp.Mul, exp.Div)) and not _reads_any(node.expression)
    ):
        values = [node.this]
    elif isinstance(node, exp.Mul) and not _reads_any(node.this):
        values = [node.expression]
    else:
        return [node]
    return [leaf for value in values for leaf in _added_values(value)]


def _reads_any(node: exp.Expr) -> bool:
    """Whether the value of *node* is one of the rows, not of a condition only."""
    if isinstance(node, (exp.Column, exp.AggFunc)):
        return True
    if isinstance(node, _TESTS):
        return False
    return any(map(_reads_any, _value_children(node)))


#: What a value is still that value in, for whether it is added up.
_KEEP_ADDED = (
    exp.Abs,
    exp.Cast,
    exp.Ceil,
    exp.Filter,
    exp.Floor,
    exp.HavingMax,
    exp.IgnoreNulls,
    exp.Neg,
    exp.Nullif,
    exp.Order,
    exp.Paren,
    exp.RespectNulls,
    exp.Round,
    exp.Trunc,
)


#: What is true or false of the columns it reads.
_TESTS = (exp.Predicate, exp.Connector, exp.Not)


def _is_tested(column: exp.Column, node: exp.Expr) -> bool:
    """Whether *column* is only compared in *node*: ``o.total * (l.qty > 0)``.

    Or the second of a NULLIF.
    """
    held: exp.Expr = column
    while held is not node and held.parent is not None:
        parent = held.parent
        if isinstance(parent, _TESTS):
            return True
        if isinstance(parent, exp.Nullif) and parent.this is not held:
            return True
        held = parent
    return False


def tests(
    select: exp.Select, of: str | None = None, anchor: str | None = None
) -> list[exp.Expr]:
    """What the joins and the WHERE of *select* require, one test each.

    Of the rows of relation *of*, if given: not what only leaves another one
    out of an outer join, unless that is *anchor*, whose rows alone count, nor
    what an ANTI join finds no row for.
    """
    found = [
        test
        for join in select.args.get("joins") or []
        if of is None
        or (
            (join.kind or "").upper() != "ANTI"
            and (
                (join.side or "").upper() not in ("LEFT", "FULL")
                or join.this.alias_or_name.lower() in (of, anchor)
            )
        )
        for test in _conjuncts(join.args.get("on"))
    ]
    return [*found, *_conjuncts(select.args.get("where"))]


def _equated(condition: exp.Expr | None) -> list[tuple[exp.Expr, exp.Expr]]:
    """What *condition* requires to be equal, however it says so.

    ``a = b``, ``a BETWEEN b AND b``, ``a IN (b)``, ``a >= b AND a <= b``, and
    what every branch of an OR requires.
    """
    if isinstance(condition, exp.Or):
        first, *others = [_equated(part) for part in condition.flatten()]
        return [
            pair
            for pair in first
            if all(pair in other or pair[::-1] in other for other in others)
        ]
    if isinstance(condition, (exp.And, exp.Paren, exp.Where)):
        found: list[tuple[exp.Expr, exp.Expr]] = []
        least: list[tuple[exp.Expr, exp.Expr]] = []
        most: list[tuple[exp.Expr, exp.Expr]] = []
        for test in _conjuncts(condition):
            if isinstance(test, (exp.GTE, exp.LTE)):
                low, high = _one_compared(test.this), _one_compared(test.expression)
                if low is None or high is None:
                    continue
                sides = (low, high)
                at_least = isinstance(test, exp.GTE)
                (least if at_least else most).append(sides)
                (most if at_least else least).append(sides[::-1])
            else:
                found += _equated(test)
        return found + [pair for pair in least if pair in most]
    if isinstance(condition, (exp.EQ, exp.NullSafeEQ)):
        left = _one_compared(condition.this)
        right = _one_compared(condition.expression)
        return [(left, right)] if left is not None and right is not None else []
    if isinstance(condition, exp.Between):
        low, high = condition.args["low"], condition.args["high"]
        return [(condition.this, low)] if low == high else []
    if isinstance(condition, exp.In) and len(condition.expressions) == 1:
        return [(condition.this, condition.expressions[0])]
    return []


def _one_compared(side: exp.Expr) -> exp.Expr | None:
    """The one value *side* of an equality is, or None: ``ANY (SELECT ...)``."""
    if quantifier_of(side) is None:
        return side
    one = isinstance(side, exp.Any) and isinstance(side.this, exp.Subquery)
    return side.this if one and _is_single(side.this) else None


#: What fixes a column: it is one value where all of these are.
_Rule = tuple[Ref, set[Ref]]


def _rules(select: exp.Select, anchor: str | None = None) -> list[_Rule]:
    """What the joins and clauses of *select* fix, and by which columns.

    In the rows *anchor* is no NULL in, if given: across an outer join a
    condition holds of the side it may leave out, not of the side it keeps.
    """
    everywhere: list[exp.Expr] = list(_conjuncts(select.args.get("where")))
    everywhere += _of_groups(select)
    found: list[_Rule] = []
    for join in select.args.get("joins") or []:
        side = (join.side or "").upper()
        name = join.this.alias_or_name.lower()
        on = list(_conjuncts(join.args.get("on")))
        if not on or (join.kind or "").upper() == "ANTI":
            continue
        if not side or name == anchor or (side == "RIGHT" and anchor is not None):
            everywhere += on
        elif side in ("LEFT", "FULL"):
            found += [rule for rule in _rules_of(on) if rule[0][0] == name]
        else:
            found += [rule for rule in _rules_of(on) if rule[0][0] != name]
    return found + _rules_of(everywhere)


#: On a SELECT while the rows its aggregates and windows read are judged: those
#: QUALIFY leaves out are still among them.
_ADDING_UP = "oba_adding_up"


@contextmanager
def adding_up(select: exp.Select) -> Iterator[None]:
    """Judge the rows the aggregates of *select* read, not those it returns."""
    select.meta[_ADDING_UP] = True
    try:
        yield
    finally:
        select.meta.pop(_ADDING_UP, None)


def _of_groups(select: exp.Select) -> list[exp.Expr]:
    """What HAVING and QUALIFY require of the columns, not of an aggregate.

    Of what aggregates and windows read, only HAVING does (:data:`_ADDING_UP`).
    """
    outputs = {p.alias_or_name.lower(): p.unalias() for p in select.selects}
    found = []
    for clause in ("having",) if select.meta.get(_ADDING_UP) else ("having", "qualify"):
        for test in _conjuncts(select.args.get(clause)):
            held = exp.paren(test.copy())
            for column in list(held.find_all(exp.Column)):
                output = outputs.get(column.name.lower())
                if not column.table and output is not None:
                    column.replace(exp.paren(output.copy()))
            if held.find(exp.AggFunc, exp.Window) is None:
                found.append(held.this)
    return found


def _read_by(value: exp.Expr) -> set[Ref]:
    """The columns *value* reads: of a query in it, those from outside it.

    ``(SELECT MIN(day) FROM days d WHERE d.id = o.id)`` is one value for each
    o.id.
    """
    return {(c.table.lower(), c.name.lower()) for c in columns_read(value)}


def columns_read(value: exp.Expr) -> list[exp.Column]:
    """The columns *value* reads that no query in it is of."""
    found = []
    for column in value.find_all(exp.Column):
        name, inside, node = column.table.lower(), False, column.parent
        while node is not None and node is not value.parent and not inside:
            if isinstance(node, exp.Query) and not name:
                # An output, as ORDER BY names it.
                inside = column.name.lower() in map(str.lower, node.named_selects)
            else:
                inside = isinstance(node, exp.Select) and any(
                    r.alias_or_name.lower() == name for r in relations(node)
                )
            node = node.parent
        if not inside:
            found.append(column)
    return found


def _rules_of(required: list[exp.Expr]) -> list[_Rule]:
    if not required:
        return []
    found = []
    for pair in _equated(exp.and_(*required, copy=True)):
        # One with random() is another value for each row: it fixes none.
        if any(map(is_volatile, pair)):
            continue
        for own, other in (pair, pair[::-1]):
            if other.meta.get(_ROUNDS):
                continue
            ref, by = _ref(_unshifted(own)), _read_by(other)
            if ref is not None and ref not in by:
                found.append((ref, by))
    return found


#: On a column a relation is compared with, that it may have several values
#: per row joined: ``p.id`` in ``p.id = i.rank``, where nothing else fixes it.
_VARIES = "oba_varies"


def _told(required: list[exp.Expr], name: str, known: set[Ref]) -> list[exp.Expr]:
    """*required*, the columns that vary marked in what tests relation *name*."""
    found = []
    for test in required:
        if any(ref[0] == name for ref in _refs(test)):
            test = test.copy()
            for column in test.find_all(exp.Column):
                if (column.table.lower(), column.name.lower()) not in known:
                    column.meta[_VARIES] = True
        found.append(test)
    return found


def matches_one(join: exp.Join) -> bool:
    """Whether *join* pairs a row with one row at most, or with none."""
    method = (join.args.get("method") or "").upper()
    if (join.side or "").upper() in ("RIGHT", "FULL"):
        return False  # Its own rows are all kept.
    return _only_tests(join) or (
        method in ("ASOF", "POSITIONAL") or (join.kind or "").upper() == "ANY"
    )


def _only_tests(join: exp.Join) -> bool:
    return (join.kind or "").upper() in ("SEMI", "ANTI")


def relations(select: exp.Select) -> list[exp.Expr]:
    """What *select* reads rows of: not what a SEMI or ANTI join tests."""
    from_ = select.args.get("from_") or select.args.get("from")
    joins = [j.this for j in select.args.get("joins") or [] if not _only_tests(j)]
    return [*([from_.this] if from_ is not None else []), *joins]


def _own(select: exp.Select, *kinds: type[exp.Expr]) -> bool:
    """Whether *select* holds one of *kinds* itself, not in a query inside."""
    return any(
        node.find_ancestor(exp.Select) is select for node in select.find_all(*kinds)
    )


def aggregates(select: exp.Select) -> bool:
    """Whether *select* merges rows by an aggregate, not only in a window."""
    return next(_merging(select), None) is not None


def _merging(select: exp.Select) -> Iterator[exp.AggFunc]:
    """The aggregates that merge rows of *select*: not ``SUM(x) OVER ()``.

    But the inner one of ``SUM(SUM(x)) OVER ()``, and that of ``RANK() OVER
    (ORDER BY SUM(x))``: a window runs over the groups.
    """
    for node in select.find_all(exp.AggFunc):
        if node.find_ancestor(exp.Select) is select and _window_of(node) is None:
            yield node


def _window_of(node: exp.Expr) -> exp.Window | None:
    """The window *node* itself runs over, if any."""
    held, parent = node, node.parent
    while isinstance(parent, _RUN_IN) and parent.this is held:
        held, parent = parent, parent.parent
    if isinstance(parent, exp.Window) and parent.this is held:
        return parent
    return None


#: What may stand between a function and its OVER.
_RUN_IN = (exp.Filter, exp.IgnoreNulls, exp.RespectNulls, exp.WithinGroup)


def _one_row(query: exp.Expr) -> bool:
    """Whether *query* states ``LIMIT 1`` (or 0), or ``FETCH FIRST ROW ONLY``."""
    limit = row_limit(query)
    return limit is not None and limit <= 1


def _count(node: exp.Expr) -> Any:
    """The number *node* is where one is compared with it, NULL, or UNKNOWN.

    ``'2'`` is 2 beside a row number, and so is ``(SELECT 2)``; what ``'1.9'``
    is there, 1, 2 or an error, the database says.
    """
    query = node.unnest()
    if isinstance(query, exp.Select) and len(query.selects) == 1:
        stated = {arg for arg, value in query.args.items() if value}
        if stated <= {"expressions", "kind"}:
            return _count(query.selects[0].unalias())
    value = value_of(node)
    if isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, str):
        text = value.strip()
        return Decimal(text) if text.isascii() and text.isdigit() else UNKNOWN
    return value


def _is_single(query: exp.Expr) -> bool:
    """Whether *query* returns one row at most, whatever its tables hold."""
    query = query.unnest()
    if _one_row(query):
        return True
    if not isinstance(query, exp.Select) or query.args.get("group") is not None:
        return False
    if any(_generates(output) for output in query.selects):
        return False
    return aggregates(query) or not relations(query)


def returns_one_row(query: exp.Expr) -> bool:
    """Whether *query* returns one row, no more and no less, whatever it reads."""
    query = opened(query)
    return isinstance(query, exp.Select) and _is_single(query) and _keeps_a_row(query)


def _keeps_a_row(query: exp.Expr) -> bool:
    """Whether *query* returns a row at least, whatever it reads."""
    query = opened(query)
    if isinstance(query, exp.Values):
        return bool(query.expressions)
    if isinstance(query, exp.Union):
        clauses = ("limit", "offset", "with_", "with")
        return not any(query.args.get(clause) for clause in clauses) and any(
            map(_keeps_a_row, (query.this, query.expression))
        )
    if not isinstance(query, exp.Select):
        return False
    made = [node for output in query.selects for node in _generators(output)]
    if made and not any(map(_makes_a_row, made)):
        return False  # UNNEST([]) returns none.
    allowed = {"expressions", "kind"}
    if aggregates(query):
        allowed |= {"from", "from_", "joins", "where"}
    # An order changes nothing, nor a LIMIT of one or more.
    return stating(query) <= allowed


def _numbered(test: exp.Expr, name: str) -> tuple[bool, bool]:
    """Whether one count alone passes *test*, and whether it can only be the 1.

    ``n = 1``, ``n <= 1``, ``n < 2``, ``n IN (1)`` and ``n = o.nth``, where
    *name* is the relation of n; not ``n <= 3``, nor what is compared with
    another value in each row.
    """
    if isinstance(test, exp.Between):
        low, high = test.args["low"], test.args["high"]
        if low == high:
            return _numbered(exp.EQ(this=test.this.copy(), expression=low.copy()), name)
        least, most = _count(low), _count(high)
        if least is None or most is None:
            return True, True  # Compared with NULL: no row passes.
        if most is UNKNOWN:
            return False, False
        first = floor(most) <= 1
        one = least is not UNKNOWN and ceil(least) >= floor(most)
        return first or one, first
    if isinstance(test, exp.In):
        listed, query = test.expressions, test.args.get("query")
        if isinstance(query, exp.Expr) and _is_single(query):
            listed = [query]
        if len(listed) != 1:
            return False, False
        only = listed[0]
        return _numbered(exp.EQ(this=test.this.copy(), expression=only.copy()), name)
    if not isinstance(test, (exp.EQ, exp.LTE, exp.LT, exp.GT, exp.GTE)):
        return False, False
    if isinstance(test, exp.EQ):
        pair = _equated(test)
        if not pair:
            return False, False
        left, right = pair[0]
    else:
        left, right = test.this, test.expression
    flipped = _count(left) is not UNKNOWN or (
        name != "" and not any(ref[0] == name for ref in _refs(left))
    )
    if flipped:
        left, right = right, left
    number = _count(right)
    if number is None:
        return True, True
    if isinstance(test, exp.EQ):
        # One number is one row, whichever it is.
        read = columns_read(right)
        fixed = value_of(right) is not UNKNOWN or (
            not any(name == "" or c.meta.get(_VARIES) for c in read)
            and next(right.find_all(exp.Window), None) is None
        )
        return fixed and not is_volatile(right), number == 1
    if number is UNKNOWN:
        return False, False
    if not isinstance(test, (exp.GT, exp.GTE) if flipped else (exp.LT, exp.LTE)):
        return False, False
    strict = isinstance(test, (exp.LT, exp.GT))
    first = (ceil(number) - 1 if strict else floor(number)) <= 1
    return first, first


def _known(
    select: exp.Select, fixed: set[Ref], keys_of: KeysOf, anchor: str | None = None
) -> tuple[set[Ref], dict[str, bool | None]]:
    """What *fixed* columns fix in *select*, by its equalities and keys.

    Returns:
        The columns, and of each relation whether one row of it is left (None
        where that cannot be told).
    """
    known = set(fixed)
    rules = _rules(select, anchor)
    whole: dict[str, bool | None] = {}
    held = {r.alias_or_name.lower(): r for r in relations(select)}
    read = _refs(select)
    # An ASOF or ANY join matches one row at most.
    matched = {
        join.this.alias_or_name.lower(): {
            ref
            for ref in _refs(join.args["on"])
            if ref[0] != join.this.alias_or_name.lower()
        }
        for join in select.args.get("joins") or []
        if join.args.get("on") is not None and matches_one(join)
    }
    while True:
        before = len(known)
        known |= {ref for ref, by in rules if by <= known}
        for alias, relation in held.items():
            if whole.get(alias):
                continue
            columns = {column for name, column in known if name == alias}
            outside = _told(tests(select, alias, anchor), alias, known)
            whole[alias] = _is_whole(relation, columns, outside, keys_of)
            if alias in matched and matched[alias] <= known:
                whole[alias] = True
            if whole[alias]:
                known |= {ref for ref in read if ref[0] == alias}
        if len(known) == before:
            return known, whole


def _is_whole(
    relation: exp.Expr, columns: set[str], outside: list[exp.Expr], keys_of: KeysOf
) -> bool | None:
    """Whether *columns* fix one row of *relation*; None if not known."""
    if isinstance(relation, exp.Table):
        keys = keys_of(relation)
        if keys is None or not keys.unique:
            return None
        return any(key <= columns for key in keys.unique)
    if isinstance(relation, exp.Subquery):
        found = missing(relation, columns, outside, keys_of)
        return None if found is None else not found
    return None


def missing(
    relation: exp.Subquery,
    columns: set[str],
    outside: list[exp.Expr],
    keys_of: KeysOf,
) -> Missing | None:
    """What *columns* of *relation* leave open; empty where one row is left.

    Args:
        relation: A derived table, its columns qualified.
        columns: Its outputs that are fixed, lower-cased.
        outside: The tests its reader makes: a row number is often compared
            there.
        keys_of: The keys of the tables it reads.
    """
    if any(v for k, v in relation.args.items() if k not in ("this", "alias")):
        return None
    alias = relation.args.get("alias")
    if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
        return None
    name = relation.alias_or_name.lower()
    return _missing(relation.this, columns, name, outside, keys_of)


def _picked_key(value: exp.Expr, keys: list[exp.Expr]) -> exp.Expr:
    """*value*, or the grouping key it is: ``MAX(k)`` of rows grouped by k."""
    inner = value.this if isinstance(value, (exp.Max, exp.Min, exp.AnyValue)) else None
    if isinstance(inner, exp.Expr) and _bare(inner) in [_bare(key) for key in keys]:
        return inner
    return value


def _generates(node: exp.Expr) -> bool:
    """Whether *node* holds a row generator that may leave several rows.

    Not one in a query inside.
    """
    return any(not part.meta.get(ONE_READ) for part in _generators(node))


def _generators(node: exp.Expr) -> list[exp.Expr]:
    """The row generators of *node*, not those in a query inside."""
    return [
        part
        for part in node.walk(prune=lambda n: isinstance(n, exp.Query))
        if isinstance(part, ROW_GENERATORS)
    ]


def _makes_a_row(generator: exp.Expr) -> bool:
    """Whether *generator* is written to make a row: ``UNNEST([a, b])``."""
    if isinstance(generator, exp.ExplodingGenerateSeries):
        return bool(list_size(generator))
    if isinstance(generator, exp.Explode) and not generator.expressions:
        return _holds_a_value(generator.this)
    if isinstance(generator, exp.Unnest) and len(generator.expressions) == 1:
        return _holds_a_value(generator.expressions[0])
    return False


def _holds_a_value(argument: exp.Expr) -> bool:
    """Whether a list or range is written to hold a value: ``[a, b]``."""
    if list_size(argument):
        # Not [[]], of which PostgreSQL makes no row.
        held = argument.find(exp.Array)
        return held is None or not any(e.find(exp.Array) for e in held.expressions)
    while isinstance(argument, (exp.Paren, exp.Cast)):
        if isinstance(argument, exp.TryCast) and argument.to.args.get("values"):
            return False  # NULL, of another size.
        argument = argument.this
    several = (exp.Comprehension, exp.Star, exp.Columns, exp.Array)
    return isinstance(argument, exp.Array) and any(
        (
            _keeps_a_row(element)
            if isinstance(opened(element), (exp.Query, exp.Values))
            or not isinstance(element, exp.Condition)
            else element.find(*several) is None
        )
        for element in argument.expressions
    )


def _missing(
    query: exp.Expr,
    columns: set[str],
    name: str,
    outside: list[exp.Expr],
    keys_of: KeysOf,
) -> Missing | None:
    """:func:`missing`, and what the generators in the outputs leave open.

    They run after the grouping and QUALIFY, and make rows of what those
    leave: one that is left only where the output is fixed too.
    """
    found = _missing_before(query, columns, name, outside, keys_of)
    if (
        found is None
        or not isinstance(query, exp.Select)
        or query.args.get("distinct")
        or _one_row(query)
    ):
        return found
    group = query.args.get("group")
    outputs = {p.alias_or_name.lower(): p.unalias() for p in query.expressions}
    keys = [_output(key, query, outputs) for key in group.expressions] if group else []
    for output in query.expressions:
        if (
            _generates(output)
            and output.alias_or_name.lower() not in columns
            # A key the rows are grouped by is read, not run again.
            and not any(part in keys for part in output.walk())
        ):
            return Missing(found.columns, certain=True)
    return found


def _missing_before(
    query: exp.Expr,
    columns: set[str],
    name: str,
    outside: list[exp.Expr],
    keys_of: KeysOf,
) -> Missing | None:
    if _one_row(query):
        return Missing()
    if isinstance(query, exp.Subquery):
        return _missing(query.this, columns, name, outside, keys_of)
    if isinstance(query, exp.SetOperation):
        return _missing_of_set(query, columns, name, outside, keys_of)
    if not isinstance(query, exp.Select) or query.is_star:
        return None
    group = query.args.get("group")
    if group is None and aggregates(query):
        return Missing()
    outputs = {p.alias_or_name.lower(): p.unalias() for p in query.expressions}
    # A key by position or by an output's name: what it stands for.
    keys = [_output(key, query, outputs) for key in group.expressions] if group else []
    given = [_picked_key(outputs[c], keys) for c in columns if c in outputs]
    held = [_bare(value) for value in given]
    fixed = {ref for value in given if (ref := _ref(_unshifted(value)))}
    picks = _picks_of(query, outputs, name, outside)
    by = limited_by(query)
    if by and row_limit(query, each=True) in (0, 1):
        # ClickHouse's LIMIT 1 BY: the first row of each.
        partition = [_output(key, query, outputs) for key in by]
        picks.append(_Pick(partition, one=True, label="LIMIT BY"))
    known, whole = _known(query, fixed, keys_of)

    def open_(keys: list[exp.Expr]) -> Missing:
        """Which of *keys* the given outputs do not fix."""
        found = Missing()
        for key in keys:
            key = _bare(key)
            refs = _refs(key)
            if key in given or key in held:
                continue
            if any(part.meta.get(ONE_READ) for part in key.walk()):
                continue
            if _generates(key) or is_volatile(key) or key.find(exp.Window):
                # Several rows, or another value in each.
                found.certain = True
                continue
            if refs <= known:
                continue
            for ref in refs - known:
                found.columns.add(ref[1])
                found.certain |= _names_thing(ref, query, keys_of)
        return found

    ranked: set[Ref] = set()
    found = [open_(pick.partition) for pick in picks if pick.one]
    if not all(found):
        return Missing()
    for pick in picks:
        # The first of each partition: it is one value there, of rows that tie.
        if pick.first and not open_(pick.partition):
            ranked |= {ref for key in pick.first if (ref := _ref(key))}
    if ranked:
        known, whole = _known(query, fixed | ranked, keys_of)
    left = _missing_of_keys(query, outputs, keys, given, whole, open_)
    if not left:
        return left
    if found:
        return found[0]
    if any(pick.first or pick.unsure for pick in picks):
        # It may well leave one row: nothing says.
        left.certain = False
        left.columns |= {pick.label for pick in picks} if not left.columns else set()
    return left


def _missing_of_keys(
    query: exp.Select,
    outputs: dict[str, exp.Expr],
    keys: list[exp.Expr],
    given: list[exp.Expr],
    whole: dict[str, bool | None],
    open_: Callable[[list[exp.Expr]], Missing],
) -> Missing | None:
    """What is left open where no window picks rows of *query*.

    By the keys it groups by, or is DISTINCT in; else by a whole row of every
    table it reads.
    """
    group, distinct = query.args.get("group"), query.args.get("distinct")
    unmerged: Missing | None = None
    if distinct is not None:
        # Whatever it groups or numbers before, it returns equal rows once.
        on = distinct.args.get("on")
        merged = list(on.expressions) if on is not None else list(outputs.values())
        if on is not None:
            merged = [_output(key, query, outputs) for key in merged]
        # A window's value is fixed itself, or by what it is worked out from.
        unmerged = open_(list(settling(key for key in merged if key not in given)))
        if not unmerged:
            return unmerged
    if group is not None:
        if any(v for k, v in group.args.items() if k not in ("all", "expressions")):
            return None
        if group.args.get("all") and not keys:
            keys = [
                value
                for value in outputs.values()
                if value.find(exp.AggFunc, exp.Window) is None
            ]
            if not keys:
                return Missing()
        return open_(keys) if keys else None
    if unmerged is not None:
        return unmerged
    if None in whole.values() and not any(w is False for w in whole.values()):
        # A table with no key: its relationships tell, once it is written in.
        if all(isinstance(r, exp.Table) for r in relations(query)):
            return Missing(certain=True)
        return None
    if all(whole.values()):
        return Missing()
    return Missing(certain=True)


@dataclass(frozen=True)
class _Pick:
    """What a test of a window's value leaves of each partition."""

    partition: list[exp.Expr]
    #: One row.
    one: bool = False
    #: The rows first by these, which may tie: ``RANK() ... = 1``.
    first: list[exp.Expr] = field(default_factory=list)
    #: What cannot be told: ``LAG(day) ... IS NULL``.
    unsure: bool = False
    label: str = ""


def _picks_of(
    query: exp.Select, outputs: dict[str, exp.Expr], name: str, outside: list[exp.Expr]
) -> list[_Pick]:
    """How windows pick rows of *query*: by QUALIFY, or by its reader's tests."""
    windows = {o for o, value in outputs.items() if value.find(exp.Window)}
    tested = [(test, "") for test in _conjuncts(query.args.get("qualify"))]
    tested += [
        (test, name)
        for test in outside
        if any(ref[0] == name and ref[1] in windows for ref in _refs(test))
    ]

    def written(node: exp.Expr, reader: str) -> exp.Expr:
        """What *node* is in *query*: of an output, what that is."""
        node = _bare(node)
        if isinstance(node, exp.Column) and node.table.lower() == reader:
            return _bare(outputs.get(node.name.lower(), node))
        return node

    found = []
    for test, reader in tested:
        if reader:
            test = _with_constants(test, name, outputs)
        one, first = _numbered(test, reader)
        sides = [test.this, test.args.get("expression")]
        values = [written(side, reader) for side in sides if isinstance(side, exp.Expr)]
        window = next((v for v in values if isinstance(v, exp.Window)), None)
        if window is None:
            if test.find(exp.Window) or reader:
                found.append(_Pick([], unsure=True, label=test.sql()))
            continue
        found.append(_pick(test, _stated(window, query), values, one, one and first))
    return found


def _with_constants(
    test: exp.Expr, name: str, outputs: Mapping[str, exp.Expr]
) -> exp.Expr:
    """*test* with the constants relation *name* returns: ``i.n <= i.one``."""
    held = exp.paren(test.copy())
    for column in list(held.find_all(exp.Column)):
        value = outputs.get(column.name.lower())
        if column.table.lower() != name or value is None:
            continue
        if value_of(value) is not UNKNOWN:
            column.replace(value.copy())
    return held.unnest()


def _stated(window: exp.Window, query: exp.Select) -> exp.Window:
    """*window* with what the WINDOW clause of *query* says of it."""
    name = window.args.get("alias")
    if name is None:
        return window
    stated = window.copy()
    for other in query.args.get("windows") or []:
        if other.name.lower() != name.name.lower():
            continue
        other = _stated(other, query) if other.args.get("alias") else other
        for arg in ("partition_by", "order", "spec"):
            if not stated.args.get(arg) and other.args.get(arg):
                stated.set(arg, other.copy().args[arg])
    return stated


def _reads(window: exp.Window) -> str:
    """Which rows of its partition *window* reads for each: "all", "" if unclear.

    "before" are those up to the row, "itself" the row alone.
    """
    spec = window.args.get("spec")
    if spec is None:
        return "before" if window.args.get("order") else "all"
    if spec.args.get("exclude"):
        return ""

    def bound(at: str) -> str:
        value, side = spec.args.get(at), spec.args.get(f"{at}_side")
        return f"{value or 'CURRENT ROW'} {side or ''}".strip().upper()

    start, end = bound("start"), bound("end")
    if start == "UNBOUNDED PRECEDING":
        return {"UNBOUNDED FOLLOWING": "all", "CURRENT ROW": "before"}.get(end, "")
    return "itself" if _by_rows(window) and start == end == "CURRENT ROW" else ""


def _reads_one_row(window: exp.Window) -> bool:
    """Whether the frame of *window* has one row at most, so repeats none."""
    spec = window.args.get("spec")
    if spec is None or not _by_rows(window):
        return False

    def at(bound: str) -> Any:
        """How many rows after its own: -1 for ``1 PRECEDING``."""
        value, side = spec.args.get(bound), spec.args.get(f"{bound}_side")
        if value is None or value == "CURRENT ROW":
            return 0 if bound == "end" or value is not None else None
        rows = value_of(value) if isinstance(value, exp.Expr) else UNKNOWN
        if not isinstance(rows, Decimal):
            return None
        return -rows if str(side).upper() == "PRECEDING" else rows

    start, end = at("start"), at("end")
    return start is not None and end is not None and end <= start


def _by_rows(window: exp.Window) -> bool:
    spec = window.args.get("spec")
    return spec is not None and str(spec.args.get("kind") or "").upper() == "ROWS"


def _pick(
    test: exp.Expr, window: exp.Window, values: list[exp.Expr], one: bool, first: bool
) -> _Pick:
    """How *test* picks rows by *window*: of *one* value, or only the *first*."""
    partition = list(window.args.get("partition_by") or [])
    order = window.args.get("order")
    keys = [ordered.this for ordered in order.expressions] if order else []
    label = window.sql()
    of = window.this
    if isinstance(of, exp.RowNumber):
        return _Pick(partition, one=one, label=label)
    if isinstance(of, (exp.Rank, exp.DenseRank)):
        # A rank may be of several rows: all with the same keys.
        return _Pick(partition, first=keys if one else [], label=label)
    reads = _reads(window)
    counts = isinstance(of, exp.Count) and isinstance(of.this, exp.Star)
    if counts and reads in ("all", "before"):
        if first or (one and reads == "before" and _by_rows(window)):
            # The only row, or the first: one of several that tie counts them.
            return _Pick(partition, one=True, label=label)
        if one and reads == "before":
            return _Pick(partition, first=keys, label=label)
    extreme = isinstance(of, (exp.Max, exp.Min)) and isinstance(test, exp.EQ)
    if extreme and reads == "all" and _bare(of.this) in values:
        return _Pick(partition, first=[of.this], label=label)
    aggregate = isinstance(of, (exp.Sum, exp.Avg, exp.Count, exp.Max, exp.Min))
    if aggregate and reads in ("all", "itself"):
        # One value in a partition, or that of the row: it picks none of several.
        return _Pick(partition, label=label)
    return _Pick(partition, unsure=True, label=label)


def _missing_of_set(
    query: exp.SetOperation,
    columns: set[str],
    name: str,
    outside: list[exp.Expr],
    keys_of: KeysOf,
) -> Missing | None:
    """What is left open of a UNION, or of an EXCEPT or INTERSECT.

    The latter two return rows of their first query only. Without ALL each
    keeps equal rows once: a row per value of all its outputs. Two queries of
    a UNION that have one row each make two, but where those are equal, or a
    constant the join fixes leaves out one.
    """
    names = [n.lower() for n in query.named_selects]
    if query.args.get("distinct") and set(names) <= columns:
        return Missing()
    found = Missing()
    legs = _legs(query, names)
    if legs is None:
        return None
    for leg, _ in legs:
        left = _missing(leg, columns, name, outside, keys_of)
        if left is None:
            return None
        found.columns |= left.columns
        found.certain |= left.certain
    texts = _as_text(outside, name)
    ids: dict[exp.Expr, int] = {}
    facts = [(_LegFacts(leg, ids, keys_of), merged) for leg, merged in legs]
    for n, (one, merged) in enumerate(facts[:_MOST_LEGS]):
        for two, others in facts[n + 1 : _MOST_LEGS]:
            left = _missing_of_two(one, two, columns, merged & others, texts)
            found.columns |= left.columns
            found.certain |= left.certain
    if len(facts) > _MOST_LEGS and not found:
        found.columns.add(names[0])  # Those not compared may be alike.
    return found


class _LegFacts:
    """What :func:`_missing_of_two` asks of one query of a UNION, asked once.

    Every query is compared with every other: what is worked out per pair
    grows with the square of their number. Expressions are numbered in *ids*,
    equal ones alike, as comparing two takes longer than all the rest.
    """

    def __init__(
        self, leg: exp.Select, ids: dict[exp.Expr, int], keys_of: KeysOf
    ) -> None:
        self.leg = leg
        self.keys_of = keys_of

        def number(node: exp.Expr) -> int:
            return ids.setdefault(_origin(node), len(ids))

        self.id = number(leg)
        self.read = [[number(r) for r in relations(leg)], list(map(number, _ons(leg)))]
        self.tables = sorted(table.name.lower() for table in leg.find_all(exp.Table))
        self.names = [output.alias_or_name.lower() for output in leg.selects]
        values = [output.unalias() for output in leg.selects]
        self.outputs = list(map(number, values))
        self.constants = list(map(value_of, values))
        self.refs = list(map(_refs, values))
        #: Whether an output is one value for the columns it reads.
        self.settled = [
            value.find(exp.AggFunc, exp.Window, exp.Query, *ROW_GENERATORS) is None
            and not is_volatile(value)
            for value in values
        ]
        self.picked = any(leg.args.get(arg) for arg in ("having", "qualify"))
        tests = list(_conjuncts(leg.args.get("where")))
        self.where = set(map(number, tests))
        #: Its comparisons with a constant, by what they compare.
        self.compared: dict[int, list[_Compared]] = {}
        for test in tests:
            if type(test) not in _HOLDS or is_volatile(test.this):
                continue
            kind = _held(test.this, keys_of)
            constant = _constant(test.expression, kind)
            if constant is not None:
                self.compared.setdefault(number(test.this), []).append(
                    _Compared(type(test), constant, kind, _refs(test.this))
                )
        self._known: dict[tuple[frozenset[str], bool], set[Ref]] = {}

    def known(self, columns: frozenset[str], alike: bool) -> set[Ref]:
        """:func:`_known_of` its outputs *columns*."""
        if (columns, alike) not in self._known:
            self._known[columns, alike] = _known_of(
                self.leg, set(columns), self.keys_of, alike
            )
        return self._known[columns, alike]


#: How many queries of one UNION are compared, each with each.
_MOST_LEGS = 100

#: A query of a set operation, and those above it that merge equal rows.
_Leg = tuple[exp.Select, frozenset[int]]


def _legs(
    query: exp.Expr, names: list[str], merged: frozenset[int] = frozenset()
) -> list[_Leg] | None:
    """The queries whose rows *query* returns, their outputs by *names*."""
    while isinstance(query, exp.Subquery):
        query = query.this
    if isinstance(query, exp.SetOperation):
        if query.args.get("distinct"):
            merged |= {id(query)}
        first = _legs(query.this, names, merged)
        if first is None or not isinstance(query, exp.Union):
            return first
        second = _legs(query.expression, names, merged)
        return None if second is None else first + second
    if not isinstance(query, exp.Select) or len(query.selects) != len(names):
        return None
    if query.is_star:
        return None
    plain = query.copy()
    outputs = zip(plain.selects, names, strict=True)
    plain.set("expressions", [exp.alias_(p.unalias(), n) for p, n in outputs])
    if merged and plain.args.get("group") is None and not aggregates(plain):
        plain.set("distinct", exp.Distinct())
    return [(plain, merged)]


def _as_text(outside: list[exp.Expr], name: str) -> set[str]:
    """The columns of relation *name* a test compares with a text, as text."""
    return {
        side.name.lower()
        for test in outside
        for pair in _equated(test)
        for side, other in (pair, pair[::-1])
        if isinstance(side, exp.Column)
        and side.table.lower() == name
        and kind_of(other) == "text"
    }


def _labels_differ(a: Any, b: Any, exactly: bool) -> bool | None:
    """Whether no value equals both constants; None where that is unclear.

    ``'1'`` and ``'01'`` are two texts, and one number.
    """
    if a == b and type(a) is type(b):
        return False
    if a is None or b is None:
        return True
    if type(a) is not type(b):
        return None
    if exactly:
        return True
    try:
        return _as_float(Decimal(a)) != _as_float(Decimal(b)) or None
    except InvalidOperation:
        return True


def _missing_of_two(
    one: _LegFacts,
    two: _LegFacts,
    columns: set[str],
    merged: Iterable[int],
    texts: set[str],
) -> Missing:
    """What is left open between a row of each of two queries of a UNION.

    *texts* are the outputs the join compares as text.
    """
    alike = one.id == two.id
    if alike and merged:
        return Missing()
    # The outputs that say the two rows are of one key: not ``id`` and ``id - 1``.
    shared = frozenset(
        name
        for name, a, b in zip(one.names, one.outputs, two.outputs, strict=True)
        if name in columns and a == b
    )
    reads_alike = one.read == two.read
    known = [leg.known(shared, reads_alike) for leg in (one, two)]
    open_: set[str] = set()
    labelled = False
    for n, name in enumerate(one.names):
        a, b = one.constants[n], two.constants[n]
        differ: bool | None = None
        if a is not UNKNOWN and b is not UNKNOWN:
            differ = _labels_differ(a, b, name in texts)
            if name in columns and differ:
                # One value is that of one of them at most.
                return Missing()
            if name in columns and differ is None:
                open_.add(name)  # ``s = 1`` is true of '1' and of '01'.
            labelled |= name not in columns and bool(_labels_differ(a, b, True))
        elif one.outputs[n] == two.outputs[n] and all(
            # Not ``SUM(qty)`` of each: they may add up other rows.
            leg.settled[n] and leg.refs[n] <= of
            for leg, of in zip((one, two), known, strict=True)
        ):
            differ = False
        if name not in columns and differ is not False:
            open_.add(name)
    if merged and not open_:
        return Missing()
    same_tables = one.tables == two.tables
    if same_tables and any(
        test.refs <= known[0] and against.refs <= known[1] and _apart(test, against)
        for value in one.compared.keys() & two.compared.keys()
        for test in one.compared[value]
        for against in two.compared[value]
    ):
        # One value of the row that both read, on which they part.
        return Missing()
    # Of the same tables, both have the row, where one filters no more.
    within = one.where <= two.where or two.where <= one.where
    picked = one.picked or two.picked
    certain = same_tables and within and (alike or not picked)
    return Missing(
        open_ or {one.leg.selects[0].alias_or_name},
        certain=certain and (labelled or not merged),
    )


def _ons(leg: exp.Select) -> list[exp.Expr]:
    return [on for j in leg.args.get("joins") or [] if (on := j.args.get("on"))]


def _known_of(
    leg: exp.Select, columns: set[str], keys_of: KeysOf, alike: bool
) -> set[Ref]:
    """The columns of *leg* that are one value for its outputs *columns*.

    Whichever rows it filters: ``WHERE product_id = 1`` fixes another product
    than ``= 2`` does. Of the outputs' own columns only, unless both queries
    read *alike* tables and joins.
    """
    fixed = {
        ref
        for output in leg.selects
        if output.alias_or_name.lower() in columns
        and (ref := _ref(_unshifted(output.unalias()))) is not None
    }
    if not alike:
        return fixed
    unfiltered = leg.copy()
    for clause in ("where", "having", "qualify"):
        unfiltered.set(clause, None)
    known, whole = _known(unfiltered, fixed, keys_of)
    return known | {ref for ref in _refs(leg) if whole.get(ref[0])}


#: Per comparison: whether it holds below, at and above what it compares with.
_HOLDS: dict[type[exp.Expr], tuple[bool, bool, bool]] = {
    exp.EQ: (False, True, False),
    exp.NEQ: (True, False, True),
    exp.LT: (True, False, False),
    exp.LTE: (True, True, False),
    exp.GT: (False, False, True),
    exp.GTE: (False, True, True),
}


@dataclass(frozen=True)
class _Compared:
    """A comparison of a value with a constant."""

    test: type[exp.Expr]
    constant: Any
    #: What the value is, as :func:`_held` names it.
    kind: str
    refs: set[Ref]


def _apart(one: _Compared, two: _Compared) -> bool:
    """Whether no value passes both *one* and *two*, which compare the same.

    ``status = 'a'`` and ``status = 'b'``, ``day < '2024-01-01'`` and ``day >=
    '2024-01-01'``. As the column holds them: ``'1'`` and ``'01'`` are one
    integer.
    """
    a, b, kind = one.constant, two.constant, one.kind
    if two.kind != kind:
        return False
    if a != b and _as_compared(a, kind) == _as_compared(b, kind):
        return False  # One value to some databases, two to others.
    holds = _HOLDS[one.test], _HOLDS[two.test]
    # Below the lower, at it, between them, at the higher, above it.
    if a == b:
        both = [x and y for x, y in zip(*holds, strict=True)]
    elif kind == "text" and not (one.test is two.test is exp.EQ):
        return False  # Which text is the lower, its collation says.
    else:
        low, high = holds if a < b else holds[::-1]
        both = [low[0] and high[0], low[1] and high[0], low[2] and high[0]]
        both += [low[2] and high[1], low[2] and high[2]]
    return not any(both)


def _constant(node: exp.Expr, kind: str) -> Any:
    """The constant *node* if a column of *kind* is compared with it as such."""
    value = value_of(node)
    if isinstance(value, str):
        iso = kind == "date" and _ISO_DAY.fullmatch(value)
        return value if kind == "text" or iso else None
    if not isinstance(value, Decimal) or kind_of(node) not in ("int", "decimal"):
        return None
    numbers = kind.startswith("exact") or kind in ("float", "double", "approx")
    return value if numbers else None


def _as_compared(value: Any, kind: str) -> Any:
    """What constant *value* may be beside a column of *kind*, at its coarsest.

    A collation may ignore case and spaces, and a FLOAT has 24 bits.
    """
    if isinstance(value, str):
        return value.strip().casefold() if kind == "text" else value
    return value if kind.startswith("exact") else _as_float(value)


_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _as_float(value: Decimal) -> float:
    try:
        return float(struct.unpack("f", struct.pack("f", float(value)))[0])
    except OverflowError:
        return float(value)


def _origin(node: exp.Expr) -> exp.Expr:
    """*node*, each column by the table it is of, not by its alias."""
    select = node if isinstance(node, exp.Select) else node.find_ancestor(exp.Select)
    held = exp.paren(node.copy())
    read = relations(select) if select is not None else []
    tables = [r.name.lower() for r in read if isinstance(r, exp.Table)]
    if len(set(tables)) < len(read):
        return held  # One table twice, or a query: only the alias tells.
    names = {r.alias_or_name.lower(): r.name.lower() for r in read}
    for column in held.find_all(exp.Column):
        table = names.get(column.table.lower())
        if table:
            column.set("table", exp.to_identifier(table))
    for relation in held.find_all(exp.Table):
        if relation.alias_or_name.lower() in names:
            relation.set("alias", None)
    return held


def _output(key: exp.Expr, query: exp.Select, outputs: dict[str, exp.Expr]) -> exp.Expr:
    if isinstance(key, exp.Literal) and key.name.isdigit():
        at = int(key.name) - 1
        if 0 <= at < len(query.selects):
            return query.selects[at].unalias()
    if isinstance(key, exp.Column) and not key.table:
        return outputs.get(key.name.lower(), key)
    return key


def _names_thing(ref: Ref, query: exp.Select, keys_of: KeysOf) -> bool:
    """Whether column *ref* of *query* is part of a primary or a foreign key."""
    for relation in relations(query):
        if relation.alias_or_name.lower() != ref[0]:
            continue
        if isinstance(relation, exp.Table):
            keys = keys_of(relation)
            return keys is not None and ref[1] in keys.naming
        inner = relation.this
        if isinstance(inner, exp.Select):
            for output in inner.selects:
                if output.alias_or_name.lower() == ref[1]:
                    source = _ref(output)
                    return source is not None and _names_thing(source, inner, keys_of)
    return False


def measured(select: exp.Select, outputs: set[str]) -> set[Ref]:
    """The columns of *select* whose repeats a reader aggregating *outputs* counts."""
    read = [p for p in select.selects if p.alias_or_name.lower() in outputs]
    return {ref for output in read for ref in _counted_by(output)}


#: Aggregates no repeat of a row changes.
_ONCE = (exp.Max, exp.Min, exp.AnyValue)


@dataclass
class Reading:
    """Columns whose repeats an aggregate counts, by which rows it counts them."""

    counted: set[Ref]
    #: Those of one value of each: the keys of a GROUP BY, or of a PARTITION BY.
    keys: list[exp.Expr]
    #: Those of each value it adds up alone.
    each: list[set[Ref]]
    #: What it requires of the rows it reads: its FILTER.
    where: list[exp.Expr] = field(default_factory=list)
    #: The aggregates that read so.
    nodes: list[exp.Expr] = field(default_factory=list)
    #: Whether a relation may repeat what it counts.
    open: bool = False


def readings(
    select: exp.Select, keys_of: KeysOf, telling: set[str] | None
) -> list[Reading]:
    """How the aggregates and the windows of *select* count repeats.

    *telling* are the :func:`telling_names` of the whole statement.

    Each by itself: a total per product beside another of all rows is as
    right as it is alone. One that counts none has nothing *counted*.
    """
    keys = group_keys(select)
    found: dict[Any, Reading] = {}

    def add(node: exp.Expr, reading: Reading) -> None:
        # A hundred alike, as those of a pivot, are judged once.
        same = (
            tuple(sorted(tuple(sorted(refs)) for refs in reading.each)),
            tuple(reading.keys),
            tuple(_shape(test, telling) for test in reading.where),
        )
        found.setdefault(same, reading).nodes.append(node)

    merging = list(_merging(select))
    for node in merging:
        if isinstance(node, _ONCE) or _counts_distinct(node):
            continue
        each = _counted_apart(node)
        add(node, Reading(set().union(*each), keys, each, _required_by(node)))
    for node in select.find_all(exp.Sum, exp.Count, exp.Avg):
        window = _window_of(node)
        if window is None or node.find_ancestor(exp.Select) is not select:
            continue
        window = _stated(window, select)
        partition = list(window.args.get("partition_by") or [])
        if _reads_one_row(window) or _counts_distinct(node):
            add(node, Reading(set(), partition, []))
            continue
        where = _required_by(node)
        each = _counted_apart(node)
        if merging or select.args.get("group") is not None:
            # It runs over the groups, one of each value of the keys.
            with _narrowed(select, where):
                each = [_repeated_by_groups(select, node, keys, keys_of)]
            for inner in _added_up(node):
                # A sum of the groups' sums is one of all their rows.
                within = [*where, *_required_by(inner)]
                for counted in _counted_apart(inner):
                    add(node, Reading(counted, partition, [counted], within))
        for counted in each:
            add(node, Reading(counted, partition, [counted] if counted else [], where))
    return list(found.values())


def _counts_distinct(node: exp.Expr) -> bool:
    """Whether *node* is COUNT(DISTINCT id), which no repeat changes.

    ``SUM(DISTINCT total)`` is no way out of repeats: of two rows of one
    value it adds up one.
    """
    return isinstance(node, exp.Count) and is_distinct(node)


def _shape(test: exp.Expr, telling: set[str] | None) -> exp.Expr:
    """*test* with the constant a column equals as any one, where that is alike.

    ``p.id = 1`` leaves as many rows as ``p.id = 2``, but ``p.n = 1`` of
    ``COUNT(*) AS n`` tells how many there are (:func:`telling_names`), and two
    ids may be one as the FLOAT of ``p.id = 1e18``.
    """
    if (
        telling is not None
        and isinstance(test, exp.EQ)
        and isinstance(test.this, exp.Column)
        and isinstance(_uncast(test.expression), exp.Literal)
        and test.this.name.lower() not in telling
        and not any(
            side.meta.get(mark)
            for side in (test.this, test.expression)
            for mark in (_LOSSY, _ROUNDS)
        )
    ):
        test = test.copy()
        _uncast(test.expression).set("this", "0")
    return test


def _uncast(node: exp.Expr) -> exp.Expr:
    while isinstance(node, (exp.Cast, exp.Neg, exp.Paren)):
        node = node.this
    return node


def telling_names(tree: exp.Expr) -> set[str] | None:
    """The names in *tree* of which one value may tell more than another.

    Of what an output computes, and what is tested outside the aggregates: in
    ``ON p.id = 1 OR p.line = 1`` one id fixes the line. None if it is any.
    """
    if tree.find(exp.SetOperation) is not None:
        return None  # Its outputs have the names of the first query only.
    found = {
        name.name.lower()
        for alias in tree.find_all(exp.TableAlias)
        for name in alias.args.get("columns") or []
    }
    renamed: dict[str, set[str]] = {}
    for select in tree.find_all(exp.Select):
        for output in select.selects:
            value = output.unalias()
            name = output.alias_or_name.lower()
            if not isinstance(value, exp.Column):
                found.add(name)
            elif (of := value.name.lower()) != name:
                renamed.setdefault(name, set()).add(of)
                renamed.setdefault(of, set()).add(name)
        clauses = [select.args.get(arg) for arg in ("where", "having", "qualify")]
        for join in select.args.get("joins") or []:
            clauses.append(join.args.get("on"))
            clauses.append(join.args.get("match_condition"))
            found |= {name.name.lower() for name in join.args.get("using") or []}
        for clause in clauses:
            if isinstance(clause, exp.Expr):
                found |= {c.name.lower() for c in clause.find_all(exp.Column)}
    left = list(found)
    while left:
        # One by another name tells as much.
        others = renamed.get(left.pop(), set()) - found
        found |= others
        left += others
    return found


def _required_by(node: exp.Expr) -> list[exp.Expr]:
    """What is true of each row aggregate *node* adds something up of.

    Its FILTER, and the condition of ``SUM(CASE WHEN p.id = 1 THEN o.total ELSE
    0 END)``. Not what is asked of an aggregate or a window.
    """
    found: list[exp.Expr] = []
    held, parent = node, node.parent
    while isinstance(parent, _RUN_IN) and parent.this is held:
        if isinstance(parent, exp.Filter):
            found += _conjuncts(parent.expression)
        held, parent = parent, parent.parent
    for test in _to_count(node.this, isinstance(node, exp.Sum)):
        found += _conjuncts(test)
    return [
        part.expression if isinstance(part, exp.Where) else part
        for part in found
        if part.find(exp.AggFunc, exp.Window) is None
    ]


def _to_count(value: exp.Expr | None, summed: bool) -> list[exp.Expr]:
    """What is true where *value* is no NULL, nor zero if it is *summed*."""

    def is_nothing(part: exp.Expr | None) -> bool:
        constant = None if part is None else value_of(part)
        return constant is None or (summed and constant is not UNKNOWN and not constant)

    if isinstance(value, exp.Cast) and summed:
        held = value.this.unnest()
        if isinstance(held, _TESTS):
            return [held]
    if isinstance(value, (*_KEEP_ADDED, exp.Div, exp.IntDiv)):
        # Of NULL these are NULL, and of zero they are zero.
        return _to_count(value.this, summed)
    if isinstance(value, exp.Distinct) and len(value.expressions) == 1:
        return _to_count(value.expressions[0], summed)
    if isinstance(value, exp.Mul):
        return [
            test
            for factor in (value.this, value.expression)
            for test in _to_count(factor, summed)
        ]
    if isinstance(value, exp.Coalesce) and all(map(is_nothing, value.expressions)):
        return _to_count(value.this, summed)
    if isinstance(value, exp.If):
        ifs, otherwise = [value], value.args.get("false")
    elif isinstance(value, exp.Case) and value.this is None:
        ifs, otherwise = value.args["ifs"], value.args.get("default")
    else:
        return []
    returning = [branch for branch in ifs if not is_nothing(branch.args.get("true"))]
    if len(returning) != 1 or not is_nothing(otherwise):
        return []
    return [returning[0].this, *_to_count(returning[0].args.get("true"), summed)]


@contextmanager
def _narrowed(select: exp.Select, where: list[exp.Expr]) -> Iterator[None]:
    """*select* reading only the rows *where* is true of, for a while."""
    if not where:
        yield
        return
    before = select.args.get("where")
    tests = [test.copy() for test in where]
    if before is not None:
        tests.append(before.this.copy())
    select.set("where", exp.Where(this=exp.and_(*tests, copy=False)))
    try:
        yield
    finally:
        select.set("where", before)


def _added_up(node: exp.Expr) -> list[exp.Expr]:
    """The sums and counts *node* adds up: that of ``SUM(SUM(x)) OVER ()``.

    Not one a condition reads, nor a ratio of two.
    """
    if not isinstance(node, exp.Sum):
        return []
    return [
        inner
        for inner in _added_values(node.this)
        if isinstance(inner, (exp.Sum, exp.Count)) and not is_distinct(inner)
    ]


def _repeated_by_groups(
    select: exp.Select, node: exp.Expr, keys: list[exp.Expr], keys_of: KeysOf
) -> set[Ref]:
    """The columns of *node* that several groups of *select* have one row's of.

    ``SUM(o.total) OVER () ... GROUP BY o.order_id, o.total, i.product_id``:
    each group is of one order, and an order has one per product. What it
    adds up the sums of (:func:`_added_up`) is counted by the rows instead.
    """
    added = {id(c) for inner in _added_up(node) for c in inner.find_all(exp.Column)}
    refs = {
        ref
        for column in value_columns(node)
        if id(column) not in added and (ref := _ref(column)) is not None
    }
    grouped = {ref for key in keys for ref in _refs(key)}
    fixed = {ref for key in keys if (ref := _ref(_unshifted(key))) is not None}
    found = set()
    for alias in {ref[0] for ref in refs}:
        _, whole = _known(select, fixed, keys_of, alias)
        own = {ref for ref in _refs(select) if ref[0] == alias}
        known, _ = _known(select, own, keys_of, alias)
        if whole.get(alias) and not grouped <= known:
            found |= {ref for ref in refs if ref[0] == alias}
    return found


def group_keys(select: exp.Select) -> list[exp.Expr]:
    """What *select* groups by: of ``GROUP BY ALL``, what aggregates nothing."""
    group = select.args.get("group")
    if group is None:
        return []
    if group.args.get("all") and not group.expressions:
        return [
            output.unalias()
            for output in select.selects
            if output.find(exp.AggFunc, exp.Window) is None
        ]
    outputs = {
        output.alias_or_name.lower(): output.unalias() for output in select.selects
    }
    return [_output(key, select, outputs) for key in group.expressions]


def _beside(select: exp.Select, seeds: set[Ref], anchor: str, name: str) -> set[Ref]:
    """*seeds*, and the columns of the relations an equality joins to them.

    Not only by way of relation *name*. ``p.price <= o.total`` joins several p
    to an o; an equality with no key may too, but no key says.
    """
    read = _refs(select)
    rules = [
        (ref, by)
        for ref, by in _rules(select, anchor)
        if by and name not in {ref[0], *(other[0] for other in by)}
    ]
    known = set(seeds)
    while True:
        joined = {ref[0] for ref, by in rules if by <= known}
        more = {ref for ref in read if ref[0] in joined} - known
        if not more:
            return known
        known |= more


#: How many aggregates are judged by a filter of their own, for one relation.
_MOST_FILTERS = 30


def repeats_of(
    select: exp.Select,
    relation: exp.Subquery,
    given: set[str],
    counting: list[Reading],
    keys_of: KeysOf,
) -> Iterator[tuple[Reading, Missing | None, set[str], Missing]]:
    """What repeats the rows that each of *counting* counts, beside *relation*.

    Yields:
        Each reading, what *relation* has several rows of for it and the
        columns that are fixed (:func:`_open_to`), and what repeats the rows
        of *relation* itself (:func:`_repeated_in`). First of all rows, and
        only where that is any, of those its filter leaves: another needs
        none of the :data:`_MOST_FILTERS`. Past those it is as if of all rows,
        which no more than blocks what may be right.
    """
    of_all: dict[Any, tuple[Missing | None, set[str], Missing]] = {}
    filtered = 0
    for reading in counting:
        if not reading.each and reading.nodes:
            continue  # It counts no row twice, however often it is there.
        alike = (
            frozenset(frozenset(refs) for refs in reading.each),
            frozenset(reading.counted),
            tuple(reading.keys),
        )
        if alike not in of_all:
            of_all[alike] = (
                *_open_to(select, relation, given, reading, keys_of),
                _repeated_in(select, relation, reading, keys_of),
            )
        left, fixed, own = of_all[alike]
        open_ = left is None or bool(left)
        if reading.where and (open_ or own) and filtered < _MOST_FILTERS:
            filtered += 1
            with _narrowed(select, reading.where):
                if open_:
                    left, _ = _open_to(select, relation, given, reading, keys_of)
                if own:
                    own = _repeated_in(select, relation, reading, keys_of)
        yield reading, left, fixed, own


def _open_to(
    select: exp.Select,
    relation: exp.Subquery,
    given: set[str],
    reading: Reading,
    keys_of: KeysOf,
) -> tuple[Missing | None, set[str]]:
    """What *relation* may have several rows of for one *select* counts.

    And the columns of it that are fixed: *given*, and what one row of each
    relation *reading* counts is of fixes. ``orders o JOIN i ... JOIN products p
    ON p.product_id = i.product_id`` fixes no product: an order has one for
    each row of i.
    """
    name = relation.alias_or_name.lower()
    marked = any(
        node.meta.get(_LOSSY) or node.meta.get(_ROUNDS) for node in select.walk()
    )
    failing = any(_may_fail(key, keys_of) for key in reading.keys)
    found, fixed = _left_open(select, relation, given, reading, keys_of)
    if not found:
        return found, fixed
    closer, _ = _left_open(select, relation, given, reading, keys_of, joined=True)
    if closer is not None and not closer:
        # One for each row of a table beside, of which there may be several.
        found.certain = False
        found.columns = found.columns or {name}
    if not marked and not failing:
        return found, fixed
    with _unmarked(select):
        lenient, _ = _left_open(
            select, relation, given, reading, keys_of, joined=True, lenient=True
        )
    if lenient is not None and not lenient:
        # Two keys may be one FLOAT; how many do, no key says.
        found.certain = False
        found.columns = found.columns or {name}
    return found, fixed


def _keys_fixed(keys: list[exp.Expr], keys_of: KeysOf, lenient: bool) -> set[Ref]:
    """The columns that are one value in each group of *keys*.

    Not that of ``TRY_CAST(event_id AS INT)``: those it fails for are one
    group. If *lenient*, that is not thought of.
    """
    return {
        ref
        for key in keys
        if (ref := _ref(_unshifted(key))) is not None
        and (lenient or not _may_fail(key, keys_of))
    }


def _repeated_in(
    select: exp.Select, relation: exp.Subquery, reading: Reading, keys_of: KeysOf
) -> Missing:
    """What of *select* repeats the rows of *relation* that it counts.

    ``(SELECT ... LIMIT 1) o JOIN lines l ON l.order_id = o.order_id`` counts
    the one order once per line. An aggregate of several relations counts
    each row of them together. Empty where nothing is known to.
    """
    found = Missing()
    if missing(relation, set(), [], keys_of) is None:
        return found  # Of a star or a PIVOT: what it returns is not known.
    name = relation.alias_or_name.lower()
    # Which columns of a relation it counts makes no difference.
    each = {frozenset(ref[0] for ref in counted) for counted in reading.each}
    for of in sorted(each, key=sorted):
        if name not in of:
            continue
        left = _repeating(select, relation, of, reading.keys, keys_of)
        if not left:
            continue
        with _unmarked(select):
            lenient = _repeating(
                select, relation, of, reading.keys, keys_of, lenient=True
            )
        # Of keys that may be one, how many are, no key says.
        found.certain |= left.certain and lenient.certain
        found.columns |= left.columns or {name}
    return found


def _repeating(
    select: exp.Select,
    relation: exp.Subquery,
    of: frozenset[str],
    keys: list[exp.Expr],
    keys_of: KeysOf,
    lenient: bool = False,
) -> Missing:
    """What has several rows for one row of each relation named in *of*."""
    name = relation.alias_or_name.lower()
    seeds = {ref for ref in _refs(select) if ref[0] in of}
    seeds |= _keys_fixed(keys, keys_of, lenient)
    known, whole = _known(select, seeds, keys_of, name)
    found = Missing()
    for other in _may_repeat(select, relation):
        alias = other.alias_or_name.lower()
        if alias in of or whole.get(alias):
            continue
        if isinstance(other, exp.Table):
            if whole.get(alias) is False:
                found.certain = True
            elif (declared := keys_of(other)) is not None:
                # No key says: its relationships do, once *relation* is
                # written in. They would tell of joins inside it as well,
                # unless it is joined by a foreign key of its own.
                joined = _joined_by(select, alias, name)
                joined |= {column for table, column in known if table == alias}
                if joined & declared.naming or not _joins(relation):
                    found.certain = True
        elif isinstance(other, exp.Subquery):
            columns = {column for table, column in known if table == alias}
            outside = _told(tests(select, alias, name), alias, known)
            left = missing(other, columns, outside, keys_of)
            if left is not None:
                found.columns |= left.columns
                found.certain |= left.certain
    return found


def _joined_by(select: exp.Select, alias: str, anchor: str) -> set[str]:
    """The columns of relation *alias* that a test compares with another's.

    However it does: ``COALESCE(n.order_id, 0) = o.order_id``.
    """
    found = set()
    for test in tests(select, alias, anchor):
        refs = _refs(test)
        if any(ref[0] != alias for ref in refs):
            found |= {ref[1] for ref in refs if ref[0] == alias}
    return found


def _is_any_inner(join: exp.Join) -> bool:
    """Whether *join* is ClickHouse's ANY JOIN, which pairs each side once."""
    words = {(join.side or "").upper(), (join.kind or "").upper()}
    return "ANY" in words and not words & {"LEFT", "RIGHT", "FULL"}


def _joins(relation: exp.Subquery) -> bool:
    """Whether a query of *relation* reads several relations."""
    return any(len(relations(query)) > 1 for query in relation.find_all(exp.Select))


def _may_repeat(select: exp.Select, relation: exp.Subquery) -> list[exp.Expr]:
    """The relations of *select* that may be joined to a row of *relation* twice.

    Not one whose own join pairs it once, nor those before *relation* where
    its join pairs each of its rows once too: POSITIONAL, or ANY of no side.
    An ASOF join does not: several rows may be paired with the same.
    """
    held = relations(select)
    for join in select.args.get("joins") or []:
        if join.this is relation and (
            (join.args.get("method") or "").upper() == "POSITIONAL"
            or _is_any_inner(join)
        ):
            held = held[next(n for n, r in enumerate(held) if r is relation) :]
    return [r for r in held if r is not relation and not r.meta.get(REPEATS_NONE)]


@contextmanager
def _unmarked(select: exp.Select) -> Iterator[None]:
    """*select* without the marks of :func:`mark_lossy`, for a while."""
    marked = [
        (node, mark)
        for node in select.walk()
        for mark in (_LOSSY, _ROUNDS)
        if node.meta.get(mark)
    ]
    for node, mark in marked:
        del node.meta[mark]
    try:
        yield
    finally:
        for node, mark in marked:
            node.meta[mark] = True


#: On a relation, that its join repeats no row it is joined to.
REPEATS_NONE = "oba_repeats_none"

#: On a relation, that only rows it has none for are kept: all of it is NULL.
UNMATCHED = "oba_unmatched"


def doubled(
    select: exp.Select, relation: exp.Subquery, left: Missing, counted: set[Ref]
) -> str:
    """The table a UNION *relation* returns the rows of twice, beside itself.

    ``orders o JOIN (SELECT order_id, 'a' ... FROM orders UNION SELECT
    order_id, 'b' ... FROM orders) i``: no relationship is between a table
    and itself, so none tells. "" for any other relation.
    """
    if not left or not isinstance(relation.this.unnest(), exp.Union):
        return ""
    name = relation.alias_or_name.lower()
    read = {table.name.lower() for table in relation.find_all(exp.Table)}
    beside = {
        r.name.lower()
        for r in relations(select)
        if isinstance(r, exp.Table)
        and any(of == r.alias_or_name.lower() != name for of, _ in counted)
    }
    return next(iter(read)) if len(read) == 1 and read <= beside else ""


def _left_open(
    select: exp.Select,
    relation: exp.Subquery,
    given: set[str],
    reading: Reading,
    keys_of: KeysOf,
    joined: bool = False,
    lenient: bool = False,
) -> tuple[Missing | None, set[str]]:
    """:func:`_open_to` of one row counted, or with *joined* of one of each
    relation an equality joins to it."""
    name, counted = relation.alias_or_name.lower(), reading.counted
    others = {r.alias_or_name.lower() for r in relations(select)} - {name}
    anchors: list[str | None] = [*sorted({ref[0] for ref in counted} & others)]
    if not anchors:
        if any(ref[0] == name for ref in counted):
            # Only its own values are counted: it repeats none of them
            # (:func:`_repeated_in`: others may).
            return Missing(), given
        anchors = [None]
    keys = _keys_fixed(reading.keys, keys_of, lenient)
    read = _refs(select)
    query = relation.this.unnest()
    constants = {
        output.alias_or_name.lower()
        for output in (query.selects if isinstance(query, exp.Select) else [])
        if value_of(output.unalias()) is not UNKNOWN
    }
    result: Missing | None = Missing()
    all_fixed: set[str] | None = None
    for anchor in anchors:
        required = tests(select, name, anchor)
        if any(value_of(test) in (False, None) for test in required):
            continue  # ON FALSE: no row of it is joined.
        beside = others if anchor is None else {anchor}
        seeds = keys | {ref for ref in read if ref[0] in beside}
        seeds |= {(name, column) for column in given | constants}
        if joined and anchor is not None:
            seeds = _beside(select, seeds, anchor, name)
        known, _ = _known(select, seeds, keys_of, anchor)
        fixed = {column for of, column in known if of == name}
        outside = _told(required, name, known)
        left = missing(relation, fixed, outside, keys_of)
        all_fixed = fixed if all_fixed is None else all_fixed & fixed
        if left is None:
            result = None
        elif result is not None:
            result.columns |= left.columns
            result.certain |= left.certain
    return result, all_fixed or set()


def is_picked(relation: exp.Subquery, outside: list[exp.Expr]) -> bool:
    """Whether a test *outside* reads a window's output of *relation*."""
    query = relation.this
    if not isinstance(query, exp.Select):
        return False
    name = relation.alias_or_name.lower()
    windows = {
        (name, p.alias_or_name.lower()) for p in query.selects if p.find(exp.Window)
    }
    return any(_refs(test) & windows for test in outside)


#: What a SELECT does to the rows of its joins, but for filtering them.
_MODIFIERS = (
    "group",
    "having",
    "distinct",
    "qualify",
    "order",
    "limit",
    "offset",
    "sample",
)


def loosen(
    relation: exp.Subquery, read: set[str], picked: bool, repeated: bool = False
) -> None:
    """Write *relation* as one that keeps the rows of what it reads.

    An output it merges rows for has no value then, and one of a relation
    that groups, de-duplicates or has rows *picked* by a row number is kept
    only if *read* to join by: a measure of it counts once per row it had,
    which those written in no longer show. Not where those are *repeated*
    anyway: what it is worked out of stands for it then.
    """
    query = relation.this
    while isinstance(query, exp.Subquery):
        query = query.this
    while isinstance(query, (exp.Except, exp.Intersect)):
        picked = picked or bool(query.args.get("distinct"))
        query = query.this
        while isinstance(query, exp.Subquery):
            query = query.this
    if isinstance(query, exp.Union):
        query.set("distinct", False)
        for arg in ("order", "limit", "offset"):
            query.set(arg, None)
        # Two queries of one row each make two: neither merges any then.
        for arg in ("this", "expression"):
            leg = exp.Subquery(this=query.args[arg].copy())
            loosen(leg, read, picked, repeated)
            query.set(arg, leg.this)
        relation.set("this", query)
        return
    merges = picked or any(query.args.get(a) for a in ("group", "distinct", "qualify"))

    def written(projection: exp.Expr) -> exp.Expr:
        name, value = projection.alias_or_name, projection.unalias()
        if repeated:
            return exp.alias_(_worked_out_of(value, query), name, quoted=True)
        merged = value.find(exp.AggFunc, exp.Window) is not None
        if merged or (merges and name.lower() not in read):
            value = exp.Null()
        return exp.alias_(value, name, quoted=True)

    outputs = [written(projection) for projection in query.selects]
    query.set("expressions", outputs)
    for arg in _MODIFIERS:
        query.set(arg, None)
    relation.set("this", query)


def _worked_out_of(value: exp.Expr, query: exp.Select) -> exp.Expr:
    """The columns *value* of *query* is worked out of, where it merges rows.

    Of ``COUNT(*)`` one it groups by, else any it reads: it counts its rows.
    """
    if value.find(exp.AggFunc, exp.Window) is None:
        return value
    columns = [c for c in columns_read(value) if c.table]
    if not columns:
        keys = [c for key in group_keys(query) for c in columns_read(key)]
        columns = [c for c in keys or columns_read(query) if c.table][:1]
    if not columns:
        return exp.Null()
    held: exp.Expr = columns[0].copy()
    for column in columns[1:]:
        held = exp.Add(this=held, expression=column.copy())
    return held


def leave_out(counting: list[Reading]) -> None:
    """Write the aggregates no relation repeats what they count as MAX(NULL).

    Where a relation is written in for another aggregate, it repeats the rows
    of these as well, as only those written in show. One inside another that
    is left in, or around one, stays.
    """
    left_in = {
        id(node) for reading in counting if reading.open for node in reading.nodes
    }
    if not left_in:
        return
    for node in {id(n): n for reading in counting for n in reading.nodes}.values():
        within = any(id(part) in left_in for part in node.walk())
        around = node.parent
        while around is not None and not isinstance(around, exp.Query) and not within:
            within = id(around) in left_in
            around = around.parent
        if not within and node.parent is not None:
            node.replace(exp.Max(this=exp.Null()))
