# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Joins that compare keys as a FLOAT or a DOUBLE, where several may be one.

A FLOAT holds each whole number up to 2^24, a DOUBLE up to 2^53. Past that,
``ON i.order_id = o.order_id::FLOAT`` meets two orders where one was meant,
and every total over the join counts them both. Whether a table has such keys
its schema does not say, so this is a warning, not an error.

What cannot be followed to a column of a table is not judged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from sqlglot import exp

from .constant_values import Held, held_by, kind_of
from .relation_uses import equalities, required

#: What a column of a table may hold; None for one that is not known.
ColumnHolds = Callable[[exp.Table, str], frozenset[Held] | None]

#: Aggregates that repeated rows do not change.
_REPEATABLE = (exp.Max, exp.Min, exp.AnyValue, exp.ApproxDistinct)

#: How many relations deep a column is followed.
_MAX_DEPTH = 20


@dataclass(frozen=True)
class RoundedJoin:
    """A key several values of which may be equal to one it is joined to."""

    #: The key as the join names it, and what it is compared with.
    key: str
    other: str
    #: "FLOAT" or "DOUBLE".
    type: str
    #: The table and the column the key is stored in.
    table: str
    column: str


@dataclass(frozen=True)
class _Stored:
    """A key's column in a table, and what it was cast to on the way."""

    table: str
    column: str
    held: frozenset[Held]
    cast: frozenset[Held] = frozenset()


def rounded_joins(parsed: exp.Expr, holds: ColumnHolds) -> list[RoundedJoin]:
    """The keys of *parsed*'s joins that are compared rounded, each once.

    None unless it aggregates in a way repeated rows change.
    """
    if not any(map(_counts_repeats, parsed.find_all(exp.AggFunc))):
        return []
    reader = _Reader(holds)
    found: dict[tuple[str, str, str], RoundedJoin] = {}
    for select in parsed.find_all(exp.Select):
        if select.find_ancestor(exp.Exists, exp.In) is not None:
            continue
        for left, right in _joined(select):
            for join in reader.rounded(left, right, select):
                found.setdefault((join.table, join.column, join.type), join)
    return list(found.values())


def _counts_repeats(aggregate: exp.Expr) -> bool:
    return not isinstance(aggregate, _REPEATABLE) and not isinstance(
        aggregate.this, exp.Distinct
    )


def _joined(select: exp.Select) -> Iterator[tuple[exp.Expr, exp.Expr]]:
    """Both ways round, what the joins of *select* require to be equal."""
    conditions = [
        join.args.get("on")
        for join in select.args.get("joins") or []
        if (join.kind or "").upper() not in ("SEMI", "ANTI")
    ]
    for condition in (*conditions, select.args.get("where")):
        for test in required(condition):
            yield from equalities(test)


def _relations(select: exp.Select) -> dict[str, exp.Expr]:
    """What *select* reads, by the name it is read by."""
    from_ = select.args.get("from_") or select.args.get("from")
    joins = [join.this for join in select.args.get("joins") or []]
    return {
        relation.alias_or_name.lower(): relation
        for relation in [*([from_.this] if from_ is not None else []), *joins]
    }


def _branches(query: exp.Expr | None) -> list[exp.Select]:
    """The SELECTs whose rows *query* returns."""
    if isinstance(query, exp.Subquery):
        return _branches(query.this)
    if isinstance(query, exp.SetOperation):
        return [*_branches(query.this), *_branches(query.expression)]
    return [query] if isinstance(query, exp.Select) else []


def _cte(table: exp.Table) -> exp.CTE | None:
    """The CTE *table* names, or None: of the nearest WITH, declared before."""
    if table.db or not table.name:
        return None
    name = table.name.lower()
    node: exp.Expr | None = table
    within: exp.CTE | None = None
    while node is not None:
        with_ = node.args.get("with_") or node.args.get("with")
        for cte in with_.expressions if with_ is not None else []:
            own = cte is within
            if cte.alias.lower() == name and isinstance(cte, exp.CTE):
                if not own:
                    return cte
                if with_ is not None and with_.args.get("recursive"):
                    return None
            if own:
                break
        if isinstance(node, exp.CTE):
            within = node
        node = node.parent
    return None


