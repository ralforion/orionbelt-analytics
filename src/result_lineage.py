# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Which tables' columns reach a query's result.

``SELECT x.e FROM (SELECT lower(email) AS e FROM users) x`` returns
``users.email``: each output is followed through derived tables, CTEs (also
recursive ones, to a fixed point), set operations (by position, or ``BY
NAME``), column alias lists (``c(e)``, ``AS d(e)``), stars with their
``EXCLUDE``, ``REPLACE`` and ``RENAME``, and scalar subqueries back to the
columns of real tables its value is made of. A column that only decides a value
does not reach the result: one counted (``COUNT(DISTINCT email)``), compared
(``email IS NULL``, ``EXISTS (...)``), tested in a ``CASE``, or used to
partition or filter.

Where a star leaves a column's place open -- a table whose column order the
catalog does not know, a ``USING`` join, a pattern (``* LIKE 'e%'``,
``COLUMNS(...)``) -- names still hold, and whatever reads by position (a set
operation, an alias list) takes every column the star could have put there.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from .group_grain import (
    as_re2,
    matched_table,
    matcher_pattern,
    only_tests,
    spreading_columns,
)

logger = logging.getLogger(__name__)

#: A real table's column, as the caller's catalog names them.
Column = tuple[str, str]


@dataclass(frozen=True)
class Known:
    """A table's columns, as a catalog knows them."""

    columns: tuple[Column, ...]
    #: Whether *columns* are in the database's order, as ``SELECT *`` returns
    #: them.
    ordered: bool
    #: Columns a name reads but ``*`` does not return -- ClickHouse's
    #: MATERIALIZED and ALIAS, MySQL's INVISIBLE -- where *columns* are what
    #: it does.
    hidden: tuple[Column, ...] = ()


#: The columns of a table a query reads; None for a table not known.
Catalog = Callable[[exp.Table], Known | None]

# Rounds a recursive CTE gets to settle. Each round can only add columns, so
# it settles well before; past this, every output takes every column.
_MAX_ROUNDS = 100

_Item = tuple[str, frozenset[Column]]
_Source = exp.Expr | Scope


@dataclass(frozen=True)
class _Outputs:
    """A query's outputs, in order: (lower-cased name, the columns it holds)."""

    items: tuple[_Item, ...] = ()
    #: Whether each output is at its place: False once a star left that open.
    ordered: bool = True
    #: A table's columns a name reads but no star returns (:attr:`Known.hidden`).
    hidden: tuple[_Item, ...] = ()

    def everything(self, hidden: bool = False) -> frozenset[Column]:
        """What the outputs hold, and with *hidden* what a name may read too."""
        items = self.items + self.hidden if hidden else self.items
        return frozenset(c for _, found in items for c in found)

    def named(self, name: str) -> frozenset[Column] | None:
        """What the outputs of *name* hold, and those that may be called it."""
        hits = [
            found
            for output, found in self.items + self.hidden
            if output == name
            or (
                output.startswith(_UNNAMED)
                and re.fullmatch(output[len(_UNNAMED) :], name) is not None
            )
        ]
        return frozenset(c for found in hits for c in found) if hits else None

    def has(self, name: str) -> bool:
        """Whether an output is known to be called *name*."""
        return any(output == name for output, _ in self.items + self.hidden)

    def names(self, hidden: bool = False) -> list[str]:
        return [name for name, _ in self.items + (self.hidden if hidden else ())]


#: Before a pattern, the name of an output called any name it matches: DuckDB's
#: ``COLUMNS(...) AS "x_\1"`` puts a group the pattern captured after ``x_``
#: (:func:`_template_names`).
_UNNAMED = "\x00"


#: A column ``COLUMNS(...)`` matched: its name and what the pattern captured in
#: it -- the name, then each group (``\0``, ``\1``, ...) -- or None where
#: that is not known (:meth:`_Lineage._picks`).
_Pick = tuple[str, tuple[str, ...] | None]
#: A :data:`_Pick` with the source it is of and the columns it holds.
_Picked = tuple[exp.Expr, str, tuple[str, ...] | None, frozenset[Column]]


def _template_names(alias: str, picks: Iterable[_Pick]) -> list[str]:
    """The name DuckDB gives ``COLUMNS(...) AS alias`` for each of the *picks*.

    The alias is a template: ``\\0`` is the column's name, ``\\1`` to ``\\9``
    groups the pattern captured (empty where none), and ``\\\\`` a backslash
    -- ``"col_\\0"`` names ``col_email``, and ``"x_\\1"`` for ``^(.*)mail$``
    ``x_e``. Where the groups are not known, ``"x_\\1"`` names any name after
    ``x_`` (:data:`_UNNAMED`) -- and ``"x_\\1_\\2_y"`` any after ``x_`` and
    before ``_y``, a pattern of one ``.*`` that matches in linear time. Without
    them every output takes the alias.
    """
    parts = re.split(r"(\\\\|\\\d)", alias.lower())
    names: list[str] = []
    for column, groups in picks:
        literal, suffix, captured = "", "", False
        for part in parts:
            if part == "\\\\":
                text = "\\"
            elif not re.fullmatch(r"\\\d", part):
                text = part
            elif groups is not None:
                number = int(part[1])
                text = groups[number].lower() if number < len(groups) else ""
            elif part == "\\0" and not column.startswith(_UNNAMED):
                text = column
            else:
                # A group not known, or the name of an output that is not:
                # any text, and what came since the last is any text too.
                captured, suffix = True, ""
                continue
            if captured:
                suffix += text
            else:
                literal += text
        names.append(
            _UNNAMED + re.escape(literal) + ".*" + re.escape(suffix)
            if captured
            else literal
        )
    return names


