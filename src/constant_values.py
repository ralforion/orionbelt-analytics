# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What an expression of constants is, and what a written list holds.

A row generator repeats a row once per element of its list, and a grouping
merges the repeats that are equal. Both are questions about values, not about
how they are written: ``ABS(-1)`` and ``1`` are one value, two ``uuid()`` are
two. What is not worked out here is :data:`UNKNOWN`.
"""

from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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

#: The longest range written out (:func:`elements`).
_LONGEST_RANGE = 1000

_ARITHMETIC: dict[type[exp.Expr], Callable[[Any, Any], Any]] = {
    exp.Add: lambda a, b: a + b,
    exp.Sub: lambda a, b: a - b,
    exp.Mul: lambda a, b: a * b,
    # The sign of the dividend, as in SQL.
    exp.Mod: lambda a, b: a % b if b else UNKNOWN,
}
_COMPARISONS: dict[type[exp.Expr], Callable[[Any, Any], Any]] = {
    exp.EQ: lambda a, b: a == b,
    exp.NEQ: lambda a, b: a != b,
    exp.GT: lambda a, b: a > b,
    exp.GTE: lambda a, b: a >= b,
    exp.LT: lambda a, b: a < b,
    exp.LTE: lambda a, b: a <= b,
}


def _cast(value: Any, to: exp.DataType) -> Any:
    if value is None:
        return None
    if to.is_type(*exp.DataType.INTEGER_TYPES):
        if isinstance(value, str):
            try:
                value = Decimal(value.strip())
            except InvalidOperation:
                return UNKNOWN
        whole = isinstance(value, Decimal) and value == value.to_integral_value()
        return value if whole else UNKNOWN
    if to.is_type(*exp.DataType.TEXT_TYPES) and not to.expressions:
        if isinstance(value, Decimal):
            whole = value.as_tuple().exponent == 0
            return str(value) if whole else UNKNOWN
        return value if isinstance(value, str) else UNKNOWN
    if to.is_type(*exp.DataType.REAL_TYPES) and isinstance(value, Decimal):
        return value if value == value.to_integral_value() else UNKNOWN
    return UNKNOWN


def value_of(node: exp.Expr) -> Any:
    """The value of *node*: a Decimal, text, a bool, None for NULL, or UNKNOWN."""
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
            return Decimal(node.this)
        except InvalidOperation:
            return UNKNOWN
    if isinstance(node, exp.Cast):
        value = value_of(node.this)
        return value if value is UNKNOWN else _cast(value, node.to)
    if isinstance(node, (exp.And, exp.Or)):
        sides = [value_of(node.this), value_of(node.expression)]
        decides = isinstance(node, exp.Or)
        if any(side is decides for side in sides):
            return decides
        if UNKNOWN in sides:
            return UNKNOWN
        return None if None in sides else not decides
    if isinstance(node, exp.Coalesce):
        for part in (node.this, *node.expressions):
            value = value_of(part)
            if value is not None:
                return value
        return None
    if isinstance(node, (exp.Neg, exp.Abs, exp.Sign, exp.Not, exp.Lower, exp.Upper)):
        return _unary(node, value_of(node.this))
    if type(node) in _ARITHMETIC or type(node) in _COMPARISONS:
        return _binary(node, value_of(node.this), value_of(node.expression))
    return UNKNOWN


def _unary(node: exp.Expr, value: Any) -> Any:
    if value is None or value is UNKNOWN:
        return value
    if isinstance(node, exp.Not):
        return not value if isinstance(value, bool) else UNKNOWN
    if isinstance(node, (exp.Lower, exp.Upper)):
        if not isinstance(value, str) or not value.isascii():
            return UNKNOWN
        return value.lower() if isinstance(node, exp.Lower) else value.upper()
    if not isinstance(value, Decimal):
        return UNKNOWN
    if isinstance(node, exp.Neg):
        return -value
    if isinstance(node, exp.Abs):
        return abs(value)
    return Decimal((value > 0) - (value < 0))


def _binary(node: exp.Expr, left: Any, right: Any) -> Any:
    if left is UNKNOWN or right is UNKNOWN:
        return UNKNOWN
    if left is None or right is None:
        return None
    numbers = isinstance(left, Decimal) and isinstance(right, Decimal)
    if type(node) in _ARITHMETIC:
        return _ARITHMETIC[type(node)](left, right) if numbers else UNKNOWN
    # Text is ordered by a collation, but equal text is equal.
    texts = isinstance(left, str) and isinstance(right, str)
    if numbers or (texts and (left == right or isinstance(node, (exp.EQ, exp.NEQ)))):
        return _COMPARISONS[type(node)](left, right)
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
    return left == right and not is_volatile(left) and not left.find(exp.Anonymous)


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
        return [element.copy() for element in argument.expressions]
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
            return [_number(n) for n in range(int(first), int(last) + 1)]
    return None


def _number(value: int) -> exp.Expr:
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
