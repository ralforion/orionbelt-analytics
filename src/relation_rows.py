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

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from sqlglot import exp

from .constant_values import is_volatile, row_limit
from .group_grain import ONE_READ, ROW_GENERATORS
from .relation_uses import settling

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

    def __bool__(self) -> bool:
        return bool(self.columns) or self.certain


def _conjuncts(condition: exp.Expr | None) -> Iterator[exp.Expr]:
    if isinstance(condition, (exp.Where, exp.Paren, exp.Qualify, exp.Having)):
        yield from _conjuncts(condition.this)
    elif isinstance(condition, exp.And):
        yield from _conjuncts(condition.this)
        yield from _conjuncts(condition.expression)
    elif condition is not None:
        yield condition


def _bare(node: exp.Expr) -> exp.Expr:
    """*node* out of parentheses, casts, its alias, and a COALESCE with a constant."""
    while isinstance(node, (exp.Alias, exp.Cast, exp.Paren)) or (
        isinstance(node, exp.Coalesce)
        and all(isinstance(other, exp.Literal) for other in node.expressions)
    ):
        node = node.this
    return node


def _ref(node: exp.Expr) -> Ref | None:
    node = _bare(node)
    if isinstance(node, exp.Column) and node.table and not node.is_star:
        return node.table.lower(), node.name.lower()
    return None


def _refs(node: exp.Expr) -> set[Ref]:
    return {ref for column in node.find_all(exp.Column) if (ref := _ref(column))}


