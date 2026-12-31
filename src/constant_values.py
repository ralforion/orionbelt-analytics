# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What an expression of constants is, and what a written list holds.

A row generator repeats a row once per element of its list, and a grouping
merges the repeats that are equal. Both are questions about values, not about
how they are written: ``ABS(-1)`` and ``1`` are one value, two ``uuid()`` are
two. What is not worked out here is :data:`UNKNOWN`.
"""

import struct
from collections.abc import Callable, Collection, Iterable, Mapping
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from enum import Enum
from typing import Any

from sqlglot import exp


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


#: The value of an expression that is no constant, or not worked out.
UNKNOWN = _Unknown()

#: Functions that return another value each time they are called.
_VOLATILE = (
    exp.Rand,
    exp.Randn,
    exp.Randstr,
    exp.Uuid,
    exp.Uniform,
    exp.Normal,
    exp.Zipf,
    exp.Seq1,
    exp.Seq2,
    exp.Seq4,
    exp.Seq8,
)
_VOLATILE_NAMES = frozenset(
    {
        "clock_timestamp",
        "generateuuidv4",
        "generateuuidv7",
        "newid",
        "nextval",
        "rand32",
        "rand64",
        "randcanonical",
        "random_bytes",
        "randomuuid",
        "setval",
        "timeofday",
        "uuid_short",
        "uuidv4",
        "uuidv7",
    }
)

#: The longest range written out (:func:`elements`); a longer one is several.
_LONGEST_RANGE = 32

#: The most digits a number is followed with: any type a database may give it
#: holds as many exactly, but FLOAT.
_MOST_DIGITS = 15
_EXACT = Context(prec=60)

#: The largest whole number up to which a FLOAT holds each.
_MOST_IN_SINGLE = 2**24

#: The integer types, by the bits each holds a value in.
_BITS = {
    exp.DataType.Type.TINYINT: 8,
    exp.DataType.Type.SMALLINT: 16,
    exp.DataType.Type.INT: 32,
    exp.DataType.Type.BIGINT: 64,
}

_FLOATS = (exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE)

_ARITHMETIC: dict[type[exp.Expr], Callable[[Any, Any], Any]] = {
    exp.Add: _EXACT.add,
    exp.Sub: _EXACT.subtract,
    exp.Mul: _EXACT.multiply,
    # The sign of the dividend, as in SQL.
    exp.Mod: lambda a, b: _EXACT.remainder(a, b) if b else UNKNOWN,
}
_COMPARISONS: dict[type[exp.Expr], Callable[[Any, Any], Any]] = {
    exp.EQ: lambda a, b: a == b,
    exp.NEQ: lambda a, b: a != b,
    exp.GT: lambda a, b: a > b,
    exp.GTE: lambda a, b: a >= b,
    exp.LT: lambda a, b: a < b,
    exp.LTE: lambda a, b: a <= b,
}


#: On an expression, that its value is not known, whatever is written.
_UNKNOWN_VALUE = "unknown_value"


#: On a number with a point, that the dialect reads it as a DOUBLE.
DOUBLE_NUMBER = "oba_double"


_CONDITIONS: tuple[type[exp.Expr], ...] = (
    exp.Boolean,
    exp.Not,
    exp.And,
    exp.Or,
    exp.Between,
    exp.In,
    exp.Is,
    exp.NullSafeEQ,
    exp.NullSafeNEQ,
    *_COMPARISONS,
)

#: The types of numbers, each after those that are cast to it beside it.
_NUMBERS = ("int", "decimal", "float", "double")
_KINDS: tuple[tuple[Collection[Any], str], ...] = (
    (exp.DataType.INTEGER_TYPES, "int"),
    ((exp.DataType.Type.DECIMAL,), "decimal"),
    ((exp.DataType.Type.FLOAT,), "float"),
    ((exp.DataType.Type.DOUBLE,), "double"),
    ((exp.DataType.Type.BOOLEAN,), "bool"),
    (exp.DataType.TEXT_TYPES, "text"),
    (exp.DataType.TEMPORAL_TYPES, "time"),
)


class _Single(Decimal):
    """A FLOAT: what it is compared or computed with is rounded as it is."""


def _single(value: Decimal) -> _Single:
    """*value* rounded to the 24 bits a FLOAT has."""
    return _Single(struct.unpack("f", struct.pack("f", float(value)))[0])


def kind_of(node: exp.Expr) -> str | None:
    """The type *node* is of whatever it holds, None where it does not say.

    "int", "decimal", "float" (of 24 bits), "double", "bool", "text", "time" or,
    for a bare NULL, "null". A column, or a call that is not known, has none.
    """
    if node.meta.get(_UNKNOWN_VALUE):
        return None
    if isinstance(node, (exp.Paren, exp.Alias, exp.Ordered)):
        return kind_of(node.this)
    # What a bare NULL is computed to is of a type of its own.
    if isinstance(node, (exp.Neg, exp.Abs)):
        kind = kind_of(node.this)
        return kind if kind in _NUMBERS else None
    if isinstance(node, exp.Null):
        return "null"
    if isinstance(node, exp.Literal):
        if node.is_string:
            return "text"
        if node.is_int:
            return "int"
        doubled = node.meta.get(DOUBLE_NUMBER) or "e" in node.this.lower()
        return "double" if doubled else "decimal"
    if isinstance(node, exp.Cast):
        to = node.to.this
        return next((kind for kinds, kind in _KINDS if to in kinds), None)
    if isinstance(node, exp.Sign):
        return "int"
    if isinstance(node, _CONDITIONS):
        return "bool"
    if isinstance(node, (exp.Lower, exp.Upper, exp.Concat)):
        return "text"
    if isinstance(node, exp.DPipe):
        kinds = {kind_of(node.this), kind_of(node.expression)}
        return "text" if "text" in kinds and not kinds & {"null", None} else None
    if type(node) in _ARITHMETIC:
        sides = [node.this, node.expression]
        if "null" in map(kind_of, sides):
            return None
        kind = common_kind(sides)
        return kind if kind in _NUMBERS else None
    if isinstance(node, exp.Coalesce):
        return common_kind([node.this, *node.expressions])
    if isinstance(node, (exp.Case, exp.If)):
        return common_kind([value for _, value in _branches(node)])
    return None


def common_kind(nodes: Iterable[exp.Expr]) -> str | None:
    """The type *nodes* are cast to beside each other, None if not known."""
    kinds = {kind_of(node) for node in nodes} - {"null"}
    if not kinds:
        return "null"
    if len(kinds) == 1:
        return kinds.pop()
    if kinds == {"bool", "int"}:
        return "int"
    if not kinds <= set(_NUMBERS):
        # Text beside a number is read as one, where it is written out.
        return None
    return max((kind for kind in kinds if kind is not None), key=_NUMBERS.index)


def rounds(*nodes: exp.Expr) -> bool:
    """Whether *nodes* may be compared as FLOATs, two of them then as one."""
    return common_kind(nodes) in ("float", None)


class Held(Enum):
    """What a value may be, by how several of them can be equal to one other."""

    #: An integer of 32 bits at most, each of which a DOUBLE holds.
    SMALL = "small"
    #: No FLOAT, DOUBLE nor text.
    EXACT = "exact"
    DOUBLE = "double"
    #: A FLOAT of 32 bits, or of a size not known.
    FLOAT = "float"
    TEXT = "text"
    #: Text cast from numbers of one type: no two texts are one number.
    LABEL = "label"
    #: Not known.
    OPEN = "open"


#: What each column may hold, by its name, lower-cased. Not known without one.
Holding = Mapping[str, frozenset[Held]]

_OPEN = frozenset({Held.OPEN})
_ROUNDED = frozenset({Held.FLOAT, Held.DOUBLE, Held.OPEN})

#: Calls that return one of the values they are given.
_PASSING = (
    exp.Alias,
    exp.AnyValue,
    exp.Filter,
    exp.First,
    exp.FirstValue,
    exp.IgnoreNulls,
    exp.Lag,
    exp.LastValue,
    exp.Last,
    exp.Lead,
    exp.Max,
    exp.Min,
    exp.Nullif,
    exp.Ordered,
    exp.Paren,
    exp.RespectNulls,
    exp.Window,
)
#: Calls and operators that return a whole number, or a time.
_WHOLE_NUMBERS: tuple[type[exp.Expr], ...] = (
    exp.Count,
    exp.CountIf,
    exp.CurrentDate,
    exp.CurrentTimestamp,
    exp.DateAdd,
    exp.DateDiff,
    exp.DateSub,
    exp.DateTrunc,
    exp.Day,
    exp.DenseRank,
    exp.GenerateSeries,
    exp.Length,
    exp.Month,
    exp.Ntile,
    exp.Rank,
    exp.RowNumber,
    exp.Sign,
    exp.TimestampTrunc,
    exp.Year,
    *_CONDITIONS,
)
_TEXTS = (
    exp.Concat,
    exp.DPipe,
    exp.Lower,
    exp.Replace,
    exp.Substring,
    exp.Trim,
    exp.Upper,
)
#: What computes a number of the type of those it is given.
_OF_THEIR_TYPE: tuple[type[exp.Expr], ...] = (
    *_ARITHMETIC,
    exp.IntDiv,
    exp.Neg,
    exp.Abs,
    exp.Sum,
)


def any_of(held: Iterable[frozenset[Held]]) -> frozenset[Held]:
    """What one of several values may be, cast to the type they have in common."""
    each = list(held)
    of = frozenset[Held]().union(*each)
    if len(each) > 1 and Held.LABEL in of:
        # '1' and '1.0' may come of two types.
        of = of - {Held.LABEL} | {Held.TEXT}
    return of


def held_by(node: exp.Expr, columns: Holding) -> frozenset[Held]:
    """What *node* may be; empty for NULL. What is not known here is open."""

    def each(parts: Iterable[exp.Expr]) -> frozenset[Held]:
        return any_of(held_by(part, columns) for part in parts)

    if node.meta.get(_UNKNOWN_VALUE):
        return _OPEN
    if isinstance(node, exp.Column):
        return columns.get(node.name.lower(), _OPEN)
    if isinstance(node, exp.Null):
        return frozenset()
    if isinstance(node, exp.Literal):
        if node.is_int:
            small = abs(int(node.this)) < 2**31
            return frozenset({Held.SMALL if small else Held.EXACT})
        kind = kind_of(node)
        of = {"text": Held.TEXT, "double": Held.DOUBLE}
        return frozenset({of.get(kind or "", Held.EXACT)})
    if isinstance(node, exp.Cast):
        return _cast_holds(kind_of(node), held_by(node.this, columns))
    if isinstance(node, _WHOLE_NUMBERS):
        return frozenset({Held.EXACT})
    if isinstance(node, _TEXTS):
        return frozenset({Held.TEXT})
    if isinstance(node, _PASSING):
        return held_by(node.this, columns)
    if isinstance(node, (*_OF_THEIR_TYPE, exp.Div)):
        sides = each(part for part in (node.this, node.args.get("expression")) if part)
        if not sides <= {Held.SMALL, Held.EXACT, Held.DOUBLE}:
            return frozenset({Held.FLOAT})
        # PostgreSQL divides integers as such; DuckDB makes a DOUBLE of them.
        halved = isinstance(node, exp.Div) and not node.args.get("typed")
        double = halved or Held.DOUBLE in sides
        return frozenset({Held.DOUBLE if double else Held.EXACT})
    if isinstance(node, (exp.Coalesce, exp.Greatest, exp.Least)):
        return each([node.this, *node.expressions])
    if isinstance(node, (exp.Case, exp.If)):
        return each(value for _, value in _branches(node))
    if isinstance(node, exp.Array):
        return each(node.expressions)
    if isinstance(node, exp.Unnest) and len(node.expressions) == 1:
        return held_by(node.expressions[0], columns)
    if type(node) is exp.Explode and not node.expressions:
        return held_by(node.this, columns)
    if isinstance(node, exp.ExplodingGenerateSeries):
        return frozenset({Held.EXACT})
    if isinstance(node, exp.Subquery):
        return held_by(node.this, columns)
    if isinstance(node, exp.Select) and len(node.selects) == 1:
        return held_by(node.selects[0], columns)
    return _OPEN


def _cast_holds(kind: str | None, of: frozenset[Held]) -> frozenset[Held]:
    """What a cast to *kind* may be, of a value that may be *of*."""
    if kind is None:
        return _OPEN
    if kind in ("float", "double"):
        return frozenset({Held.DOUBLE if kind == "double" else Held.FLOAT})
    if kind == "text":
        label = of <= {Held.SMALL, Held.EXACT, Held.LABEL}
        return frozenset({Held.LABEL if label else Held.TEXT})
    return frozenset({Held.EXACT})


def may_round(node: exp.Expr, exact: Collection[str]) -> bool:
    """Whether what is compared with *node* may be rounded for it.

    *exact* are the columns that hold no FLOAT nor DOUBLE, lower-cased.
    """
    columns = dict.fromkeys(exact, frozenset({Held.EXACT}))
    return bool(held_by(node, columns) & _ROUNDED)


def are_one_to(node: exp.Expr, other: exp.Expr, columns: Holding) -> bool:
    """Whether two values of *node* may both be equal to one of *other*.

    To a FLOAT, and text to a number: both ``'1'`` and ``'01'`` are 1.
    """
    of, to = held_by(node, columns), held_by(other, columns)
    if to <= {Held.DOUBLE, Held.SMALL, Held.EXACT} and of <= {Held.SMALL}:
        return False
    if to & _ROUNDED:
        return True
    return not to <= {Held.TEXT, Held.LABEL} and bool(of & {Held.TEXT, Held.OPEN})


def _branches(node: exp.Expr) -> list[tuple[exp.Expr | None, exp.Expr]]:
    """What a CASE or IF returns, each with its condition, None for the rest."""
    if isinstance(node, exp.Case):
        found = [(when.this, when.args["true"]) for when in node.args.get("ifs") or []]
        default = node.args.get("default")
    else:
        found, default = [(node.this, node.args["true"])], node.args.get("false")
    return [*found, (None, default if default is not None else exp.Null())]


def _chosen(node: exp.Expr) -> Any:
    """The value of a CASE or IF, as the type its branches are cast to."""
    of = node.this if isinstance(node, exp.Case) else None
    for condition, value in _branches(node):
        passes: Any = True
        if condition is None:
            pass
        elif of is None:
            passes = _truth(value_of(condition))
        else:
            by = rounds(of, condition)
            passes = _compared(exp.EQ, value_of(of), value_of(condition), by)
        if passes is UNKNOWN:
            return UNKNOWN
        if passes:
            return _as_kind(value, kind_of(node))
    return None


def _as_kind(node: exp.Expr, kind: str | None) -> Any:
    """The value of *node* where what is beside it makes it one of *kind*."""
    value = value_of(node)
    if value is None or value is UNKNOWN or kind_of(node) == kind:
        return UNKNOWN if kind is None else value
    if kind == "float":
        return _cast(value, exp.DataType.build("float"), False, False)
    if kind == "double":
        return _cast(value, exp.DataType.build("double"), False, False)
    if kind in ("int", "decimal"):
        return Decimal(value)
    return UNKNOWN


def _is_whole(value: Decimal) -> bool:
    return bool(value == value.to_integral_value())


def _number(value: Any) -> Any:
    """*value*, if it is a number each type holds exactly."""
    if not isinstance(value, Decimal):
        return value
    if not value.is_finite():
        return UNKNOWN
    value = value.normalize(_EXACT)
    digits, exponent = value.as_tuple().digits, value.as_tuple().exponent
    whole = len(digits) + max(int(exponent), 0)
    return UNKNOWN if max(whole, -int(exponent)) > _MOST_DIGITS else value


def _truth(value: Any) -> Any:
    """*value* where a condition is read: a number but 0 is true."""
    if isinstance(value, Decimal):
        return bool(value)
    return UNKNOWN if isinstance(value, str) else value


def _cast(value: Any, to: exp.DataType, tries: bool, whole_text: bool) -> Any:
    """*value* cast; one that does not fit is NULL where the cast *tries*."""
    if value is None or value is UNKNOWN:
        return value
    if to.is_type(exp.DataType.Type.BOOLEAN):
        if isinstance(value, str):
            return {"true": True, "false": False}.get(value.lower(), UNKNOWN)
        return _truth(value)
    if to.this in _BITS:
        if isinstance(value, bool):
            value = Decimal(value)
        if isinstance(value, str):
            text = value.strip(" ")
            digits = text[1:] if text[:1] in ("+", "-") else text
            if not (digits.isascii() and digits.isdigit()):
                return UNKNOWN
            value = _number(Decimal(text))
        if value is UNKNOWN or not _is_whole(value):
            return UNKNOWN
        value = Decimal(value)
        most = 2 ** (_BITS[to.this] - 1)
        if -most <= value < most:
            return value
        return None if tries else UNKNOWN
    if to.is_type("text", "varchar") and not to.expressions:
        if isinstance(value, str):
            return value
        # A number is written as its type is: 1.0 where it is a DOUBLE.
        return str(int(value)) if whole_text else UNKNOWN
    if to.this in _FLOATS and isinstance(value, Decimal):
        if not _is_whole(value):
            return UNKNOWN
        single = to.is_type(exp.DataType.Type.FLOAT)
        return _single(value) if single else Decimal(value)
    return UNKNOWN


def value_of(node: exp.Expr) -> Any:
    """The value of *node*: a Decimal, text, a bool, None for NULL, or UNKNOWN."""
    if node.meta.get(_UNKNOWN_VALUE):
        return UNKNOWN
    if isinstance(node, (exp.Paren, exp.Alias, exp.Ordered)):
        return value_of(node.this)
    if isinstance(node, exp.Null):
        return None
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        try:
            return _number(Decimal(node.this))
        except InvalidOperation:
            return UNKNOWN
    if isinstance(node, exp.Cast):
        tries = isinstance(node, exp.TryCast)
        return _cast(value_of(node.this), node.to, tries, kind_of(node.this) == "int")
    if isinstance(node, (exp.And, exp.Or)):
        sides = [_truth(value_of(side)) for side in (node.this, node.expression)]
        decides = isinstance(node, exp.Or)
        if any(side is decides for side in sides):
            return decides
        if UNKNOWN in sides:
            return UNKNOWN
        return None if None in sides else not decides
    if isinstance(node, exp.Coalesce):
        for part in (node.this, *node.expressions):
            if value_of(part) is not None:
                return _as_kind(part, kind_of(node))
        return None
    if isinstance(node, (exp.Case, exp.If)):
        return _chosen(node)
    if isinstance(node, (exp.DPipe, exp.Concat)):
        return _joined(node)
    if isinstance(node, exp.Between):
        parts = [node.args[arg] for arg in ("this", "low", "high")]
        value, low, high = map(value_of, parts)
        by = rounds(*parts)
        sides = [
            _compared(exp.GTE, value, low, by),
            _compared(exp.LTE, value, high, by),
        ]
        if False in sides:
            return False
        return UNKNOWN if UNKNOWN in sides else None if None in sides else True
    if isinstance(node, exp.In) and node.expressions and not node.args.get("query"):
        return _any_equal(node)
    if isinstance(node, exp.Is) and isinstance(node.expression, exp.Null):
        value = value_of(node.this)
        return value if value is UNKNOWN else value is None
    if isinstance(node, (exp.Neg, exp.Abs, exp.Sign, exp.Not, exp.Lower, exp.Upper)):
        return _unary(node, value_of(node.this))
    if isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ)):
        left, right = value_of(node.this), value_of(node.expression)
        if left is UNKNOWN or right is UNKNOWN:
            return UNKNOWN
        equal: Any = left is right
        if left is not None and right is not None:
            by = rounds(node.this, node.expression)
            equal = _compared(exp.EQ, left, right, by)
        if equal is UNKNOWN or isinstance(node, exp.NullSafeEQ):
            return equal
        return not equal
    if type(node) in _ARITHMETIC or type(node) in _COMPARISONS:
        return _binary(node, value_of(node.this), value_of(node.expression))
    return UNKNOWN


def _any_equal(node: exp.In) -> Any:
    """The value of ``x IN (a, b)``, all cast to one type."""
    value, by = value_of(node.this), rounds(node.this, *node.expressions)
    found = [_compared(exp.EQ, value, value_of(o), by) for o in node.expressions]
    if True in found:
        return True
    if UNKNOWN in found:
        return UNKNOWN
    return None if None in found else False


def _joined(node: exp.Expr) -> Any:
    """The value of ``a || b`` or ``CONCAT(a, b)``."""
    joins = isinstance(node, exp.Concat)
    parts = node.expressions if joins else [node.this, node.expression]
    values = [value_of(part) for part in parts]
    if joins and node.args.get("coalesce"):
        values = ["" if value is None else value for value in values]
    if not all(value is None or isinstance(value, str) for value in values):
        return UNKNOWN
    return None if None in values else "".join(values)


def _unary(node: exp.Expr, value: Any) -> Any:
    if value is None or value is UNKNOWN:
        return value
    if isinstance(node, exp.Not):
        value = _truth(value)
        return value if value is UNKNOWN else not value
    if isinstance(node, (exp.Lower, exp.Upper)):
        if not isinstance(value, str) or not value.isascii():
            return UNKNOWN
        return value.lower() if isinstance(node, exp.Lower) else value.upper()
    if not isinstance(value, Decimal):
        return UNKNOWN
    if isinstance(node, exp.Neg):
        return type(value)(-value)
    if isinstance(node, exp.Abs):
        return type(value)(abs(value))
    return Decimal((value > 0) - (value < 0))


def _binary(node: exp.Expr, left: Any, right: Any) -> Any:
    if left is UNKNOWN or right is UNKNOWN:
        return UNKNOWN
    if left is None or right is None:
        return None
    if type(node) in _COMPARISONS:
        by = rounds(node.this, node.expression)
        return _compared(type(node), left, right, by)
    # A fraction may be a DOUBLE, and 0.1 + 0.2 then not 0.3.
    if all(type(value) is Decimal and _is_whole(value) for value in (left, right)):
        return _number(_ARITHMETIC[type(node)](left, right))
    return UNKNOWN


def _compared(kind: type[exp.Expr], left: Any, right: Any, by_float: bool) -> Any:
    """How two values compare; as FLOATs, only if the rounding does not matter."""
    if left is UNKNOWN or right is UNKNOWN:
        return UNKNOWN
    if left is None or right is None:
        return None
    compare = _COMPARISONS[kind]
    if not isinstance(left, str) and not isinstance(right, str):
        # TRUE is 1.
        left, right = (Decimal(v) if isinstance(v, bool) else v for v in (left, right))
        found = compare(left, right)
        if by_float and compare(_single(left), _single(right)) != found:
            return UNKNOWN
        return found
    if left == right and kind in (exp.EQ, exp.NEQ):
        return kind is exp.EQ
    # Whether other text is equal, and what comes first, a collation says.
    return UNKNOWN


def is_volatile_call(node: exp.Expr) -> bool:
    """Whether *node* is a call that returns another value each time."""
    return isinstance(node, _VOLATILE) or (
        isinstance(node, exp.Anonymous) and node.name.lower() in _VOLATILE_NAMES
    )


def is_volatile(node: exp.Expr) -> bool:
    """Whether *node* holds a call that returns another value each time."""
    return any(is_volatile_call(call) for call in node.walk())


def same_value(left: exp.Expr, right: exp.Expr, windowed: bool = False) -> bool:
    """Whether two expressions over one row are known to be one value.

    Constants by their value; anything else where it is written the same and
    calls no function that may return another value. A window's value is another
    one in each row it is computed for: *windowed* says both read one of them.
    """
    a, b = value_of(left), value_of(right)
    if a is not UNKNOWN and b is not UNKNOWN:
        return type(a) is type(b) and bool(a == b)
    return left == right and not any(
        is_volatile_call(part)
        or isinstance(part, exp.Anonymous)
        or (isinstance(part, exp.Window) and not windowed)
        or part.meta.get(_UNKNOWN_VALUE)
        for side in (left, right)
        for part in side.walk()
    )


def other_value(
    left: exp.Expr, right: exp.Expr, exact: Collection[str], rounded: bool
) -> bool:
    """Whether two expressions over one row are known to be two values.

    Two constants, or a column and a number more or less: ``x + 1``.

    Args:
        left: One expression.
        right: The other.
        exact: The columns that hold an exact number in this row, lower-cased.
            In another ``x`` and ``x + 1`` may be one: both NULL, or a FLOAT.
        rounded: Whether they may be compared with a FLOAT, and be one value to it.
    """
    a, b = value_of(left), value_of(right)
    if a is not UNKNOWN and b is not UNKNOWN:
        if a is None or b is None:
            # A value of its own to a grouping, and no match to a join.
            return a is not b
        return _compared(exp.EQ, a, b, rounded) is False
    (base, more), (other, by) = offset(left), offset(right)
    return (
        not rounded
        and more != by
        and isinstance(base, exp.Column)
        and base.name.lower() in exact
        and same_value(base, other)
    )


def offset(node: exp.Expr) -> tuple[exp.Expr, Decimal]:
    """*node* as an expression and the whole number added to it."""
    node = node.unnest()
    if isinstance(node, (exp.Add, exp.Sub)) and kind_of(node.expression) == "int":
        by = value_of(node.expression)
        if isinstance(by, Decimal) and not node.meta.get(_UNKNOWN_VALUE):
            return node.this.unnest(), -by if isinstance(node, exp.Sub) else by
    return node, Decimal(0)


def _of_one_type(held: list[exp.Expr]) -> list[exp.Expr]:
    """The elements of a list, each as the one type they are cast to makes it.

    ``[16777216::FLOAT, 16777217]`` holds one number twice. Where the type is
    not known, only that they are one expression, or small integers, is.
    """
    kind = common_kind(held)
    if len(held) < 2 or kind not in ("float", None):
        return held
    if kind == "float":
        held = [
            element if kind_of(element) == kind else exp.cast(element, "float")
            for element in held
        ]
    values = [value_of(element) for element in held]
    open_ = [e for e, value in zip(held, values, strict=True) if value is UNKNOWN]
    if kind is None and not open_ and all(isinstance(value, str) for value in values):
        return held
    bases = [offset(element)[0] for element in open_]
    alone = kind is None and all(base == bases[0] for base in bases)
    for element, value in zip(held, values, strict=True):
        if value is None or value is UNKNOWN or kind == "float":
            continue
        small = kind_of(element) == "int" and abs(value) <= _MOST_IN_SINGLE
        alone = alone and small
        if not small:
            element.meta[_UNKNOWN_VALUE] = True
    if not alone:
        # x and x + 1 are one FLOAT.
        for element in open_:
            if offset(element)[1]:
                element.meta[_UNKNOWN_VALUE] = True
    return held


def span(argument: exp.Expr) -> tuple[int, int] | None:
    """The first and last integer of a written range, however long it is."""
    while isinstance(argument, exp.Paren):
        argument = argument.this
    if not isinstance(argument, exp.GenerateSeries) or argument.args.get("step"):
        return None
    start, end = argument.args.get("start"), argument.args.get("end")
    first = value_of(start) if start is not None else UNKNOWN
    last = value_of(end) if end is not None else UNKNOWN
    if not isinstance(first, Decimal) or not isinstance(last, Decimal):
        return None
    if not _is_whole(first) or not _is_whole(last):
        return None
    return int(first), int(last) - bool(argument.args.get("is_end_exclusive"))


def list_size(argument: exp.Expr) -> int | None:
    """How many values a list or range is written to hold, None if not known.

    Nor for a list TRY_CAST makes NULL of: one of another size than asked for.
    """
    if isinstance(argument, exp.Paren):
        return list_size(argument.this)
    if isinstance(argument, exp.Cast):
        size = list_size(argument.this)
        fixed = argument.to.args.get("values")
        if size is None or not isinstance(argument, exp.TryCast) or not fixed:
            return size
        return size if [value_of(value) for value in fixed] == [size] else None
    if not isinstance(argument, exp.GenerateSeries):
        held = elements(argument)
        return None if held is None else len(held)
    given = argument.args
    step = value_of(given["step"]) if given.get("step") else Decimal(1)
    start, end = (
        value_of(given[at]) if given.get(at) else UNKNOWN for at in ("start", "end")
    )
    if (
        not isinstance(start, Decimal)
        or not isinstance(end, Decimal)
        or not isinstance(step, Decimal)
        or not all(map(_is_whole, (start, end, step)))
        or not step
    ):
        return None
    # range(1, 0, -1) holds 1.
    along, past = int(end) - int(start), int(step)
    if given.get("is_end_exclusive"):
        return max(-(-along // past), 0)
    return max(along // past + 1, 0)


def is_told_apart(series: exp.Expr) -> bool:
    """Whether a FLOAT holds each value of a range, or they are no numbers."""
    held = span(series)
    if held is not None:
        return max(map(abs, held)) <= _MOST_IN_SINGLE
    bounds = [series.args.get(arg) for arg in ("start", "end")]
    return isinstance(series.args.get("step"), exp.Interval) or any(
        bound is not None and kind_of(bound) == "time" for bound in bounds
    )


def elements(argument: exp.Expr) -> list[exp.Expr] | None:
    """What a list is written to hold, or None where that is not written.

    ``[a, b]``, in parentheses or cast to a list (``[a]::INT[]``, each element
    then cast), nothing for NULL, and a range of two integers. A comprehension
    (``[x FOR x IN range(n)]``), a star and a query are written as one element
    and hold any number.
    """
    if isinstance(argument, exp.Paren):
        return elements(argument.this)
    if isinstance(argument, exp.Null):
        return []
    if isinstance(argument, exp.Array):
        if any(
            # ARRAY(VALUES (1), (2)) and ARRAY((SELECT 1) LIMIT 0) are read so.
            not isinstance(e, exp.Condition)
            or isinstance(e, exp.Comprehension)
            or e.is_star
            or e.find(exp.Query, exp.Columns)
            for e in argument.expressions
        ):
            return None
        return _of_one_type([element.copy() for element in argument.expressions])
    if isinstance(argument, exp.Cast):
        held, to = elements(argument.this), argument.to
        if not held:
            return held
        if isinstance(argument, exp.TryCast) and to.args.get("values"):
            fixed = [value_of(value) for value in to.args["values"]]
            if fixed != [len(held)]:
                return None  # NULL.
        if not to.is_type(exp.DataType.Type.ARRAY) or len(to.expressions) != 1:
            return None
        kind = type(argument)
        return [kind(this=e, to=to.expressions[0].copy()) for e in held]
    held_in = span(argument)
    if held_in is not None and held_in[1] - held_in[0] < _LONGEST_RANGE:
        return [literal(n) for n in range(held_in[0], held_in[1] + 1)]
    return None


def unknown_value(node: exp.Expr | None = None) -> exp.Expr:
    """*node*, or a constant, marked as one whose value is not known."""
    held = node if node is not None else exp.Literal.string("")
    held.meta[_UNKNOWN_VALUE] = True
    return held


def literal(value: int) -> exp.Expr:
    """*value* as it is written."""
    return exp.Literal.number(value)


def limited_by(query: exp.Expr) -> list[exp.Expr]:
    """What ClickHouse's ``LIMIT 1 BY a, b`` keeps a row of each of.

    sqlglot holds them with the OFFSET, if there is one.
    """
    held = (query.args.get("limit"), query.args.get("offset"))
    return [key for clause in held if clause is not None for key in clause.expressions]


def row_limit(query: exp.Expr, each: bool = False) -> int | None:
    """How many rows the LIMIT or FETCH of *query* states, None if none is known.

    Not ``LIMIT 1%`` nor ``WITH TIES``: how many that is depends on the rows;
    nor, but for *each* value of its keys, ``LIMIT 1 BY``.
    """
    limit = query.args.get("limit")
    if limit is None or (not each and limited_by(query)):
        return None
    options = limit.args.get("limit_options")
    if options is not None and (
        options.args.get("percent") or options.args.get("with_ties")
    ):
        return None
    if isinstance(limit, exp.Fetch):
        count = limit.args.get("count") or exp.Literal.number(1)
    else:
        count = limit.args.get("expression")
    value = value_of(count) if count is not None else UNKNOWN
    if isinstance(value, str) and value.strip().isdigit():
        value = Decimal(value.strip())
    if not isinstance(value, Decimal):
        return None
    return int(value.to_integral_value(ROUND_HALF_UP))