class _Reader:
    """Follows the columns of a query to the tables they are stored in."""

    def __init__(self, holds: ColumnHolds) -> None:
        self.holds = holds
        # What was followed once: a chain of CTEs may read each column twice.
        self._found: dict[
            tuple[int, str], list[tuple[exp.Expr, exp.Select] | _Stored]
        ] = {}
        self._types: dict[tuple[int, str, str], frozenset[Held]] = {}

    def rounded(
        self, key: exp.Expr, other: exp.Expr, select: exp.Select
    ) -> Iterator[RoundedJoin]:
        """*key*, if several of its values may be equal to one of *other*."""
        mine, others = self._tables(key, select), self._tables(other, select)
        if not mine or not others or mine & others:
            return
        stored = self._stored(key, select)
        if not stored:
            return
        types = [self._held(side, select) for side in (key, other)]
        compared: frozenset[Held] = frozenset()
        if not any(held & {Held.OPEN, Held.TEXT, Held.LABEL} for held in types):
            of = types[0] | types[1]
            # A FLOAT beside a DOUBLE is compared as one.
            wide = Held.DOUBLE if Held.DOUBLE in of else Held.FLOAT
            compared = of & {wide}
            if wide is Held.DOUBLE and not self._is_written(key, other, select):
                compared = frozenset()
        for column in stored:
            if not column.held or not column.held <= {Held.SMALL, Held.EXACT}:
                continue
            met = column.cast | compared
            if Held.FLOAT in met:
                kind = "FLOAT"
            elif Held.DOUBLE in met and Held.EXACT in column.held:
                kind = "DOUBLE"
            else:
                continue
            yield RoundedJoin(key.sql(), other.sql(), kind, column.table, column.column)

    def _is_written(self, key: exp.Expr, other: exp.Expr, select: exp.Select) -> bool:
        """Whether the query makes a DOUBLE of one, not the tables hold it.

        A BIGINT key stored as a DOUBLE elsewhere is how some schemas are: to
        say so of each query over them would help none.
        """
        return any(
            not stored or any(column.cast for column in stored)
            for stored in (self._stored(key, select), self._stored(other, select))
        )

    def _tables(self, node: exp.Expr, select: exp.Select) -> set[str]:
        """The relations of *select* that *node* reads, by name."""
        found = set()
        for column in node.find_all(exp.Column):
            name = self._source_name(column, select)
            if name is None:
                return set()
            found.add(name)
        return found

    def _source_name(self, column: exp.Column, select: exp.Select) -> str | None:
        relations = _relations(select)
        if column.table:
            name = column.table.lower()
            return name if name in relations else None
        if len(relations) == 1:
            return next(iter(relations))
        having = [
            name
            for name, relation in relations.items()
            if self._outputs(relation, column.name)
        ]
        return having[0] if len(having) == 1 else None

    def _outputs(
        self, relation: exp.Expr, name: str, depth: int = 0
    ) -> list[tuple[exp.Expr, exp.Select] | _Stored]:
        """What column *name* of *relation* is: outputs of queries, or stored."""
        at = (id(relation), name.lower())
        if at not in self._found:
            self._found[at] = self._outputs_of(relation, name, depth)
        return self._found[at]

    def _outputs_of(
        self, relation: exp.Expr, name: str, depth: int
    ) -> list[tuple[exp.Expr, exp.Select] | _Stored]:
        if depth > _MAX_DEPTH:
            return []
        alias: exp.Expr | None = relation.args.get("alias")
        renamed = alias.args.get("columns") if alias is not None else None
        query: exp.Expr | None = None
        if isinstance(relation, exp.Table):
            cte = _cte(relation)
            if cte is None:
                held = None if renamed else self.holds(relation, name)
                return [_Stored(relation.name, name, held)] if held else []
            query, renamed = cte.this, renamed or cte.args["alias"].args.get("columns")
        elif isinstance(relation, exp.Subquery):
            query = relation.this
        names = [identifier.name.lower() for identifier in renamed or []]
        found: list[tuple[exp.Expr, exp.Select] | _Stored] = []
        at: int | None = names.index(name.lower()) if name.lower() in names else None
        if names and at is None:
            return []
        for number, branch in enumerate(_branches(query)):
            if at is None and not branch.is_star:
                # The first branch names the outputs of a UNION.
                given = [output.lower() for output in branch.named_selects]
                if name.lower() in given:
                    at = given.index(name.lower())
                elif number == 0:
                    return []
            if at is not None and not branch.is_star and at < len(branch.selects):
                found.append((branch.selects[at].unalias(), branch))
                continue
            if at is not None:
                return []
            written = [o for o in branch.selects if o.alias_or_name == name]
            if written:
                found.append((written[0].unalias(), branch))
                continue
            for inner in _relations(branch).values():
                found += self._outputs(inner, name, depth + 1)
        return found

    def _held(
        self, node: exp.Expr, select: exp.Select, depth: int = 0
    ) -> frozenset[Held]:
        """What *node* may be, in *select*."""
        columns: dict[str, frozenset[Held]] = {}
        for column in node.find_all(exp.Column):
            held = columns.get(column.name.lower(), frozenset())
            columns[column.name.lower()] = held | self._column(column, select, depth)
        return held_by(node, columns)

    def _column(
        self, column: exp.Column, select: exp.Select, depth: int
    ) -> frozenset[Held]:
        at = (id(select), column.table.lower(), column.name.lower())
        if at not in self._types:
            self._types[at] = self._column_of(column, select, depth)
        return self._types[at]

    def _column_of(
        self, column: exp.Column, select: exp.Select, depth: int
    ) -> frozenset[Held]:
        name = self._source_name(column, select)
        if name is None or depth > _MAX_DEPTH:
            return frozenset({Held.OPEN})
        outputs = self._outputs(_relations(select)[name], column.name)
        held: frozenset[Held] = frozenset()
        for output in outputs:
            held |= (
                output.held
                if isinstance(output, _Stored)
                else self._held(output[0], output[1], depth + 1)
            )
        return held if outputs else frozenset({Held.OPEN})

    def _stored(
        self, node: exp.Expr, select: exp.Select, depth: int = 0
    ) -> list[_Stored]:
        """The columns *node* is, but for casts; empty if it computes a value."""
        cast: frozenset[Held] = frozenset()
        while isinstance(node, (exp.Paren, exp.Alias, exp.Cast)):
            if isinstance(node, exp.Cast):
                kind = kind_of(node)
                cast |= {Held.FLOAT} if kind == "float" else frozenset()
                cast |= {Held.DOUBLE} if kind == "double" else frozenset()
            node = node.this
        if not isinstance(node, exp.Column) or depth > _MAX_DEPTH:
            return []
        name = self._source_name(node, select)
        if name is None:
            return []
        found: list[_Stored] = []
        for output in self._outputs(_relations(select)[name], node.name):
            inner = (
                [output]
                if isinstance(output, _Stored)
                else self._stored(output[0], output[1], depth + 1)
            )
            found += [
                _Stored(one.table, one.column, one.held, one.cast | cast)
                for one in inner
            ]
        return found