#: The longest column name a ``COLUMNS(...)`` pattern is tried on here: Python's
#: re backtracks (:func:`~src.group_grain.as_re2`).
_LONGEST_NAME = 64


#: What answers about values, returning none of them: a count, a comparison,
#: a test (:meth:`_Lineage._value`).
_ANSWERS = (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Predicate)


def _spread(names: Iterable[str], every: frozenset[Column]) -> _Outputs:
    """Outputs whose places are unknown: each may hold any of *every*.

    One for each of *names*, a name given twice twice: DuckDB reads the two
    as ``value`` and ``value_1`` (:func:`_as_read`).
    """
    items = tuple((name, every) for name in names)
    return _Outputs(items or (("", every),), ordered=False)


def _joined_names(*lists: list[str]) -> list[str]:
    """The names of *lists* together, each as often as in the list most has it."""
    names: list[str] = []
    held: Counter[str] = Counter()
    for listed in lists:
        seen: Counter[str] = Counter()
        for name in listed:
            seen[name] += 1
            if seen[name] > held[name]:
                names.append(name)
                held[name] += 1
    return names


def _renamed(
    outputs: _Outputs, alias: exp.Expr | None, fold: Callable[[str], str] = str.lower
) -> _Outputs:
    """*outputs* under an alias's column list: ``c(e)``, ``AS d(e)``.

    Each name as *fold* compares names (:attr:`_Lineage._fold`).
    """
    columns = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
    names = [fold(column.name) for column in columns or []]
    if not names:
        return outputs
    if outputs.ordered and len(outputs.items) >= len(names):
        return _Outputs(
            tuple(
                (names[i] if i < len(names) else name, found)
                for i, (name, found) in enumerate(outputs.items)
            ),
            hidden=outputs.hidden,
        )
    # Which output each name is given is open: each may be any.
    every = outputs.everything()
    return _Outputs(
        tuple((n, every) for n in names) + outputs.items,
        ordered=False,
        hidden=outputs.hidden,
    )


def _grown(before: _Outputs, after: _Outputs) -> _Outputs:
    """*after*, holding at least what *before* did: a fixed point only grows."""
    if not before.items:
        return after
    if before.names() == after.names() and before.ordered == after.ordered:
        return _Outputs(
            tuple(
                (name, old | new)
                for (name, old), (_, new) in zip(before.items, after.items, strict=True)
            ),
            after.ordered,
        )
    names = before.names() + after.names()
    if len(set(before.names())) == len(before.items) and len(set(after.names())) == len(
        after.items
    ):
        # Named once each, as BY NAME has them: grown name by name.
        return _Outputs(
            tuple(
                (
                    name,
                    (before.named(name) or frozenset())
                    | (after.named(name) or frozenset()),
                )
                for name in dict.fromkeys(names)
            ),
            ordered=False,
        )
    return _spread(
        _joined_names(before.names(), after.names()),
        before.everything() | after.everything(),
    )


def _as_read(outputs: _Outputs) -> _Outputs:
    """*outputs* as a query reading them sees them: each name once.

    DuckDB renames a repeated output -- ``SELECT segment AS email, email``
    reads as ``email`` and ``email_1``, a third as ``email_2``, and one already
    named ``email_1`` as ``email_1_1`` -- and ``email`` means the first. Other
    databases refuse the repeat, so its names are no other reading's.
    """
    used: set[str] = set()
    named: list[_Item] = []
    for name, found in outputs.items:
        unique, suffix = name, 0
        while unique in used and not name.startswith(_UNNAMED):
            suffix += 1
            unique = f"{name}_{suffix}"
        used.add(unique)
        named.append((unique, found))
    if outputs.ordered or len(used) == len(set(outputs.names())):
        return _Outputs(tuple(named), outputs.ordered, outputs.hidden)
    # Which repeat came first is open: each of a name's repeats may be any.
    of_name: dict[str, frozenset[Column]] = {}
    for name, found in outputs.items:
        of_name[name] = of_name.get(name, frozenset()) | found
    return _Outputs(
        tuple(
            (unique, of_name[name])
            for (name, _), (unique, _) in zip(outputs.items, named, strict=True)
        ),
        ordered=False,
        hidden=outputs.hidden,
    )


def _matched_star(matcher: exp.Expr) -> tuple[exp.Star | None, str]:
    """The star of DuckDB's ``COLUMNS(* ...)`` *matcher*, and the table it is of.

    ``COLUMNS(c.* EXCLUDE (email))`` is ``c``'s; None for a pattern, a list or
    a lambda.
    """
    argument = matcher.this if isinstance(matcher, exp.Columns) else None
    if isinstance(argument, exp.Column) and isinstance(argument.this, exp.Star):
        return argument.this, argument.table
    return (argument, "") if isinstance(argument, exp.Star) else (None, "")


