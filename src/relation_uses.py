# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""What each reader of a CTE or derived table requires of its outputs.

A relation with several rows per key repeats what it is joined to, unless its
reader leaves one of them: by a join or a filter that fixes the output they
differ in, or by grouping by it. That an output is only read says nothing:
``i.n <= 2`` may leave them all.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from sqlglot import exp

from .constant_values import (
    UNKNOWN,
    is_volatile,
    is_volatile_call,
    kind_of,
    may_round,
    value_of,
)
from .group_grain import ROW_GENERATORS

#: The outputs of a relation by the name a reader knows them by, and what each
#: is in the relation itself.
Outputs = list[tuple[str, exp.Expr]]

#: Aggregates a repeated row does not change.
_REPEATABLE = (exp.Max, exp.Min, exp.AnyValue)


#: Aggregates that are one value for all rows of a window equal in its keys.
_SETTLED = (exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max)
#: So are these, equal in what they rank by too.
_RANKS = (exp.Rank, exp.DenseRank, exp.PercentRank, exp.CumeDist)


class NamedKinds(NamedTuple):
    """The names of columns, by what each column of the name holds."""

    #: An exact number, or NULL.
    exact: frozenset[str] = frozenset()
    #: No FLOAT nor DOUBLE.
    settled: frozenset[str] = frozenset()
    #: Text.
    text: frozenset[str] = frozenset()


@dataclass
class Use:
    """One reading of a relation, by one measure or by a reader with none.

    All in terms of the relation's own expressions, not its outputs' names.
    """

    #: What a row has to pass to be read.
    tests: list[exp.Expr] = field(default_factory=list)
    #: The outputs a test equates with a value from elsewhere.
    equated: list[exp.Expr] = field(default_factory=list)
    #: Those of them that are not NULL then: all but by IS NOT DISTINCT FROM.
    present: list[exp.Expr] = field(default_factory=list)
    #: Those equated with nothing but what may be a FLOAT: two numbers may be
    #: equal to it.
    rounded: list[exp.Expr] = field(default_factory=list)
    #: The outputs the reader groups by.
    grouped: list[exp.Expr] = field(default_factory=list)
    #: The keys of each grouping or DISTINCT on the way: rows that are equal in
    #: all of one are one again.
    merged: list[list[exp.Expr]] = field(default_factory=list)
    #: The relations that read it and pass its rows on.
    through: list[exp.Select] = field(default_factory=list)


def is_relation(query: exp.Expr) -> bool:
    """Whether *query* is read as a relation, itself or as part of one."""
    return isinstance(_root(query).parent, (exp.CTE, exp.From, exp.Join))


def _root(query: exp.Expr) -> exp.Expr:
    """*query*, or the union or parentheses it is a part of."""
    while isinstance(query.parent, (exp.SetOperation, exp.Subquery)):
        query = query.parent
    return query


def required(condition: exp.Expr | None) -> Iterator[exp.Expr]:
    """The tests *condition* requires together."""
    if isinstance(condition, (exp.Where, exp.Having, exp.Qualify, exp.Paren)):
        yield from required(condition.this)
    elif isinstance(condition, exp.And):
        yield from required(condition.this)
        yield from required(condition.expression)
    elif condition is not None:
        yield condition


def equalities(test: exp.Expr) -> Iterator[tuple[exp.Expr, exp.Expr]]:
    """Both ways round, the two sides *test* requires to be equal."""
    if isinstance(test, (exp.EQ, exp.NullSafeEQ)):
        left, right = test.this, test.expression
    elif isinstance(test, exp.In) and len(test.expressions) == 1:
        left, right = test.this, test.expressions[0]
    elif isinstance(test, exp.Between) and test.args["low"] == test.args["high"]:
        left, right = test.this, test.args["low"]
    else:
        return
    yield left.unnest(), right.unnest()
    yield right.unnest(), left.unnest()


