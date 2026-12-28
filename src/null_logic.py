# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Whether a condition can hold where some columns are NULL.

A ``UNIQUE`` column may hold several NULLs. ``c.code = o.code`` pairs none of
them, but ``c.code IS NOT DISTINCT FROM o.code`` pairs them all, and so does
``COALESCE(c.code, '') = COALESCE(o.code, '')`` or an ``OR`` of two ``IS
NULL`` -- unless something beside it, ``c.code IS NOT NULL`` or ``o.code =
'a'``, holds for no NULL. ``COALESCE(c.code, o.code) = o.code`` pairs them all
with a row that holds a code. SQL's three-valued logic answers for every spelling.
"""

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from itertools import product

from sqlglot import exp

#: What an expression may be: NULL, true, false, or another value -- one a
#: query states goes by its text (:func:`stated`).
_NULL, _TRUE, _FALSE, _OTHER = "null", "true", "false", "other"
_Values = frozenset[str]
_ANY: _Values = frozenset({_NULL, _TRUE, _FALSE, _OTHER})
_NOTHING: _Values = frozenset({_NULL})
_BOOLEAN: _Values = frozenset({_TRUE, _FALSE})

#: Whether a column is taken to be NULL, or None where that is not known; or
#: the only values it may have, each as :func:`stated` gives it.
_IsNull = Callable[[exp.Column], bool | Collection[str] | None]

#: Tests of two values that are NULL where either is.
_STRICT_TESTS = (
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.ILike,
    exp.SimilarTo,
)
#: Values that are NULL where their first operand is, in every dialect. Not
#: CONCAT, nor ``||``: some databases read a NULL in it as an empty text.
_STRICT_VALUES = (
    exp.Cast,
    exp.Collate,
    exp.Lower,
    exp.Upper,
    exp.Trim,
    exp.Length,
    exp.Abs,
    exp.Neg,
    exp.Substring,
    exp.Nullif,
)
#: Values that are NULL where either operand is.
_STRICT_PAIRS = (exp.Add, exp.Sub, exp.Mul, exp.Div)


#: Databases in which a number too large for a type fails its cast.
_FAILING_CASTS = frozenset({"duckdb", "postgres", "snowflake", "bigquery"})

#: Databases in which one too large for a BIGINT becomes another number.
_WRAPPING_CASTS = frozenset({"clickhouse", "mysql"})


@dataclass(frozen=True)
class _Row:
    """What is taken of the row a condition is read for (:func:`may_hold`)."""

    is_null: _IsNull
    dialect: str
    kind: str

    def holds_value(self, node: exp.Expr | None) -> bool:
        """Whether *node* is a column taken not to be NULL."""
        node = node.unnest() if isinstance(node, exp.Paren) else node
        return isinstance(node, exp.Column) and self.is_null(node) not in (None, True)


def stated(node: exp.Expr) -> str | None:
    """The text a literal states, distinct from true, false and NULL.

    Not a number: two may be one in the type they are compared in, as
    16777216 and 16777217 are in a ``REAL``.
    """
    return f"={node.this}" if isinstance(node, exp.Literal) and node.is_string else None


def _differ(left: str, right: str) -> bool:
    """Whether two texts are certain to be unequal under any collation.

    One may ignore case, spaces and punctuation, and read digits as numbers.
    """
    if _OTHER in (left, right) or not (left.isascii() and right.isascii()):
        return False
    one, two = (
        re.sub(r"0+(?=\d)", "", re.sub(r"[^a-z0-9]", "", text.casefold()))
        for text in (left, right)
    )
    return one != two


def _unstated(values: _Values) -> _Values:
    """*values* with no text known: they may be read as another type."""
    known = values & {_NULL, _TRUE, _FALSE}
    return known if known == values else known | {_OTHER}


def _truth(values: _Values) -> _Values:
    """*values* read as a condition: a number is either true or false."""
    known = values & {_NULL, _TRUE, _FALSE}
    return known if known == values else known | _BOOLEAN


def _negated(values: _Values) -> _Values:
    swap = {_TRUE: _FALSE, _FALSE: _TRUE}
    return frozenset(swap.get(value, value) for value in _truth(values))


def _equal(left: _Values, right: _Values, null_safe: bool) -> _Values:
    """What ``left = right`` may be, or ``left IS NOT DISTINCT FROM right``."""
    found: set[str] = set()
    for a, b in product(left, right):
        if _NULL in (a, b):
            found.add((_TRUE if a == b else _FALSE) if null_safe else _NULL)
        elif {a, b} <= _BOOLEAN:
            found.add(_TRUE if a == b else _FALSE)
        elif not {a, b} & _BOOLEAN and _differ(a, b):
            found.add(_FALSE)
        else:
            found |= _BOOLEAN
    return frozenset(found)


def _connected(parts: list[_Values], decides: str) -> _Values:
    """AND of *parts*, which false *decides*, or OR, which true does."""
    other = _TRUE if decides == _FALSE else _FALSE
    found: set[str] = set()
    if any(decides in part for part in parts):
        found.add(decides)
    rest = [part - {decides} for part in parts]
    if all(rest):
        if any(_NULL in part for part in rest):
            found.add(_NULL)
        if all(other in part for part in rest):
            found.add(other)
    return frozenset(found)


def _values(node: exp.Expr | None, row: _Row) -> _Values:
    """What *node* may be where its columns are as *row* says.

    Any value where that is not certain, so that nothing is ruled out wrongly.
    """

    def read(part: exp.Expr | None) -> _Values:
        return _values(part, row)

    if isinstance(node, exp.Paren):
        return read(node.this)
    if isinstance(node, exp.Column):
        null = row.is_null(node)
        if null is None:
            return _ANY
        if isinstance(null, bool):
            return _NOTHING if null else _ANY - _NOTHING
        return frozenset(null)
    if isinstance(node, exp.Null):
        return _NOTHING
    if isinstance(node, exp.Boolean):
        return frozenset({_TRUE if node.this else _FALSE})
    if node is not None and (value := stated(node)):
        return frozenset({value})
    if isinstance(node, exp.Exists):
        return _found(node.this, read)
    if isinstance(node, (exp.And, exp.Or)):
        tests = [_truth(read(part)) for part in node.flatten()]
        return _connected(tests, _FALSE if isinstance(node, exp.And) else _TRUE)
    if isinstance(node, exp.Not):
        return _negated(read(node.this))
    if isinstance(node, exp.Is):
        if isinstance(node.expression, exp.Null):
            return _equal(read(node.this), _NOTHING, True)
        if isinstance(node.expression, exp.Boolean):
            return _equal(_truth(read(node.this)), read(node.expression), True)
        return _ANY
    if isinstance(node, (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)):
        if row.dialect == "postgres" and exp.Null in (
            type(node.this),
            type(node.expression),
        ):
            return _ANY  # IS NULL, under transform_null_equals
        null_safe = isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ))
        same = _equal(read(node.this), read(node.expression), null_safe)
        negative = isinstance(node, (exp.NEQ, exp.NullSafeNEQ))
        return _negated(same) if negative else same
    if isinstance(node, _STRICT_TESTS):
        if _NOTHING in (read(node.this), read(node.expression)):
            return _NOTHING
        return _BOOLEAN | _NOTHING
    if isinstance(node, exp.Between):
        if read(node.this) == _NOTHING:
            return _NOTHING
        return _BOOLEAN | _NOTHING
    if isinstance(node, exp.In):
        if read(node.this) != _NOTHING:
            return _ANY
        if row.dialect == "clickhouse":
            # Under transform_null_in NULL is a value: in no list without
            # one, so that NOT IN holds for it.
            literal = node.expressions and all(
                isinstance(item, exp.Literal) for item in node.expressions
            )
            return frozenset({_NULL, _FALSE}) if literal else _ANY
        # NULL IN (SELECT ...) is false where that returns no row.
        listed = bool(node.expressions) and not node.args.get("query")
        return _NOTHING if listed else frozenset({_NULL, _FALSE})
    if isinstance(node, exp.Coalesce):
        found: set[str] = set()
        parts = (node.this, *node.expressions)
        # Text only among texts: beside a number or a date '01' is read as one.
        text = all(
            (
                row.is_null(part) is not None
                if isinstance(part, exp.Column)
                else stated(part) is not None
            )
            for part in parts
        )
        for part in parts:
            values = read(part) if text else _unstated(read(part))
            found |= values - {_NULL}
            if _NULL not in values:
                return frozenset(found)
        return frozenset(found | {_NULL})
    if isinstance(node, (exp.Case, exp.If)):
        if row.dialect == "clickhouse" and isinstance(node, exp.Case) and node.this:
            return _ANY  # CASE x WHEN NULL holds for a NULL there
        return _unstated(_chosen(node, read))
    if isinstance(node, _STRICT_VALUES):
        operand = read(node.this)
        if isinstance(node, exp.Cast) and node.is_type(exp.DataType.Type.BOOLEAN):
            return _truth(operand) | _NOTHING
        if operand == _NOTHING:
            return _NOTHING
        return _ANY - _NOTHING if _keeps_value(node, row) else _ANY
    if isinstance(node, _STRICT_PAIRS):
        either = _NOTHING in (read(node.this), read(node.expression))
        return _NOTHING if either else _ANY
    return _ANY


def _keeps_value(node: exp.Expr, row: _Row) -> bool:
    """Whether *node*, of a column that is not NULL, is not NULL either.

    A cast of a type that holds the value: some databases return NULL for one
    that fails, or for a JSON null. A text in another case.
    """
    if not row.holds_value(node.this):
        return False
    if isinstance(node, (exp.Lower, exp.Upper)):
        return row.kind == "text"
    if not isinstance(node, exp.Cast):
        return False
    to = node.to
    if to.this in (exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR):
        return row.kind in ("exact", "text", "uuid", "date")
    if row.kind != "exact":
        return False
    if isinstance(node, exp.TryCast):
        return False
    # Too large a number is an error in some, or wraps round: not NULL.
    return (
        to.this in exp.DataType.NUMERIC_TYPES
        if row.dialect in _FAILING_CASTS
        else to.this == exp.DataType.Type.BIGINT and row.dialect in _WRAPPING_CASTS
    )


#: What a SELECT may state for its WHERE to decide whether it returns a row,
#: and what it may return then: no function, any of which may aggregate.
_PLAIN_QUERY = frozenset({"expressions", "from", "from_", "joins", "where"})
_PLAIN_OUTPUTS = (exp.Column, exp.Star, exp.Literal, exp.Null, exp.Boolean)


def _found(query: exp.Expr, read: Callable[[exp.Expr | None], _Values]) -> _Values:
    """What ``EXISTS`` of *query* may be: false where its WHERE holds for no row.

    An aggregate without GROUP BY returns a row even then, wherever it stands.
    """
    where = query.args.get("where")
    if (
        where is None
        or not isinstance(query, exp.Select)
        or any(value and arg not in _PLAIN_QUERY for arg, value in query.args.items())
        or not all(
            isinstance(output.unalias(), _PLAIN_OUTPUTS) for output in query.expressions
        )
        or _TRUE in _truth(read(where.this))
    ):
        return _BOOLEAN
    return frozenset({_FALSE})


def _chosen(
    node: exp.Case | exp.If, read: Callable[[exp.Expr | None], _Values]
) -> _Values:
    """What a ``CASE`` or ``IF`` may return: of each branch it may take."""
    branches = node.args.get("ifs") if isinstance(node, exp.Case) else [node]
    default = node.args.get("default" if isinstance(node, exp.Case) else "false")
    operand = node.this if isinstance(node, exp.Case) else None
    found: set[str] = set()
    for branch in branches or []:
        test = read(branch.this)
        if operand is not None:
            test = _equal(read(operand), test, False)
        test = _truth(test)
        if _TRUE in test:
            found |= read(branch.args.get("true"))
        if test == {_TRUE}:
            return frozenset(found)
    return frozenset(found | (read(default) if default is not None else _NOTHING))


def may_hold(
    condition: exp.Expr, is_null: _IsNull, dialect: str = "", kind: str = ""
) -> bool:
    """Whether *condition* may be true where its columns are as *is_null* says.

    Args:
        condition: An ``ON`` or ``WHERE`` condition.
        is_null: Whether a column of it is taken to be NULL; None where that
            is not known, or the only texts it may hold, where *kind* is
            text. A column in the
            WHERE of an ``EXISTS`` is asked for too.
        dialect: The sqlglot dialect: some let a setting change what NULL
            matches, and a query is read as under either.
        kind: The kind of value every column it knows of holds, as
            :data:`src.group_grain.Keyed` names them; "" where not known.
    """
    return _TRUE in _truth(_values(condition, _Row(is_null, dialect, kind)))
