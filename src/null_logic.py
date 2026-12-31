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
from datetime import datetime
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


#: The sides of a key a column may be on: the referenced column, the one that
#: holds its value, and any other the row beside it already has.
KEY, VALUE, BESIDE = "key", "value", "beside"

#: Databases in which a number too large for a type fails its cast.
_FAILING_CASTS = frozenset({"duckdb", "postgres", "snowflake", "bigquery"})

#: Databases in which one too large for a BIGINT becomes another number.
_WRAPPING_CASTS = frozenset({"clickhouse", "mysql"})


@dataclass(frozen=True)
class _Row:
    """What is taken of the row a condition is read for (:func:`may_hold`)."""

    is_null: _IsNull
    dialect: str = ""
    kind: str = ""
    #: Which side of a key a column is, where the two hold different values
    #: (:func:`may_hold_apart`); and whether the referenced one is less.
    side: Callable[[exp.Column], str | None] | None = None
    less: bool = False

    def sides(self, node: exp.Expr) -> set[str | None]:
        """The sides *node* reads, None among them where that is not known."""
        if self.side is None or node.find(exp.Query):
            return {None}
        return {self.side(column) for column in node.find_all(exp.Column)}

    def held(self, node: exp.Expr) -> exp.Expr:
        """*node*, or the column a COALESCE of it returns: neither is NULL."""
        node = node.unnest()
        while isinstance(node, exp.Coalesce):
            first = node.this.unnest()
            if not isinstance(first, (exp.Column, exp.Coalesce)):
                break
            if isinstance(first, exp.Column) and not self.sides(first) & {KEY, VALUE}:
                break
            node = first
        return node

    def by_key(self, left: exp.Expr, right: exp.Expr) -> bool:
        """Whether ``left = right`` compares the key with the row's value of it."""
        left, right = self.held(left), self.held(right)
        return any(
            self.sides(key) == {KEY}
            and VALUE in (read := self.sides(value))
            and read <= {VALUE, BESIDE}
            for key, value in ((left, right), (right, left))
        )

    def order(self, left: exp.Expr, right: exp.Expr) -> bool | None:
        """Whether *left* is less than *right*, the key and the row's value."""
        ends = [self.held(node) for node in (left, right)]
        if self.side is None or not all(isinstance(e, exp.Column) for e in ends):
            return None
        sides = [self.sides(end) for end in ends]
        if sides == [{KEY}, {VALUE}]:
            return self.less
        return not self.less if sides == [{VALUE}, {KEY}] else None

    def holds_value(self, node: exp.Expr | None) -> bool:
        """Whether *node* is a column taken not to be NULL."""
        node = node.unnest() if isinstance(node, exp.Paren) else node
        return isinstance(node, exp.Column) and self.is_null(node) not in (None, True)

    def typed(self, node: exp.Expr) -> bool:
        """Whether the type of every column *node* reads is known: a JSON one
        may hold a null of its own."""
        return bool(self.kind) or node.find(exp.Column) is None


def stated(node: exp.Expr) -> str | None:
    """The text a literal states, distinct from true, false and NULL.

    Not a number: two may be one in the type they are compared in, as
    16777216 and 16777217 are in a ``REAL``.
    """
    return f"={node.this}" if isinstance(node, exp.Literal) and node.is_string else None


def _constant(node: exp.Expr | None) -> str | None:
    """A small integer *node* states, as ``CASE WHEN ... THEN 1`` returns.

    Beside another such one only: compared with a column, two may be one.
    """
    if isinstance(node, exp.Literal) and re.fullmatch(r"\d{1,4}", node.this):
        return None if node.is_string else f"#{int(node.this)}"
    return None