def tests(select: exp.Select) -> list[exp.Expr]:
    """What the joins and the WHERE of *select* require, one test each."""
    found = [
        test
        for join in select.args.get("joins") or []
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
                sides = (test.this, test.expression)
                at_least = isinstance(test, exp.GTE)
                (least if at_least else most).append(sides)
                (most if at_least else least).append(sides[::-1])
            else:
                found += _equated(test)
        return found + [pair for pair in least if pair in most]
    if isinstance(condition, (exp.EQ, exp.NullSafeEQ)):
        return [(condition.this, condition.expression)]
    if isinstance(condition, exp.Between):
        low, high = condition.args["low"], condition.args["high"]
        return [(condition.this, low)] if low == high else []
    if isinstance(condition, exp.In) and len(condition.expressions) == 1:
        return [(condition.this, condition.expressions[0])]
    return []


def _equalities(select: exp.Select) -> list[tuple[exp.Expr, exp.Expr]]:
    """What the joins and the WHERE of *select* require to be equal."""
    required = tests(select)
    if not required:
        return []
    # One with random() is another value for each row: it fixes none.
    pairs = _equated(exp.and_(*required, copy=True))
    return [pair for pair in pairs if not any(map(is_volatile, pair))]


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
    return any(
        node.find_ancestor(exp.Select, exp.Window) is select
        for node in select.find_all(exp.AggFunc)
    )


def _one_row(query: exp.Expr) -> bool:
    """Whether *query* states ``LIMIT 1`` (or 0), or ``FETCH FIRST ROW ONLY``."""
    limit = row_limit(query)
    return limit is not None and limit <= 1


def _numbered(test: exp.Expr) -> tuple[exp.Expr, bool] | None:
    """What *test* compares with a number, and whether only 1 passes.

    ``n = 1``, ``n <= 1`` and ``n < 2``; False for ``n <= 3``. None for any
    other test.
    """
    if not isinstance(test, (exp.EQ, exp.LTE, exp.LT, exp.GT, exp.GTE)):
        return None
    left, right = _bare(test.this), _bare(test.expression)
    flipped = isinstance(left, exp.Literal)
    if flipped:
        left, right = right, left
    if not isinstance(right, exp.Literal) or not right.name.isdigit():
        return None
    number = int(right.name)
    if isinstance(test, exp.EQ):
        # One number is one row, whichever it is.
        return left, True
    below = (exp.GT, exp.GTE) if flipped else (exp.LT, exp.LTE)
    if not isinstance(test, below):
        return None
    strict = isinstance(test, (exp.LT, exp.GT))
    return left, number - strict <= 1


def _row_number(node: exp.Expr) -> exp.Window | None:
    node = _bare(node)
    if isinstance(node, exp.Window) and isinstance(node.this, exp.RowNumber):
        return node
    return None


def _known(
    select: exp.Select, fixed: set[Ref], keys_of: KeysOf
) -> tuple[set[Ref], dict[str, bool | None]]:
    """What *fixed* columns fix in *select*, by its equalities and keys.

    Returns:
        The columns, and of each relation whether one row of it is left (None
        where that cannot be told).
    """
    known = set(fixed)
    pairs: list[tuple[Ref, Ref]] = []
    for left, right in _equalities(select):
        a, b = _ref(left), _ref(right)
        if a and b:
            pairs.append((a, b))
        elif a and not _refs(right):
            known.add(a)
        elif b and not _refs(left):
            known.add(b)
    whole: dict[str, bool | None] = {}
    held = {r.alias_or_name.lower(): r for r in relations(select)}
    read = _refs(select)
    while True:
        before = len(known)
        for a, b in pairs:
            if a in known or b in known:
                known |= {a, b}
        for alias, relation in held.items():
            if whole.get(alias):
                continue
            columns = {column for name, column in known if name == alias}
            whole[alias] = _is_whole(relation, columns, tests(select), keys_of)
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
    return any(
        isinstance(part, ROW_GENERATORS) and not part.meta.get(ONE_READ)
        for part in node.walk(prune=lambda n: isinstance(n, exp.Query))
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
    fixed = {ref for value in given if (ref := _ref(value))}
    known, whole = _known(query, fixed, keys_of)

    def open_(keys: list[exp.Expr]) -> Missing:
        """Which of *keys* the given outputs do not fix."""
        found = Missing()
        for key in keys:
            key = _bare(key)
            refs = _refs(key)
            if key in given:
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

    distinct = query.args.get("distinct")
    unmerged = Missing()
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
    numbered = _missing_of_numbered(query, outputs, name, outside, open_)
    if numbered is None or numbered is not _NOT_NUMBERED:
        return numbered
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
    if distinct is not None:
        return unmerged
    if None in whole.values() and not any(w is False for w in whole.values()):
        # A table with no key: its relationships tell, once it is written in.
        if all(isinstance(r, exp.Table) for r in relations(query)):
            return Missing(certain=True)
        return None
    if all(whole.values()):
        return Missing()
    return Missing(certain=True)


#: Of a query none of whose rows a row number picks.
_NOT_NUMBERED = Missing()


def _missing_of_numbered(
    query: exp.Select,
    outputs: dict[str, exp.Expr],
    name: str,
    outside: list[exp.Expr],
    open_: Callable[[list[exp.Expr]], Missing],
) -> Missing | None:
    """What is left open where a row number picks rows of *query*.

    By QUALIFY, or by the reader: ``WHERE i.n = 1``. Any other test of a
    window's output may leave one row or several (None).
    """
    picks = list(_conjuncts(query.args.get("qualify")))
    windows = {o for o, value in outputs.items() if value.find(exp.Window)}
    picks += [
        test
        for test in outside
        if any(ref[0] == name and ref[1] in windows for ref in _refs(test))
    ]
    if not picks:
        return _NOT_NUMBERED
    result: Missing | None = None
    for test in picks:
        found = _numbered(test)
        if found is None:
            continue
        value, one = found
        ref = _ref(value)
        if ref is not None:
            inner = outputs.get(ref[1])
            if inner is None:
                continue
            value = inner
        window = _row_number(value)
        if window is None:
            continue
        if not one:
            result = result or Missing(certain=True)
            continue
        left = open_(list(window.args.get("partition_by") or []))
        if not left:
            return left
        result = left
    return result


def _missing_of_set(
    query: exp.SetOperation,
    columns: set[str],
    name: str,
    outside: list[exp.Expr],
    keys_of: KeysOf,
) -> Missing | None:
    """What is left open of a UNION, or of an EXCEPT or INTERSECT.

    The latter two return rows of their first query only. Without ALL each
    keeps equal rows once: a row per value of all its outputs.
    """
    distinct = bool(query.args.get("distinct"))
    if isinstance(query, exp.Union) and not distinct:
        return None  # Judged branch by branch.
    names = [n.lower() for n in query.named_selects]
    if distinct and set(names) <= columns:
        return Missing()
    branches = [query.this]
    if isinstance(query, exp.Union):
        branches.append(query.expression)
    found = Missing()
    for branch in branches:
        while isinstance(branch, exp.Subquery):
            branch = branch.this
        if not isinstance(branch, exp.Select) or len(branch.selects) != len(names):
            return None
        plain = branch.copy()
        if distinct and plain.args.get("group") is None and not aggregates(plain):
            plain.set("distinct", exp.Distinct())
        outputs = zip(plain.selects, names, strict=True)
        plain.set("expressions", [exp.alias_(p.unalias(), n) for p, n in outputs])
        left = _missing(plain, columns, name, outside, keys_of)
        if left is None:
            return None
        found.columns |= left.columns
        found.certain |= left.certain
    return found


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


def fixed_outputs(select: exp.Select, name: str) -> set[str]:
    """The columns of relation *name* one row of the others fixes in *select*.

    Those it is joined by, or compared with a constant, and those *select*
    groups by: a group is of one value.
    """
    fixed = set()
    for left, right in _equalities(select):
        for own, other in ((left, right), (right, left)):
            ref = _ref(own)
            if ref and ref[0] == name and all(r[0] != name for r in _refs(other)):
                fixed.add(ref[1])
    group = select.args.get("group")
    for key in group.expressions if group is not None else []:
        if isinstance(key, exp.Literal):
            key = _output(key, select, {})
        ref = _ref(key)
        if ref and ref[0] == name:
            fixed.add(ref[1])
    return fixed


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


def loosen(relation: exp.Subquery, read: set[str], picked: bool) -> None:
    """Write *relation* as one that keeps the rows of what it reads.

    An output it merges rows for has no value then, and one of a relation
    that groups, de-duplicates or has rows *picked* by a row number is kept
    only if *read* to join by: a measure of it counts once per row it had,
    which those written in no longer show.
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
        relation.set("this", query)
        return
    merges = picked or any(query.args.get(a) for a in ("group", "distinct", "qualify"))

    def written(projection: exp.Expr) -> exp.Expr:
        name, value = projection.alias_or_name, projection.unalias()
        merged = value.find(exp.AggFunc, exp.Window) is not None
        if merged or (merges and name.lower() not in read):
            value = exp.Null()
        return exp.alias_(value, name, quoted=True)

    outputs = [written(projection) for projection in query.selects]
    query.set("expressions", outputs)
    for arg in _MODIFIERS:
        query.set(arg, None)
    relation.set("this", query)