def settling(keys: Iterable[exp.Expr]) -> Iterator[exp.Expr]:
    """*keys*, for each window that is one value per key of its own, those.

    ``COUNT(*) OVER (PARTITION BY k)`` is the same in each row of one *k*;
    ``ROW_NUMBER()`` is not. What it is ordered by is a key too, in the window
    or in the call: ``RANK(ORDER BY n) OVER (PARTITION BY k)``.
    """
    for key in keys:
        window = key.unnest()
        if (
            isinstance(window, exp.Window)
            and isinstance(window.this, (*_SETTLED, *_RANKS))
            and not window.args.get("spec")
            and all(isinstance(a, exp.Order) for a in window.this.expressions)
        ):
            yield from window.args.get("partition_by") or []
            orders = [window.args.get("order")]
            if isinstance(window.this, _RANKS):
                orders += window.this.expressions
            for order in orders:
                yield from [o.this for o in order.expressions] if order else []
        else:
            yield key


def _renamed(outputs: Outputs, alias: exp.Expr | None) -> Outputs:
    """*outputs* under the column names of *alias*: ``AS i(a, b)``."""
    columns = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
    if not columns:
        return outputs
    names = [column.name.lower() for column in columns]
    names += [name for name, _ in outputs[len(names) :]]
    return [(name, value) for name, (_, value) in zip(names, outputs, strict=False)]


def uses(query: exp.Expr, outputs: Outputs, kinds: NamedKinds) -> list[Use]:
    """Each use the statement *query* stands in makes of its rows.

    *kinds* are what the columns of a name hold.
    """
    root = _root(query)
    first = root
    while isinstance(first, (exp.SetOperation, exp.Subquery)):
        first = first.this
    if isinstance(first, exp.Select) and first is not query and not first.is_star:
        names = [name.lower() for name in first.named_selects]
        if len(names) == len(outputs) and not _by_name(query):
            outputs = [
                (name, value) for name, (_, value) in zip(names, outputs, strict=True)
            ]
    holder = root.parent
    if isinstance(holder, exp.CTE):
        outputs = _renamed(outputs, holder.args.get("alias"))
        found = []
        for table in _readings(holder):
            found += _used_as(table, outputs, kinds)
        return found
    return _used_as(root, outputs, kinds)


def _readings(cte: exp.CTE) -> Iterator[exp.Table]:
    """Where *cte* is read: in the CTEs after it and the statement they are of.

    In itself and in those before, its name is another relation's:
    ``WITH lines AS (SELECT * FROM lines)``.
    """
    name = cte.alias_or_name.lower()
    clause = cte.parent
    if not isinstance(clause, exp.With) or clause.parent is None:
        return
    at = next(n for n, other in enumerate(clause.expressions) if other is cte)
    passed = {id(other) for other in clause.expressions[: at + 1]}
    for node in clause.parent.walk(prune=lambda n: id(n) in passed):
        if isinstance(node, exp.Table) and node.name.lower() == name and not node.db:
            yield node


def _by_name(query: exp.Expr) -> bool:
    node = query.parent
    while isinstance(node, (exp.SetOperation, exp.Subquery)):
        if node.args.get("by_name"):
            return True
        node = node.parent
    return False


def _used_as(relation: exp.Expr, outputs: Outputs, kinds: NamedKinds) -> list[Use]:
    """The uses the SELECT that reads *relation* makes of it."""
    reader = relation.find_ancestor(exp.Select)
    if reader is None or not isinstance(relation.parent, (exp.From, exp.Join)):
        return [Use()]
    return _Reader(reader, relation, outputs, kinds).uses()


class _Equality(NamedTuple):
    """An output, and the value from elsewhere a test requires it to equal."""

    output: exp.Expr
    #: The relations the value is read from.
    sources: set[str]
    #: Whether it is not NULL then.
    present: bool
    #: Whether it may be rounded to it.
    rounded: bool


def _without(nodes: list[exp.Expr], others: list[exp.Expr]) -> list[exp.Expr]:
    """*nodes* but for those that are, not only look like, one of *others*."""
    return [node for node in nodes if not any(node is other for other in others)]


def _differs(key: exp.Expr) -> bool:
    """Whether *key* may be another value in rows that are otherwise equal."""
    return any(
        isinstance(part, (exp.Window, exp.Anonymous)) or is_volatile_call(part)
        for part in key.walk()
    )


@dataclass
class _Met:
    """The conditions of a reader that a row of the relation passes."""

    tests: list[exp.Expr] = field(default_factory=list)
    equated: list[_Equality] = field(default_factory=list)