def _differ(left: str, right: str) -> bool:
    """Whether two texts are certain to be unequal under any collation.

    One may ignore case, spaces and punctuation, and read digits as numbers.
    """
    if left[0] == right[0] == "#":
        return left != right
    if _OTHER in (left, right) or "#" in (left[0], right[0]):
        return False
    if not (left.isascii() and right.isascii()):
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
    if node is not None and (value := stated(node) or _constant(node)):
        return frozenset({value})
    if isinstance(node, exp.Literal):
        return frozenset({_OTHER})
    if isinstance(node, (exp.CurrentDate, exp.CurrentDatetime, exp.CurrentTimestamp)):
        # In the time zone given, if any: NULL in one that is NULL.
        given = [value for value in node.args.values() if value]
        named = all(isinstance(value, exp.Literal) for value in given)
        return frozenset({_OTHER}) if named else _ANY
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
    if isinstance(node, exp.Binary) and (
        quantifier := quantifier_of(node.this) or quantifier_of(node.expression)
    ):
        others = [end for end in (node.this, node.expression) if not quantifier_of(end)]
        if (
            isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ))
            or row.dialect == "clickhouse"  # Reads = ANY as IN, see there.
            or not any(read(end) == _NOTHING for end in others)
        ):
            return _ANY
        # With each value NULL compares as NULL. Of none, ALL is true, ANY false.
        if any(_has_values(end, row) for end in (node.this, node.expression)):
            return _NOTHING
        return frozenset({_NULL, _TRUE if quantifier == "ALL" else _FALSE})
    if isinstance(node, (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)):
        if row.dialect == "postgres" and exp.Null in (
            type(node.this),
            type(node.expression),
        ):
            return _ANY  # IS NULL, under transform_null_equals
        null_safe = isinstance(node, (exp.NullSafeEQ, exp.NullSafeNEQ))
        if row.side is not None:
            same = _paired(node.this, node.expression, row)
        else:
            same = _equal(read(node.this), read(node.expression), null_safe)
        negative = isinstance(node, (exp.NEQ, exp.NullSafeNEQ))
        return _negated(same) if negative else same
    if isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
        less = row.order(node.this, node.expression)
        if less is not None:
            return frozenset(
                {_TRUE if less == isinstance(node, (exp.LT, exp.LTE)) else _FALSE}
            )
    if isinstance(node, _STRICT_TESTS):
        if _NOTHING in (read(node.this), read(node.expression)):
            return _NOTHING
        return _BOOLEAN | _NOTHING
    if isinstance(node, exp.Between) and row.side is not None:
        if node.args.get("symmetric"):
            return _ANY
        above = row.order(node.this, node.args["low"])
        below = row.order(node.this, node.args["high"])
        if above is True or below is False:  # less than low, or more than high
            return frozenset({_FALSE, _NULL})
        return _BOOLEAN | _NOTHING
    if isinstance(node, exp.In) and row.side is not None:
        if not node.expressions or node.args.get("query"):
            return _ANY
        return _connected(
            [_paired(node.this, item, row) for item in node.expressions], _TRUE
        )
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
        query = node.args.get("query")
        listed = _has_rows(query, row) if query else bool(node.expressions)
        return _NOTHING if listed else frozenset({_NULL, _FALSE})
    if isinstance(node, exp.Coalesce):
        found: set[str] = set()
        parts = (node.this, *node.expressions)
        # Text only among texts: beside a number or a date '01' is read as one.
        text = all(
            (
                row.kind == "text" and row.is_null(part) is not None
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
        returned = _chosen(node, read)
        # Constants alone stay what they are; beside a column, its type rules.
        constant = all(value == _NULL or value[0] == "#" for value in returned)
        return returned if constant else _unstated(returned)
    if isinstance(node, _STRICT_VALUES):
        operand = read(node.this)
        if isinstance(node, exp.Cast) and node.is_type(exp.DataType.Type.BOOLEAN):
            return _truth(operand) | _NOTHING
        if operand == _NOTHING:
            return _NOTHING
        held = _NULL not in operand and _keeps_value(node, row)
        return _ANY - _NOTHING if held else _ANY
    if isinstance(node, _STRICT_PAIRS):
        ends = (read(node.this), read(node.expression))
        if _NOTHING in ends:
            return _NOTHING
        # Not a division, by zero, nor where too large a number is NULL.
        held = (
            not any(_NULL in end for end in ends)
            and not isinstance(node, exp.Div)
            and _states_only(node, "expression")
            and row.dialect in _FAILING_CASTS | _WRAPPING_CASTS
            and row.typed(node)
        )
        return _ANY - _NOTHING if held else _ANY
    return _ANY


def _paired(left: exp.Expr, right: exp.Expr, row: _Row) -> _Values:
    """What ``left = right`` may be where a key and the row's value differ."""
    left, right = left.unnest(), right.unnest()
    if isinstance(left, exp.Tuple) and isinstance(right, exp.Tuple):
        if len(left.expressions) != len(right.expressions):
            return _ANY
        pairs = zip(left.expressions, right.expressions, strict=True)
        return _connected([_paired(a, b, row) for a, b in pairs], _FALSE)
    if row.by_key(left, right):
        return frozenset({_FALSE})
    return _equal(_values(left, row), _values(right, row), False)


def quantifier_of(node: exp.Expr | None) -> str | None:
    """``ALL`` or ``ANY``, where *node* is ``ALL (...)``, ``ANY (...)`` or ``SOME``.

    sqlglot reads ``ALL`` and ``SOME`` of anything but a bare SELECT as a
    function it does not know, and ClickHouse's ``ANY`` as the aggregate.
    """
    if isinstance(node, exp.All):
        return "ALL"
    if isinstance(node, (exp.Any, exp.AnyValue)):
        return "ANY"
    if isinstance(node, exp.Anonymous):
        return {"ALL": "ALL", "ANY": "ANY", "SOME": "ANY"}.get(node.name.upper())
    return None


def _has_values(node: exp.Expr, row: _Row) -> bool:
    """Whether *node*, an ``ALL (...)`` or ``ANY (...)``, is sure to have a value."""
    if not quantifier_of(node):
        return False
    given = node.expressions if isinstance(node, exp.Anonymous) else [node.this]
    if len(given) != 1:
        return False
    values = _opened(given[0])
    if isinstance(values, exp.Tuple):  # LIKE ALL ('a%', 'b%')
        return len(values.expressions) > 1
    if isinstance(values, exp.Cast) and values.to.this == exp.DataType.Type.ARRAY:
        values = values.this
        if isinstance(values, exp.Literal):  # '{8,9}'::int[]
            return bool(re.match(r"\{[{\s]*\w", values.name))
    if isinstance(values, exp.Array):
        return any(_is_scalar(item, row) for item in values.expressions)
    return _has_rows(values, row)


def _is_scalar(node: exp.Expr, row: _Row) -> bool:
    """Whether *node* is one value: not a query, a comprehension or an array.

    In PostgreSQL an array of empty arrays is empty, and a column may be one.
    """
    if isinstance(node, exp.Column):
        return row.dialect not in ("", "postgres") and not node.is_star
    if isinstance(node, exp.Cast) and node.to.this in exp.DataType.NESTED_TYPES:
        return False
    if isinstance(node, (exp.Alias, exp.Cast, exp.Neg, exp.Paren)):
        return _is_scalar(node.this, row)
    return isinstance(node, (exp.Boolean, exp.Literal, exp.Null))


def _leaves_row(limit: object) -> bool:
    """Whether *limit* is a LIMIT of a number that is not 0, and no more."""
    return (
        isinstance(limit, exp.Limit)
        and _states_only(limit, "expression")
        and isinstance(limit.expression, exp.Literal)
        and bool(re.fullmatch(r"0*[1-9]\d*", limit.expression.name))
    )


def _stating(query: exp.Expr) -> set[str]:
    """What *query* states, but for what leaves a row if there is one.

    ORDER BY and DISTINCT ON do, if they call no function: UNNEST([]) there
    returns none.
    """
    given = {arg for arg, value in query.args.items() if value}
    if _leaves_row(query.args.get("limit")):
        given.discard("limit")
    return given - {
        arg for arg in ("distinct", "order") if _is_plain(query.args.get(arg))
    }


def _opened(node: exp.Expr) -> exp.Expr:
    """*node* out of parentheses, but for those with a clause that may empty it.

    ``((SELECT 8) LIMIT 0)`` returns no row: unnest() would lose the LIMIT.
    In a function, as sqlglot reads ``ALL``, the clause is around the query.
    """
    while (
        (isinstance(node, (exp.Paren, exp.Subquery)) and _stating(node) == {"this"})
        or (isinstance(node, exp.Order) and _is_plain(node.expressions))
        or _leaves_row(node)
    ):
        node = node.this
    return node


def _has_rows(query: exp.Expr, row: _Row) -> bool:
    """Whether *query* is sure to return a row: constants, or an aggregate of all."""
    query = _opened(query)
    given = _stating(query)
    if isinstance(query, exp.Values):
        return given == {"expressions"}
    if isinstance(query, exp.Union):
        return given <= {"this", "expression"} and (
            _has_rows(query.this, row) or _has_rows(query.expression, row)
        )
    if not isinstance(query, exp.Select):
        return False
    # Not MAX in PostgreSQL, where it may be of arrays, see _is_scalar().
    aggregates: tuple[type[exp.Expr], ...] = (exp.Avg, exp.Count, exp.Sum)
    if row.dialect not in ("", "postgres"):
        aggregates += (exp.Max, exp.Min)
    values = [value.unalias() for value in query.expressions]
    aggregated = [isinstance(value, aggregates) for value in values]
    if not all(
        found or _is_scalar(value, row)
        for value, found in zip(values, aggregated, strict=True)
    ):
        return False
    return given <= {"expressions"} | (_ROWS if any(aggregated) else set())


def _states_only(node: exp.Expr, *others: str) -> bool:
    """Whether *node* is given nothing but its operand and *others*.

    What else it takes may be NULL, and make it NULL: ``CURRENT_DATE(zone)``.
    """
    return all(arg in ("this", *others) for arg, value in node.args.items() if value)


def _keeps_value(node: exp.Expr, row: _Row) -> bool:
    """Whether *node*, of a value that is not NULL, is not NULL either.

    A cast of a type that holds the value: some databases return NULL for one
    that fails, or for a JSON null. A text in another case.
    """
    if isinstance(node, exp.Trim):
        # TRIM(x, y) is NULL where y is.
        trimmed = node.args.get("expression")
        known = trimmed is None or stated(trimmed) is not None
        return (
            known and _states_only(node, "expression", "position") and row.typed(node)
        )
    if isinstance(node, (exp.Lower, exp.Upper, exp.Length)):
        return _states_only(node) and row.typed(node)
    if isinstance(node, (exp.Neg, exp.Abs)):
        return (
            _states_only(node)
            and row.typed(node)
            and row.dialect in _FAILING_CASTS | _WRAPPING_CASTS
        )
    if not isinstance(node, exp.Cast) or not _states_only(node, "to", "safe"):
        return False
    if isinstance(node.this, exp.Literal):
        return _holds_literal(node, row)
    if not row.holds_value(node.this):
        return False
    to = node.to
    if to.this in (exp.DataType.Type.TEXT, exp.DataType.Type.VARCHAR):
        # One too long for a VARCHAR(2) may fail, and TRY_CAST make it NULL.
        fits = not (to.expressions and isinstance(node, exp.TryCast))
        return fits and row.kind in ("exact", "text", "uuid", "date")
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


def _holds_literal(node: exp.Cast, row: _Row) -> bool:
    """Whether a cast of a literal, as ``DATE '2026-01-31'`` is one, has a value."""
    kind = node.to.this
    tried = isinstance(node, exp.TryCast)
    if kind in exp.DataType.TEXT_TYPES:
        return not (node.to.expressions and tried)
    if row.dialect in _FAILING_CASTS and not tried:
        return kind in exp.DataType.NUMERIC_TYPES | exp.DataType.TEMPORAL_TYPES
    # Else only what every database reads: Python takes 20260131 and
    # 2026-W05-6 for dates too.
    pattern = _WRITTEN.get(kind)
    text = node.this.this
    if pattern is None or not node.this.is_string or not pattern.fullmatch(text):
        return False
    try:
        year = datetime.fromisoformat(text).year
    except ValueError:
        return False
    first, last = _YEARS.get(row.dialect, (1970, 2100))
    if kind == exp.DataType.Type.TIMESTAMPTZ:
        # In another time zone it may be in the year before or after.
        first, last = first + 1, last - 1
    return first <= year <= last


#: The years a date may be in, where they are more than those any database has.
_YEARS = {
    "bigquery": (1, 9999),
    "databricks": (1, 9999),
    "duckdb": (1, 9999),
    "mysql": (1000, 9999),
    "snowflake": (1, 9999),
}

#: How every database reads a date and a time of day written out.
_WRITTEN = {
    exp.DataType.Type.DATE: re.compile(r"\d{4}-\d\d-\d\d", re.ASCII),
    **dict.fromkeys(
        (
            exp.DataType.Type.DATETIME,
            exp.DataType.Type.TIMESTAMP,
            exp.DataType.Type.TIMESTAMPNTZ,
            exp.DataType.Type.TIMESTAMPTZ,
        ),
        re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", re.ASCII),
    ),
}


#: What a SELECT may state for its WHERE to decide whether it returns a row.
#: Those after it keep an empty result empty, if they call no function: any
#: may be an aggregate, which returns a row for none.
_ROWS = frozenset({"from", "from_", "joins", "where"})
_KEPT_EMPTY = frozenset({"expressions", "distinct", "order", "limit", "offset"})
_PLAIN = (
    exp.Alias,
    exp.Boolean,
    exp.Column,
    exp.Distinct,
    exp.Fetch,
    exp.Identifier,
    exp.Limit,
    exp.Literal,
    exp.Null,
    exp.Offset,
    exp.Order,
    exp.Ordered,
    exp.Star,
    exp.Tuple,
)


def _is_plain(value: object) -> bool:
    """Whether *value*, a part of a SELECT, names columns and constants only."""
    if isinstance(value, list):
        return all(_is_plain(item) for item in value)
    return not isinstance(value, exp.Expr) or all(
        isinstance(node, _PLAIN) for node in value.walk()
    )


def _groups_rows(group: object) -> bool:
    """Whether a GROUP BY makes a group only of rows there are, by a column:
    ``GROUP BY ()``, ROLLUP, CUBE and GROUPING SETS make one of none too."""
    return (
        isinstance(group, exp.Group)
        and bool(group.expressions)
        and all(isinstance(key, exp.Column) for key in group.expressions)
        and not any(v for arg, v in group.args.items() if arg != "expressions")
    )


def _found(query: exp.Expr, read: Callable[[exp.Expr | None], _Values]) -> _Values:
    """What ``EXISTS`` of *query* may be: false where its WHERE holds for no row.

    An aggregate without GROUP BY returns a row even then, wherever it stands.
    """
    where = query.args.get("where")
    if where is None or not isinstance(query, exp.Select):
        return _BOOLEAN
    given = {arg: value for arg, value in query.args.items() if value}
    if _groups_rows(given.get("group")):
        plain = given.keys() <= _ROWS | _KEPT_EMPTY | {"group", "having"}
    else:
        plain = given.keys() <= _ROWS | _KEPT_EMPTY and all(
            _is_plain(value) for arg, value in given.items() if arg in _KEPT_EMPTY
        )
    if not plain or _TRUE in _truth(read(where.this)):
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


def may_hold_apart(
    conditions: Collection[exp.Expr], side: Callable[[exp.Column], str | None]
) -> bool:
    """Whether *conditions* may all be true where a key and a row's value differ.

    ``c.id = o.customer_id`` pairs an order with one customer; ``c.id =
    o.customer_id OR c.vip`` with every VIP too, and ``c.id <=
    o.customer_id`` with every earlier one. An equality of what a query makes
    of the two, such as a cast of each, is taken to tell them apart as ``=``
    does.

    Args:
        conditions: What every pair of rows kept has passed.
        side: Whether a column is the referenced :data:`KEY`, the
            :data:`VALUE` a row has for it, or :data:`BESIDE` that in the
            same row; None for any other, one of a subquery too.
    """

    def is_null(column: exp.Column) -> bool | None:
        return False if side(column) in (KEY, VALUE) else None

    return any(
        all(
            _TRUE in _truth(_values(condition, _Row(is_null, side=side, less=less)))
            for condition in conditions
        )
        for less in (True, False)
    )