def _replacement_name(value: exp.Expr) -> str:
    """What DuckDB calls ``f(COLUMNS(* REPLACE (value AS c)))``, for ``c``.

    The column *value* is, or a ``COALESCE`` or ``IFNULL`` of it first --
    ``lower(coalesce(email, ''))`` is ``email`` -- and else the expression's
    text, some name that is no plain word (:data:`_UNNAMED`).
    """
    value = value.unnest()
    while isinstance(value, exp.Coalesce):
        value = value.this.unnest()
    if isinstance(value, exp.Column):
        return value.name
    return _UNNAMED + ".*[^a-z0-9_].*"


def _same(name: str) -> str:
    return name


def _selected(scope: Scope) -> list[tuple[exp.Expr, _Source]]:
    """*scope*'s FROM and JOIN sources, in order, each with its node."""
    return [(node, source) for node, source in scope.selected_sources.values()]


def result_columns(
    parsed: exp.Expr, catalog: Catalog, dialect: str = ""
) -> set[Column]:
    """The real tables' columns whose values *parsed* returns.

    Args:
        parsed: The parsed query.
        catalog: The columns of each table it reads.
        dialect: The sqlglot dialect it is written in, which decides how
            ``COLUMNS(...)`` and ``APPLY`` read (:func:`spreading_matchers`).

    Returns:
        (table, column) pairs, as *catalog* names them.
    """
    root = build_scope(parsed)
    if root is None:
        return set()
    return set(_Lineage(root, catalog, dialect).outputs(root).everything())