class _Reader:
    """A SELECT that reads a relation, and what it asks of its outputs."""

    def __init__(
        self,
        select: exp.Select,
        relation: exp.Expr,
        outputs: Outputs,
        kinds: NamedKinds,
    ) -> None:
        self.kinds = kinds
        self.select = select
        self.relation = relation
        self.name = relation.alias_or_name.lower()
        self.outputs: dict[str, exp.Expr] = {}
        for name, value in _renamed(outputs, relation.args.get("alias")):
            self.outputs.setdefault(name, value)
        self.joins: list[exp.Join] = select.args.get("joins") or []
        self.first = isinstance(relation.parent, exp.From)
        source = select.args.get("from_") or select.args.get("from")
        relations = [source.this] if source is not None else []
        relations += [join.this for join in self.joins]
        names = [
            "" if node is relation else node.alias_or_name.lower() for node in relations
        ]
        self.others = [name for name in names if name]
        at = next((n for n, node in enumerate(relations) if node is relation), 0)
        #: The relations joined before this one.
        self.before = set(names[:at])
        if at and at == len(names) - 1:
            self.before.add("")

    def _output(self, node: exp.Expr) -> exp.Expr | None:
        """The output *node* reads, if it is a column of the relation."""
        node = node.unnest()
        # Without a qualifier too: were it another relation's column of that
        # name, it would be ambiguous.
        if (
            isinstance(node, exp.Column)
            and node.table.lower() in ("", self.name)
            and not isinstance(node.this, exp.Star)
        ):
            return self.outputs.get(node.name.lower())
        return None

    def _reads(self, node: exp.Expr) -> bool:
        return any(
            self._output(column) is not None for column in node.find_all(exp.Column)
        )

    def _written(self, node: exp.Expr) -> exp.Expr:
        """*node* with what the relation computes for each output it reads."""
        held = exp.Tuple(expressions=[node.copy()])
        for column in list(held.find_all(exp.Column)):
            output = self._output(column)
            if output is not None:
                column.replace(exp.paren(output.copy()))
        written: exp.Expr = held.expressions[0]
        return written

    def _sources(self, node: exp.Expr) -> set[str]:
        """The other relations *node* reads, by name; "" for one not named."""
        names = {column.table.lower() for column in node.find_all(exp.Column)}
        if "" in names and len(self.others) == 1:
            names = names - {""} | set(self.others)
        return names

    def _is_rounded(self, output: exp.Expr, other: exp.Expr) -> bool:
        """Whether several values of *output* may be equal to one of *other*.

        To a FLOAT, and text to a number: both ``'1'`` and ``'01'`` are 1.
        """
        if may_round(other, self.kinds.settled):
            return True
        read = output.unnest()
        if not isinstance(read, exp.Column) or read.name.lower() not in self.kinds.text:
            return False
        if isinstance(other, exp.Column):
            name = other.name.lower()
            return name in self.kinds.settled and name not in self.kinds.text
        return kind_of(other) not in ("text", None)

    def _add(self, met: _Met, condition: exp.Expr | None) -> None:
        for test in required(condition):
            if not self._reads(test):
                continue
            for side, other in equalities(test):
                output = self._output(side)
                # Another value for each row it is compared with fixes none.
                if (
                    output is not None
                    and not self._reads(other)
                    and not is_volatile(other)
                ):
                    # Nor is it NULL where it is not distinct from a value.
                    present = not isinstance(test, exp.NullSafeEQ) or (
                        value_of(other) not in (None, UNKNOWN)
                    )
                    rounded = self._is_rounded(output, other)
                    met.equated.append(
                        _Equality(output, self._sources(other), present, rounded)
                    )
            met.tests.append(self._written(test))

    def _met(self, owners: set[str]) -> _Met:
        """What a row of the relation has to meet to repeat one of *owners*.

        Or, without any, to be read at all.
        """
        met = _Met()
        self._add(met, self.select.args.get("where"))
        for join in self.joins:
            ours = join.this is self.relation
            side = (join.side or "").upper()
            plain = not side and (join.kind or "").upper() in ("", "INNER")
            # An outer join's condition filters the relation it joins; the
            # rows of the other are kept, but beside none of the first.
            apart = bool(owners) and (ours or len(self.joins) == 1)
            if not (plain or (ours and side == "LEFT") or apart):
                continue
            self._add(met, join.args.get("on"))
            if ours or self.first:
                for name in join.args.get("using") or []:
                    output = self.outputs.get(name.name.lower())
                    if output is not None:
                        source = self.before if ours else {join.alias_or_name.lower()}
                        rounded = self._is_rounded(output, exp.column(name.name))
                        met.equated.append(
                            _Equality(output, set(source), True, rounded)
                        )
        return met

    def _use(self, met: _Met, owners: set[str]) -> Use:
        """*met* as a use, its equalities only where they fix one value.

        Those with a constant or a relation joined before do, and those with
        the one relation that is aggregated: ``i.n = z.v`` of a *z* joined by
        it leaves as many rows as *z* has values.
        """
        later = [equality.sources - self.before for equality in met.equated]
        named = set().union(*later)
        one = owners if len(owners) == 1 else named if len(named) == 1 else set()
        fixed = [
            equality
            for equality, sources in zip(met.equated, later, strict=True)
            if sources <= one
        ]
        return Use(
            tests=list(met.tests),
            equated=[equality.output for equality in fixed],
            present=[equality.output for equality in fixed if equality.present],
            rounded=_without(
                [equality.output for equality in fixed if equality.rounded],
                [equality.output for equality in fixed if not equality.rounded],
            ),
            grouped=[key for key in map(self._own, self._keys()) if key is not None],
        )

    def _own(self, node: exp.Expr) -> exp.Expr | None:
        """*node* in terms of the relation, None if it reads nothing of it."""
        output = self._output(node)
        if output is not None:
            return output
        return self._computed(node) if self._reads(node) else None

    def _computed(self, node: exp.Expr) -> exp.Expr:
        """*node* in terms of the relation; a call of nothing known if it is not.

        As it is where it reads other relations, or generates or merges rows.
        """
        if not self._is_alone(node):
            return exp.Anonymous(
                this="_oba_unknown", expressions=[exp.Literal.number(id(node))]
            )
        return self._written(node)

    def _is_alone(self, node: exp.Expr) -> bool:
        """Whether *node* is of a row of the relation, or a window over them."""
        return (
            all(self._output(c) is not None for c in node.find_all(exp.Column))
            and not node.is_star
            and node.find(exp.Query, *ROW_GENERATORS) is None
            and (node.find(exp.Window) is not None or node.find(exp.AggFunc) is None)
        )

    def _keys(self) -> list[exp.Expr]:
        """What the reader groups by, a position or an alias as its output."""
        group = self.select.args.get("group")
        if group is None:
            return []
        keys = list(group.expressions)
        if group.args.get("all"):
            projections = self.select.selects
            keys += [p.unalias() for p in projections if p.find(exp.AggFunc) is None]
        return self._placed(keys)

    def _placed(self, keys: list[exp.Expr]) -> list[exp.Expr]:
        """*keys*, each that is a position or an alias as the output it names."""
        projections = self.select.selects
        named = {p.alias.lower(): p.unalias() for p in projections if p.alias}
        found = []
        for key in keys:
            if isinstance(key, exp.Literal) and key.is_int:
                at = int(key.this) - 1
                key = projections[at].unalias() if 0 <= at < len(projections) else key
            if isinstance(key, exp.Column) and not key.table and not self._output(key):
                key = named.get(key.name.lower(), key)
            found.append(key)
        return found

    def _merged(self) -> list[list[exp.Expr]]:
        """The keys the reader has one row for each of, if it merges any.

        But for those of a relation joined before: they are the same in each
        row that is repeated. A window over this relation alone is written as
        it is: a test may fix it.
        """
        distinct = self.select.args.get("distinct")
        merged = []
        if self._merges():
            merged.append(self._keys())
        if distinct is not None:
            on = distinct.args.get("on")
            merged.append(
                self._placed(list(on.expressions))
                if on
                else [output.unalias() for output in self.select.selects]
            )
        return [
            [
                self._output(key) or self._computed(key)
                for whole in keys
                for key in (
                    [whole]
                    if whole.find(exp.Window) is not None and self._is_alone(whole)
                    else settling([whole])
                )
                if self._reads(key)
                or not self._sources(key) <= self.before
                or _differs(key)
            ]
            for keys in merged
            if not any(key.is_star for key in keys)
        ]

    def _aggregates(self) -> list[exp.AggFunc]:
        """The aggregates of this SELECT, windows too, not of a query inside it."""
        return [
            node
            for node in self.select.find_all(exp.AggFunc)
            if node.find_ancestor(exp.Select) is self.select
        ]

    def _merges(self) -> bool:
        """Whether this SELECT returns a row per group of what it reads."""
        return self.select.args.get("group") is not None or any(
            node.find_ancestor(exp.Window, exp.Select) is self.select
            for node in self._aggregates()
        )

    def _measures(self) -> list[exp.AggFunc]:
        return [
            node
            for node in self._aggregates()
            if not isinstance(node, _REPEATABLE)
            and not isinstance(node.parent, exp.AggFunc)
            and not isinstance(node.this, exp.Distinct)
        ]

    def _owners(self, measured: list[exp.Expr]) -> set[str]:
        """The relations *measured* reads, none if this one may be among them."""
        owners: set[str] = set()
        for node in measured:
            if self._reads(node):
                return set()
            owners |= self._sources(node)
        return set() if "" in owners else owners

    def uses(self) -> list[Use]:
        passed: list[Use] = []
        merges = self._merges()
        if is_relation(self.select) or not merges:
            met = self._met(set())
            if not merges:
                self._pick(met)
            base = self._use(met, set())
            base.grouped = []
            if is_relation(self.select):
                passed = self._passed_on(base)
            elif not self._measures():
                return [base]
        found = []
        for measure in self._measures():
            tests: list[exp.Expr] = []
            if isinstance(measure.parent, exp.Filter):
                tests.append(measure.parent.expression)
            measured = [node for node in (measure.this,) if isinstance(node, exp.Expr)]
            case = measure.this
            if isinstance(case, exp.Case) and case.this is None:
                branches = case.args.get("ifs") or []
                default = case.args.get("default")
                empty = default is None or isinstance(default, exp.Null)
                zero = isinstance(default, exp.Literal) and default.this == "0"
                if len(branches) == 1 and (
                    empty or (zero and isinstance(measure, exp.Sum))
                ):
                    tests.append(branches[0].this)
                    measured = [branches[0].args["true"]]
            owners = self._owners(measured)
            met = self._met(owners)
            for test in tests:
                self._add(met, test)
            found.append(self._use(met, owners))
        if not found and (not passed or self.select.find(exp.Anonymous) is not None):
            # A function that is not known may add up what it reads.
            found.append(self._use(self._met(set()), set()))
        return found + passed

    def _pick(self, met: _Met) -> None:
        """Add what QUALIFY requires, where it reads this relation alone."""
        named = {p.alias.lower(): p.unalias() for p in self.select.selects if p.alias}
        for test in required(self.select.args.get("qualify")):
            held = exp.Tuple(expressions=[test.copy()])
            for column in list(held.find_all(exp.Column)):
                output = named.get(column.name.lower())
                if not column.table and not self._output(column) and output is not None:
                    column.replace(exp.paren(output.copy()))
            test = held.expressions[0]
            if all(self._output(c) is not None for c in test.find_all(exp.Column)):
                met.tests.append(self._written(test))

    def _passed_on(self, base: Use) -> list[Use]:
        """The uses of the rows this reader, a relation itself, passes on."""
        outputs: Outputs = []
        for projection in self.select.selects:
            value = projection.unalias()
            if isinstance(value, exp.Star) or (
                isinstance(value, exp.Column)
                and isinstance(value.this, exp.Star)
                and value.table.lower() == self.name
            ):
                outputs += self.outputs.items()
                continue
            output = self._output(value)
            outputs.append(
                (
                    projection.alias_or_name.lower(),
                    output if output is not None else self._computed(value),
                )
            )
        merged = self._merged()
        return [
            Use(
                tests=base.tests + use.tests,
                equated=base.equated + use.equated,
                present=base.present + use.present,
                rounded=_without(base.rounded, _without(use.equated, use.rounded))
                + _without(use.rounded, _without(base.equated, base.rounded)),
                grouped=use.grouped,
                merged=merged + use.merged,
                through=[self.select, *use.through],
            )
            for use in uses(self.select, outputs, self.kinds)
        ]
