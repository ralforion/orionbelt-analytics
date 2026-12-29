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
from collections.abc import Callable, Collection
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation
from typing import Any

from sqlglot import exp


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


#: The value of an expression that is no constant, or not worked out.
UNKNOWN = _Unknown()

#: Functions that return another value each time they are called.
_VOLATILE = (exp.Rand, exp.Randn, exp.Uuid)
_VOLATILE_NAMES = frozenset(
    {"nextval", "generateuuidv4", "generateuuidv7", "uuidv4", "uuidv7", "randomuuid"}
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


class _Single(Decimal):
    """A FLOAT: what it is compared or computed with is rounded as it is."""


def _single(value: Decimal) -> _Single:
    """*value* rounded to the 24 bits a FLOAT has."""
    return _Single(struct.unpack("f", struct.pack("f", float(value)))[0])


def _is_float(node: exp.Expr) -> bool:
    """Whether *node* casts anything to FLOAT: a NULL is one of a type too."""
    return any(
        cast.to.find(exp.DataType) is not None
        and any(
            kind.this == exp.DataType.Type.FLOAT
            for kind in cast.to.find_all(exp.DataType)
        )
        for cast in node.find_all(exp.Cast)
    )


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


def _is_integer(node: exp.Expr) -> bool:
    """Whether *node* is written as an integer, or cast to one."""
    if isinstance(node, (exp.Paren, exp.Neg)):
        return _is_integer(node.this)
    if isinstance(node, exp.Cast):
        return node.to.this in _BITS
    return isinstance(node, exp.Literal) and node.is_int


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
        return _cast(value_of(node.this), node.to, tries, _is_integer(node.this))
    if isinstance(node, (exp.And, exp.Or)):
        sides = [_truth(value_of(side)) for side in (node.this, node.expression)]
        decides = isinstance(node, exp.Or)
        if any(side is decides for side in sides):
            return decides
        if UNKNOWN in sides:
            return UNKNOWN
        return None if None in sides else not decides
    if isinstance(node, exp.Coalesce):
        values = [value_of(part) for part in (node.this, *node.expressions)]
        held = [value for value in values if value is not None]
        if len({type(value) for value in held}) > 1 or (
            _is_float(node) and not any(isinstance(v, _Single) for v in held)
        ):
            # Cast to one type.
            return UNKNOWN
        return held[0] if held else None
    if isinstance(node, exp.Between):
        value, low, high = (value_of(node.args[arg]) for arg in ("this", "low", "high"))
        rounds = _is_float(node)
        sides = [
            _compared(exp.GTE, value, low, rounds),
            _compared(exp.LTE, value, high, rounds),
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
            equal = _compared(exp.EQ, left, right, _is_float(node))
        if equal is UNKNOWN or isinstance(node, exp.NullSafeEQ):
            return equal
        return not equal
    if type(node) in _ARITHMETIC or type(node) in _COMPARISONS:
        return _binary(node, value_of(node.this), value_of(node.expression))
    return UNKNOWN


def _any_equal(node: exp.In) -> Any:
    """The value of ``x IN (a, b)``, all cast to one type."""
    value, rounds = value_of(node.this), _is_float(node)
    found = [_compared(exp.EQ, value, value_of(o), rounds) for o in node.expressions]
    if True in found:
        return True
    if UNKNOWN in found:
        return UNKNOWN
    return None if None in found else False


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
        return _compared(type(node), left, right, _is_float(node))
    # A fraction may be a DOUBLE, and 0.1 + 0.2 then not 0.3.
    if all(type(value) is Decimal and _is_whole(value) for value in (left, right)):
        return _number(_ARITHMETIC[type(node)](left, right))
    return UNKNOWN


def _compared(kind: type[exp.Expr], left: Any, right: Any, rounds: bool) -> Any:
    """How two values compare; where one *rounds*, only if it does not matter."""
    if left is UNKNOWN or right is UNKNOWN:
        return UNKNOWN
    if left is None or right is None:
        return None
    compare = _COMPARISONS[kind]
    if not isinstance(left, str) and not isinstance(right, str):
        # TRUE is 1.
        left, right = (Decimal(v) if isinstance(v, bool) else v for v in (left, right))
        found = compare(left, right)
        if rounds and compare(_single(left), _single(right)) != found:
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


def same_value(left: exp.Expr, right: exp.Expr) -> bool:
    """Whether two expressions over one row are known to be one value.

    Constants by their value; anything else where it is written the same and
    calls no function that may return another value.
    """
    a, b = value_of(left), value_of(right)
    if a is not UNKNOWN and b is not UNKNOWN:
        return type(a) is type(b) and bool(a == b)
    return left == right and not any(
        is_volatile_call(part)
        # A window's value is another one in each row it is computed for.
        or isinstance(part, (exp.Anonymous, exp.Window))
        or part.meta.get(_UNKNOWN_VALUE)
        for side in (left, right)
        for part in side.walk()
    )


def other_value(
    left: exp.Expr, right: exp.Expr, exact: Collection[str], rounds: bool
) -> bool:
    """Whether two expressions over one row are known to be two values.

    Two constants, or a column and a number more or less: ``x + 1``.

    Args:
        left: One expression.
        right: The other.
        exact: The columns that hold an exact number in this row, lower-cased.
            In another ``x`` and ``x + 1`` may be one: both NULL, or a FLOAT.
        rounds: Whether they may be compared with a FLOAT, and be one value to it.
    """
    a, b = value_of(left), value_of(right)
    if a is not UNKNOWN and b is not UNKNOWN:
        if a is None or b is None:
            # A value of its own to a grouping, and no match to a join.
            return a is not b
        return _compared(exp.EQ, a, b, rounds) is False
    (base, more), (other, by) = _offset(left), _offset(right)
    return (
        more != by
        and isinstance(base, exp.Column)
        and base.name.lower() in exact
        and same_value(base, other)
    )


def _offset(node: exp.Expr) -> tuple[exp.Expr, Decimal]:
    """*node* as an expression and the whole number added to it."""
    node = node.unnest()
    if isinstance(node, (exp.Add, exp.Sub)) and _is_integer(node.expression):
        by = value_of(node.expression)
        if isinstance(by, Decimal) and not node.meta.get(_UNKNOWN_VALUE):
            return node.this.unnest(), -by if isinstance(node, exp.Sub) else by
    return node, Decimal(0)


def _of_one_type(held: list[exp.Expr]) -> list[exp.Expr]:
    """The elements of a list, each as the one type they are cast to makes it.

    ``[16777216::FLOAT, 16777217]`` holds one number twice. Where the type is
    not known, only that they are one expression, or small integers, is.
    """
    values = [value_of(element) for element in held]
    if len(held) < 2 or all(isinstance(value, (str, type(None))) for value in values):
        return held
    open_ = [e for e, value in zip(held, values, strict=True) if value is UNKNOWN]
    if not open_:
        if not any(map(_is_float, held)):
            return held
        double = any(
            cast.to.is_type(exp.DataType.Type.DOUBLE)
            for element in held
            for cast in element.find_all(exp.Cast)
        ) or any(
            "e" in number.this.lower()
            for element in held
            for number in element.find_all(exp.Literal)
            if not number.is_string
        )
        return held if double else [exp.cast(element, "float") for element in held]
    bases = [_offset(element)[0] for element in open_]
    alone = all(base == bases[0] for base in bases)
    for element, value in zip(held, values, strict=True):
        small = _is_integer(element) and abs(value) <= _MOST_IN_SINGLE
        alone = alone and (value is None or value is UNKNOWN or small)
        if value is not None and value is not UNKNOWN and not small:
            element.meta[_UNKNOWN_VALUE] = True
    if not alone or any(map(_is_float, held)):
        # x and x + 1 are one FLOAT.
        for element in open_:
            if _offset(element)[1]:
                element.meta[_UNKNOWN_VALUE] = True
    return held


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
            isinstance(e, exp.Comprehension)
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
        if not to.is_type(exp.DataType.Type.ARRAY) or len(to.expressions) != 1:
            return None
        kind = type(argument)
        return [kind(this=e, to=to.expressions[0].copy()) for e in held]
    if isinstance(argument, exp.GenerateSeries) and not argument.args.get("step"):
        start, end = argument.args.get("start"), argument.args.get("end")
        first = value_of(start) if start is not None else UNKNOWN
        last = value_of(end) if end is not None else UNKNOWN
        if not isinstance(first, Decimal) or not isinstance(last, Decimal):
            return None
        last -= bool(argument.args.get("is_end_exclusive"))
        if first == int(first) and last == int(last) and last - first < _LONGEST_RANGE:
            return [_literal(n) for n in range(int(first), int(last) + 1)]
    return None


def _literal(value: int) -> exp.Expr:
    return exp.Literal.number(value)


def row_limit(query: exp.Expr) -> int | None:
    """How many rows the LIMIT or FETCH of *query* states, None if none is known.

    Not ``LIMIT 1%`` nor ``WITH TIES``: how many that is depends on the rows.
    """
    limit = query.args.get("limit")
    if limit is None:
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