class _Lineage:
    """Each scope's outputs, with the real columns each is made of."""

    def __init__(self, root: Scope, catalog: Catalog, dialect: str = "") -> None:
        self._catalog = catalog
        self._dialect = dialect
        #: A name as the dialect compares names: ClickHouse tells ``Email``
        #: from ``email``, the others do not.
        self._fold: Callable[[str], str] = (
            _same if dialect == "clickhouse" else str.lower
        )
        self._scopes = {id(scope.expression): scope for scope in root.traverse()}
        self._done: dict[int, _Outputs] = {}
        # Recursive CTEs being worked out, with what is known of them so far.
        self._partial: dict[int, _Outputs] = {}
        self._reread: set[int] = set()
        # Projections being followed: SELECT e AS e names itself.
        self._following: set[int] = set()
        # COLUMNS(...) read for one column it matches, and what that holds.
        self._bound: dict[int, frozenset[Column]] = {}
        # Each table read, as the catalog knows it.
        self._tables: dict[int, _Outputs] = {}

    def outputs(self, scope: Scope) -> _Outputs:
        """*scope*'s outputs, under its CTE's column list if it has one."""
        key = id(scope.expression)
        if key in self._done:
            return self._done[key]
        if key in self._partial:
            # A recursive CTE reading itself: what it holds so far.
            self._reread.add(key)
            return self._partial[key]
        self._partial[key] = self._seed(scope)
        result = self._partial[key]
        for _ in range(_MAX_ROUNDS):
            self._reread.discard(key)
            known = set(self._done)
            computed = self._declared(scope, self._compute(scope))
            if key not in self._reread:
                # Not recursive: what the query says, and no more.
                result = computed
                break
            result = _grown(self._partial[key], computed)
            if result == self._partial[key]:
                break
            # Another round: what was worked out from the last guess is redone.
            self._partial[key] = result
            for stale in set(self._done) - known:
                del self._done[stale]
        else:
            logger.debug("Recursive CTE lineage did not settle; widened")
            result = _spread(result.names(), result.everything())
        del self._partial[key]
        self._done[key] = result
        return result

    def _seed(self, scope: Scope) -> _Outputs:
        """What a recursive CTE holds before it reads itself: its first branch."""
        if (
            isinstance(scope.expression, exp.SetOperation)
            and scope.set_operation_scopes
        ):
            return self._declared(scope, self.outputs(scope.set_operation_scopes[0]))
        return _Outputs()

    def _declared(self, scope: Scope, outputs: _Outputs) -> _Outputs:
        parent = scope.expression.parent
        if isinstance(parent, exp.CTE):
            return _renamed(outputs, parent.args.get("alias"), self._fold)
        return outputs

    def _compute(self, scope: Scope) -> _Outputs:
        node = scope.expression
        if isinstance(node, exp.SetOperation):
            return self._set_operation(scope, node)
        if isinstance(node, exp.Select):
            items: list[_Item] = []
            hidden: list[_Item] = []
            ordered = True
            for projection in node.selects:
                part = self._projection(projection, scope)
                items.extend(part.items)
                hidden.extend(part.hidden)
                ordered = ordered and part.ordered
            return _Outputs(tuple(items), ordered, tuple(hidden))
        return _Outputs()

    def _set_operation(self, scope: Scope, node: exp.SetOperation) -> _Outputs:
        branches = [self.outputs(branch) for branch in scope.set_operation_scopes]
        if isinstance(node, exp.Except):
            # Rows of the first branch only.
            branches = branches[:1]
        if not branches:
            return _Outputs()
        if node.args.get("by_name"):
            names = dict.fromkeys(name for b in branches for name in b.names())
            return _Outputs(
                tuple(
                    (name, frozenset(c for b in branches for c in b.named(name) or ()))
                    for name in names
                ),
                all(b.ordered for b in branches),
            )
        first = branches[0]
        if all(b.ordered and len(b.items) == len(first.items) for b in branches):
            return _Outputs(
                tuple(
                    (name, frozenset(c for b in branches for c in b.items[i][1]))
                    for i, (name, _) in enumerate(first.items)
                )
            )
        # By position, with a place left open: every output may be any.
        return _spread(
            _joined_names(*(b.names() for b in branches)),
            frozenset(c for b in branches for c in b.everything()),
        )

    def _projection(self, projection: exp.Expr, scope: Scope) -> _Outputs:
        star, table, pattern = self._star_of(projection)
        if star is not None:
            sources = self._named(scope, table) if table else _selected(scope)
            merged = not table and self._merges_columns(scope)
            outputs = self._star(
                star,
                sources,
                scope,
                open_places=merged or pattern,
                once=self._once(scope) if not table else {},
            )
            applied = self._applied(projection)
            if not applied:
                return outputs
            # * APPLY(upper): upper(name), upper(email) -- and APPLY(count) a
            # count of each column, none of its values.
            values = self._applies_values(projection)

            def through(items: tuple[_Item, ...]) -> tuple[_Item, ...]:
                return tuple(
                    (
                        self._applied_name(name, applied),
                        found if values else frozenset(),
                    )
                    for name, found in items
                )

            return _Outputs(
                through(outputs.items), outputs.ordered, through(outputs.hidden)
            )
        matchers = spreading_columns(projection, self._dialect)
        if matchers:
            # COLUMNS(...) making an output per column it matches -- in
            # ClickHouse a column * leaves out too -- each named after it, or
            # all after the alias (DuckDB), and made of it as the output is
            # (a count of it of none). Elsewhere it is one output, of its name
            # or alias, its arguments read by _value.
            applied = self._applied(projection)
            joined = self._join_names(scope)
            # DuckDB reads two of one pattern in step, a column at a time (and
            # refuses two patterns): the outputs are the first one's.
            lockstep = len({m.sql() for m in matchers}) == 1
            read = [
                (m, self._picks(scope, m)) for m in matchers[: 1 if lockstep else None]
            ]
            # A USING or NATURAL join returns the two columns of a name as one.
            ordered = (
                lockstep
                and all(in_order for _, (_, _, in_order) in read)
                and not self._merges_columns(scope)
            )
            picks = [(m, pick) for m, (found, _, _) in read for pick in found]
            if any(matched_table(m) == "" for m in matchers):
                picks = self._folded_once(picks, self._once(scope))
            names: list[str] = []
            made: list[frozenset[Column]] = []
            others: list[_Item] = []
            for matcher, (node, name, _, found) in picks:
                bound = matchers if lockstep else [matcher]
                self._bound.update((id(m), found) for m in bound)
                try:
                    value = frozenset(self._value(projection, scope))
                finally:
                    for m in bound:
                        del self._bound[id(m)]
                named, also = self._as_joined(name, joined.get(id(node)))
                names.append(self._applied_name(named, applied))
                made.append(value)
                others += [(self._applied_name(n, applied), value) for n in also]
            if isinstance(projection, exp.Alias) and projection.alias:
                names = _template_names(
                    projection.alias, [(n, groups) for _, (_, n, groups, _) in picks]
                )
            # One output each, in order where known: two named alike are read
            # apart (value, value_1), and _as_read tells which is which.
            items = tuple(zip(names, made, strict=True))
            if not items:
                return _spread([], frozenset(self._value(projection, scope)))
            return _Outputs(items, ordered, hidden=tuple(dict.fromkeys(others)))
        found = frozenset(self._value(projection, scope))
        name = self._fold(projection.alias_or_name)
        if (
            isinstance(projection, exp.Column)
            and projection.table
            and not isinstance(projection.this, exp.Star)
        ):
            # ClickHouse names d.email so where another relation has an email.
            joined = self._join_names(scope)
            relations = self._named(scope, projection.table)
            if len(relations) == 1:
                name, also = self._as_joined(name, joined.get(id(relations[0][0])))
                return _Outputs(
                    ((name, found),), hidden=tuple((n, found) for n in also)
                )
        return _Outputs(((name, found),))

    @staticmethod
    def _star_of(projection: exp.Expr) -> tuple[exp.Star | None, str, bool]:
        """The star *projection* is, the table it is of, and if a pattern picks.

        ``*``, ``c.*``, ``* ILIKE '%mail%'`` and ``* LIKE 'e%'`` (which sqlglot
        reads as a comparison of the star) all return columns, and so does
        ClickHouse's ``* APPLY(upper)``, each through the function. DuckDB's
        ``COLUMNS(* REPLACE (...))``, an output by itself, is its star.
        """
        node = projection
        while isinstance(node, exp.Apply):
            node = node.this
        matcher = node.unnest()
        if isinstance(matcher, exp.Columns) and not matcher.args.get("unpack"):
            star, table = _matched_star(matcher)
            if star is not None:
                return star, table, star.args.get("ilike") is not None
        pattern = isinstance(node, exp.Not)
        node = node.this if pattern else node
        if isinstance(node, exp.Predicate) and isinstance(
            node.this, (exp.Star, exp.Column)
        ):
            node, pattern = node.this, True
        if isinstance(node, exp.Star):
            return node, "", pattern or node.args.get("ilike") is not None
        if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
            star = node.this
            return star, node.table, pattern or star.args.get("ilike") is not None
        return None, "", False

    @staticmethod
    def _applied(projection: exp.Expr) -> list[exp.Expr]:
        """The functions of the ``APPLY`` around *projection*, innermost first."""
        functions: list[exp.Expr] = []
        node = projection
        while isinstance(node, exp.Apply):
            functions.insert(0, node.expression)
            node = node.this
        return functions

    def _applied_name(self, name: str, functions: list[exp.Expr]) -> str:
        """*name* as ClickHouse names it through *functions*: ``upper(email)``."""
        for function in functions:
            called = (
                function.name
                if isinstance(function, (exp.Var, exp.Identifier, exp.Column))
                else function.sql(self._dialect)
            )
            name = f"{called}({name})"
        return self._fold(name)

    def _applies_values(self, projection: exp.Expr) -> bool:
        """Whether each ``APPLY(f)`` around *projection* returns values.

        ``f`` of a column, read as :meth:`_value` reads it: ``count``,
        ``countIf`` and ``uniq`` answer about the values, returning none.
        """
        for function in self._applied(projection):
            called: exp.Expr | None = function
            if isinstance(function, (exp.Var, exp.Identifier, exp.Column)):
                try:
                    called = exp.func(
                        function.name, exp.column("_"), dialect=self._dialect
                    )
                except (SqlglotError, ValueError, TypeError, KeyError):
                    called = None
            if isinstance(called, _ANSWERS):
                return False
        return True

    def _star(
        self,
        star: exp.Star,
        sources: list[tuple[exp.Expr, _Source]],
        scope: Scope,
        open_places: bool,
        once: dict[str, frozenset[int]] | None = None,
        inside: bool = False,
    ) -> _Outputs:
        """The outputs *star* makes of *sources*, a column *once* folds once.

        *inside* a function or under an alias (``upper(COLUMNS(* REPLACE
        (email AS segment)))``), DuckDB names each output after the column it
        is made of -- ``email``, whatever ``REPLACE`` or ``RENAME`` calls it
        -- and after the whole expression where ``REPLACE`` gives one
        (``upper(lower(email))``), any name that is no plain word.
        """
        once = once or {}
        excluded: set[str] = set()
        patterns: list[re.Pattern[str]] = []
        for column in star.args.get("except_") or []:
            literal = isinstance(column, exp.Literal) and column.is_string
            if literal and self._dialect != "duckdb":
                # ClickHouse reads a string as a pattern, found anywhere in a
                # column's name, case and all (EXCEPT ('^id$')). One not read
                # here may leave out any: each is kept, none in its place.
                # Where the dialect is not known, it may be a name too.
                pattern = as_re2(column.name)
                if self._dialect == "clickhouse" and pattern is not None:
                    patterns.append(pattern)
                    continue
                open_places = True
                if self._dialect == "clickhouse":
                    continue
            excluded.add(self._fold(column.name))
        # REPLACE (lower(email) AS email): the output keeps its name and place
        # and holds the replacement's value.
        replaced = {
            self._fold(alias.alias): frozenset(self._value(alias.this, scope))
            for alias in star.args.get("replace") or []
            if isinstance(alias, exp.Alias)
        }
        renamed = {
            self._fold(alias.this.name): self._fold(alias.alias)
            for alias in star.args.get("rename") or []
            if isinstance(alias, exp.Alias)
        }
        if inside:
            renamed = {
                self._fold(alias.alias): self._fold(_replacement_name(alias.this))
                for alias in star.args.get("replace") or []
                if isinstance(alias, exp.Alias)
            }
        joined = self._join_names(scope)
        parts = [(node, self._source(node, source)) for node, source in sources]
        ordered = not open_places and all(part.ordered for _, part in parts)
        items: list[_Item] = []
        others: list[_Item] = []
        seen = set()
        # A column a USING or NATURAL join folds: where it is, of both values.
        first: dict[str, int] = {}
        for node, part in parts:
            for name, found in part.items:
                if name in excluded or any(p.search(name) for p in patterns):
                    continue
                seen.add(name)
                value = replaced.get(name, found)
                if id(node) in once.get(name, ()):
                    if name in first:
                        at = first[name]
                        items[at] = (items[at][0], items[at][1] | value)
                        continue
                    first[name] = len(items)
                named, also = self._as_joined(
                    renamed.get(name, name), joined.get(id(node))
                )
                items.append((named, value))
                others += [(n, value) for n in also]
                if name.startswith(_UNNAMED):
                    # An output whose name is not known may be one RENAME names.
                    for old, new in renamed.items():
                        if re.fullmatch(name[len(_UNNAMED) :], old):
                            items.append((new, found))
                            ordered = False
        for name, found in replaced.items():
            # A column the catalog lacks: its replacement is still returned.
            if name not in seen and name not in excluded:
                items.append((renamed.get(name, name) if inside else name, found))
                ordered = False
        return _Outputs(tuple(items), ordered, tuple(others))

    def _once(self, scope: Scope) -> dict[str, frozenset[int]]:
        """Each column a USING or NATURAL join of *scope* folds into one.

        By name, the relations folded into it (by node): ``*`` and
        ``COLUMNS(...)`` return it once -- DuckDB reads ``SELECT
        COLUMNS('^id$') AS value, email AS value_1 ... USING (id)`` as
        ``value`` and ``value_1``, the email -- and another relation's
        column of that name apart. A join folds a name with the one
        relation before it that has it, or with the column an earlier join
        folded where only its relations have it; DuckDB folds a ``USING``
        column into that one even beside another relation of the name.
        Where neither holds, nothing is folded: a name may be one more.
        """
        node = scope.expression
        if not isinstance(node, exp.Select):
            return {}
        relations = {
            key.lower(): (relation, set(self._source(relation, source).names()))
            for key, (relation, source) in scope.selected_sources.items()
        }
        from_ = node.args.get("from_") or node.args.get("from")
        before = [(from_.this.alias_or_name or "").lower()] if from_ is not None else []
        folds: dict[str, set[str]] = {}
        for join in node.args.get("joins") or []:
            joined = (join.this.alias_or_name or "").lower()
            theirs = relations.get(joined, (None, set()))[1]
            using = join.args.get("using")
            if using:
                names = {self._fold(column.name) for column in using}
            elif (join.args.get("method") or "").upper() == "NATURAL":
                names = {
                    n
                    for n in theirs
                    if any(n in relations[b][1] for b in before if b in relations)
                }
            else:
                names = set()
            for name in names:
                holders = {
                    b for b in before if b in relations and name in relations[b][1]
                }
                fold = folds.get(name)
                if fold is not None and (
                    holders <= fold or (using and self._dialect == "duckdb")
                ):
                    folds[name] = fold | {joined}
                elif fold is None and len(holders) == 1:
                    folds[name] = holders | {joined}
            if not only_tests(join, self._dialect):
                before.append(joined)
        return {
            name: frozenset(id(relations[a][0]) for a in aliases if a in relations)
            for name, aliases in folds.items()
        }

    @staticmethod
    def _folded_once(
        picks: list[tuple[exp.Expr, _Picked]], once: dict[str, frozenset[int]]
    ) -> list[tuple[exp.Expr, _Picked]]:
        """*picks* with a folded column (:meth:`_once`) once, holding each's."""
        kept: list[tuple[exp.Expr, _Picked]] = []
        first: dict[str, int] = {}
        for matcher, (node, name, groups, found) in picks:
            if id(node) in once.get(name, ()):
                if name in first:
                    at = first[name]
                    held_by, (kept_node, kept_name, kept_groups, kept_found) = kept[at]
                    kept[at] = (
                        held_by,
                        (kept_node, kept_name, kept_groups, kept_found | found),
                    )
                    continue
                first[name] = len(kept)
            kept.append((matcher, (node, name, groups, found)))
        return kept

    @staticmethod
    def _merges_columns(scope: Scope) -> bool:
        """Whether a ``USING`` or ``NATURAL`` join folds columns in ``*``."""
        return any(
            join.args.get("using")
            or (join.args.get("method") or "").upper() == "NATURAL"
            for join in scope.expression.args.get("joins") or []
        )

    def _value(self, expr: exp.Expr, scope: Scope) -> set[Column]:
        """The real columns *expr*'s value is made of."""
        if id(expr) in self._bound:
            return set(self._bound[id(expr)])
        if isinstance(expr, exp.Column):
            if isinstance(expr.this, exp.Star):
                return self._everything(self._named(scope, expr.table))
            return self._column(expr, scope)
        if matched_table(expr) is not None:
            # ClickHouse matches a column * leaves out too (MATERIALIZED, ALIAS).
            return self._picks(scope, expr)[1]
        # A count, a comparison or a test answers about values, returning none.
        if isinstance(expr, _ANSWERS):
            return set()
        if isinstance(expr, exp.Apply):
            # COLUMNS(...) APPLY(f): f of each column.
            return (
                self._value(expr.this, scope) if self._applies_values(expr) else set()
            )
        # A CASE or IF returns its branches; its conditions only choose one.
        if isinstance(expr, exp.Case):
            branches = [b.args.get("true") for b in expr.args.get("ifs") or []]
            return self._values([*branches, expr.args.get("default")], scope)
        if isinstance(expr, exp.If):
            return self._values([expr.args.get("true"), expr.args.get("false")], scope)
        # PARTITION BY and ORDER BY of a window, FILTER of an aggregate: what
        # rows a value is taken over, not the value.
        if isinstance(expr, (exp.Window, exp.Filter)):
            return self._value(expr.this, scope)
        if isinstance(expr, (exp.Subquery, exp.Query)):
            query = expr.this if isinstance(expr, exp.Subquery) else expr
            subquery = self._scopes.get(id(query))
            return set(self.outputs(subquery).everything()) if subquery else set()
        return self._values(list(expr.iter_expressions()), scope)

    def _values(self, exprs: list[exp.Expr | None], scope: Scope) -> set[Column]:
        """The real columns the values of *exprs* are made of."""
        found: set[Column] = set()
        for expr in exprs:
            if expr is not None:
                found |= self._value(expr, scope)
        return found

    def _column(self, column: exp.Column, scope: Scope) -> set[Column]:
        """What *column* reads, in *scope* or, correlated, an enclosing one."""
        name = self._fold(column.name)
        qualifier = column.table
        current: Scope | None = scope
        # What outputs whose names are not known hold: the name may be one
        # of theirs, or read further out.
        unnamed: set[Column] = set()
        while current is not None:
            if qualifier:
                sources = self._named(current, qualifier)
                if sources:
                    return {
                        c
                        for node, source in sources
                        for c in self._source(node, source).named(name) or ()
                    }
                if self._dialect == "clickhouse":
                    # d.email of a subquery: the output ClickHouse names so
                    # (_join_names), as `d.email` would read it.
                    hits = [
                        hit
                        for node, source in _selected(current)
                        if (
                            hit := self._source(node, source).named(
                                f"{self._fold(qualifier)}.{name}"
                            )
                        )
                        is not None
                    ]
                    if hits:
                        return {c for hit in hits for c in hit}
            else:
                found: set[Column] | None = None
                here: set[Column] = set()
                for node, source in _selected(current):
                    outputs = self._source(node, source)
                    hit = outputs.named(name)
                    if hit is not None and outputs.has(name):
                        found = (found or set()) | hit
                    elif hit is not None:
                        here |= hit
                if found is not None:
                    # DuckDB refuses a name two relations hold: an output of
                    # another whose name is not known is not it -- unless a
                    # USING or NATURAL join folds the two into one.
                    if self._dialect != "duckdb" or self._merges_columns(current):
                        found |= here
                    return found | unnamed
                unnamed |= here
                # A whole row: SELECT to_json(u) FROM users u.
                rows = self._named(current, name)
                if rows:
                    return self._everything(rows) | unnamed
                # An earlier output of the same SELECT (DuckDB, Snowflake).
                earlier = self._output_named(current, name, column)
                if earlier is not None:
                    return earlier | unnamed
            current = current.parent if current.is_subquery else None
        return unnamed

    def _output_named(
        self, scope: Scope, name: str, column: exp.Column
    ) -> set[Column] | None:
        node = scope.expression
        if not isinstance(node, exp.Select):
            return None
        for projection in node.selects:
            if (
                isinstance(projection, exp.Alias)
                and self._fold(projection.alias) == name
                and id(projection) not in self._following
                and column.find_ancestor(exp.Alias) is not projection
            ):
                self._following.add(id(projection))
                try:
                    return self._value(projection.this, scope)
                finally:
                    self._following.discard(id(projection))
        return None

    def _matched(self, scope: Scope, table: str) -> list[tuple[exp.Expr, _Source]]:
        """The sources ``COLUMNS(...)`` of *table* matches: all, for ``""``."""
        return self._named(scope, table) if table else _selected(scope)

    def _picks(
        self, scope: Scope, matcher: exp.Expr
    ) -> tuple[list[_Picked], set[Column], bool]:
        """The columns ``COLUMNS(...)`` *matcher* matches, what they hold, if in order.

        Each as the source it is of, its name, what the pattern captured in it
        (:data:`_Pick`) and what it holds. Over a table the catalog knows, by
        a pattern Python reads as RE2 does (:func:`as_re2`), only the columns
        it matches, as the database spells them, in its order -- known if the
        catalog knows the table's and none matched is one ``*`` leaves out;
        elsewhere any column may be one, and what it captured is not known.
        DuckDB's ``COLUMNS(* EXCLUDE (...) REPLACE (...))`` matches what the
        star returns, a replaced column holding its replacement's value.
        """
        star, of = _matched_star(matcher)
        if star is not None:
            outputs = self._star(
                star,
                self._matched(scope, of),
                scope,
                open_places=star.args.get("ilike") is not None,
                once=self._once(scope) if not of else {},
                inside=True,
            )
            return (
                [(matcher, name, None, found) for name, found in outputs.items],
                set(outputs.everything()),
                outputs.ordered,
            )
        pattern = matcher_pattern(matcher)
        picks: list[_Picked] = []
        ordered = True
        for node, source in self._matched(scope, matched_table(matcher) or ""):
            spelled = self._spelled(node, source) if pattern is not None else None
            if pattern is None or spelled is None or not isinstance(source, exp.Table):
                outputs = self._source(node, source)
                picks += [
                    (node, name, None, found)
                    for name, found in outputs.items + outputs.hidden
                ]
                ordered = False
                continue
            table = self._table(source)
            left_out = {column for _, found in table.hidden for column in found}
            ordered = ordered and table.ordered
            for column in spelled:
                match = pattern.search(column[1])
                if match is not None:
                    groups = (column[1], *(group or "" for group in match.groups()))
                    name = self._fold(column[1])
                    picks.append((node, name, groups, frozenset({column})))
                    ordered = ordered and column not in left_out
        values = {column for *_, found in picks for column in found}
        return picks, values, ordered

    def _spelled(self, node: exp.Expr, source: _Source) -> list[Column] | None:
        """A table's columns, as the catalog spells them; None if not all known.

        Only where every one is short ASCII (:data:`_LONGEST_NAME`) and keeps
        its name: no column alias list renames it.
        """
        if not isinstance(source, exp.Table):
            return None
        alias = node.args.get("alias")
        if isinstance(alias, exp.TableAlias) and alias.args.get("columns"):
            return None
        outputs = self._table(source)
        columns = [c for _, found in outputs.items + outputs.hidden for c in found]
        if any(
            len(name) > _LONGEST_NAME or not (name.isascii() and name.isprintable())
            for _, name in columns
        ):
            return None
        return columns

    def _join_names(self, scope: Scope) -> dict[int, tuple[str, frozenset[str], bool]]:
        """How ClickHouse names each relation's columns among *scope*'s outputs.

        By the relation's node: its alias or name, the columns another
        relation has one of the name of (a ``USING`` column aside), and if
        there are more than two. ClickHouse calls such a column ``d.email``
        -- of the second relation of two, of each of more -- wherever it is
        an output, through ``*``, ``COLUMNS(...)`` or ``d.email``, and before
        24.3 every column of more than two (``c.name``). {} elsewhere.
        """
        node = scope.expression
        if self._dialect != "clickhouse" or not isinstance(node, exp.Select):
            return {}
        relations = list(scope.selected_sources.items())
        if len(relations) < 2:
            return {}
        merged = {
            self._fold(column.name)
            for join in node.args.get("joins") or []
            for column in join.args.get("using") or []
        }
        held = [
            frozenset(self._source(relation, source).names(hidden=True))
            for _, (relation, source) in relations
        ]
        counts = Counter(name for names in held for name in names)
        shared = {name for name, count in counts.items() if count > 1} - merged
        many = len(relations) > 2
        return {
            id(relation): (
                self._fold(key),
                held[i] & shared if many or i else frozenset(),
                many,
            )
            for i, (key, (relation, _)) in enumerate(relations)
        }

    @staticmethod
    def _as_joined(
        name: str, joined: tuple[str, frozenset[str], bool] | None
    ) -> tuple[str, list[str]]:
        """*name* as ClickHouse names the output (:meth:`_join_names`).

        With the names it may have instead, which a reference may read it by:
        before 24.3, each output of more than two relations is qualified.
        """
        if joined is None:
            return name, []
        key, shared, many = joined
        if name in shared:
            return f"{key}.{name}", []
        return name, [f"{key}.{name}"] if many else []

    @staticmethod
    def _named(scope: Scope, name: str) -> list[tuple[exp.Expr, _Source]]:
        """The FROM or JOIN sources of *scope* called *name*."""
        return [
            pair
            for key, pair in scope.selected_sources.items()
            if key.lower() == name.lower()
        ]

    def _source(self, node: exp.Expr, source: _Source) -> _Outputs:
        """What a FROM or JOIN source returns, under its alias's column list."""
        if isinstance(source, Scope):
            outputs = self.outputs(self._recursive_cte(source) or source)
        elif isinstance(source, exp.Table):
            outputs = self._table(source)
        else:
            return _Outputs(ordered=False)
        alias = node.args.get("alias")
        if alias is None and isinstance(source, Scope):
            # A derived table's node is its SELECT; the alias is the subquery's.
            parent = source.expression.parent
            if isinstance(parent, exp.Subquery):
                alias = parent.args.get("alias")
        return _as_read(_renamed(outputs, alias, self._fold))

    def _table(self, table: exp.Table) -> _Outputs:
        key = id(table)
        if key not in self._tables:
            known = self._catalog(table)
            self._tables[key] = (
                _Outputs(
                    tuple(
                        (self._fold(c), frozenset({(t, c)})) for t, c in known.columns
                    ),
                    known.ordered,
                    tuple(
                        (self._fold(c), frozenset({(t, c)})) for t, c in known.hidden
                    ),
                )
                if known is not None
                else _Outputs(ordered=False)
            )
        return self._tables[key]

    def _recursive_cte(self, source: Scope) -> Scope | None:
        """The whole CTE, when *source* is a recursive CTE reading itself.

        sqlglot resolves that reference to the CTE's first branch alone, so
        what later rounds add, and the CTE's column list, would be missed.
        """
        top = None
        parent = source.expression.parent
        while isinstance(parent, exp.SetOperation):
            top, parent = parent, parent.parent
        if top is not None and isinstance(parent, exp.CTE):
            return self._scopes.get(id(top))
        return None

    def _everything(
        self, sources: list[tuple[exp.Expr, _Source]], hidden: bool = False
    ) -> set[Column]:
        return {
            column
            for node, source in sources
            for column in self._source(node, source).everything(hidden)
        }
