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
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from .group_grain import matched_table, spreading_matchers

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


def _template_names(alias: str, columns: Iterable[str]) -> list[str]:
    """The names DuckDB gives ``COLUMNS(...) AS alias``, for *columns* matched.

    The alias is a template: ``\\0`` is the column's name, ``\\1`` to ``\\9``
    groups the pattern captured, which are not known here, and ``\\\\`` a
    backslash -- ``"col_\\0"`` names ``col_email``, ``"x_\\1"`` any name
    after ``x_`` (:data:`_UNNAMED`). Without them every output takes the alias.
    """
    parts = re.split(r"(\\\\|\\\d)", alias.lower())
    if len(parts) == 1:
        return [alias.lower()]
    names: list[str] = []
    for column in dict.fromkeys(columns):
        literal, pattern, captured = "", "", False
        for part in parts:
            if part == "\\\\":
                literal, pattern = literal + "\\", pattern + re.escape("\\")
            elif re.fullmatch(r"\\\d", part) and part != "\\0":
                pattern, captured = pattern + ".*", True
            else:
                text = column if part == "\\0" else part
                literal, pattern = literal + text, pattern + re.escape(text)
        names.append(_UNNAMED + pattern if captured else literal)
    return names


#: What answers about values, returning none of them: a count, a comparison,
#: a test (:meth:`_Lineage._value`).
_ANSWERS = (exp.Count, exp.CountIf, exp.ApproxDistinct, exp.Predicate)


def _spread(names: Iterable[str], every: frozenset[Column]) -> _Outputs:
    """Outputs whose places are unknown: each may hold any of *every*."""
    items = tuple((name, every) for name in dict.fromkeys(names))
    return _Outputs(items or (("", every),), ordered=False)


def _renamed(outputs: _Outputs, alias: exp.Expr | None) -> _Outputs:
    """*outputs* under an alias's column list: ``c(e)``, ``AS d(e)``."""
    columns = alias.args.get("columns") if isinstance(alias, exp.TableAlias) else None
    names = [column.name.lower() for column in columns or []]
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
    return _spread(names, before.everything() | after.everything())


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
        self._scopes = {id(scope.expression): scope for scope in root.traverse()}
        self._done: dict[int, _Outputs] = {}
        # Recursive CTEs being worked out, with what is known of them so far.
        self._partial: dict[int, _Outputs] = {}
        self._reread: set[int] = set()
        # Projections being followed: SELECT e AS e names itself.
        self._following: set[int] = set()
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

    @staticmethod
    def _declared(scope: Scope, outputs: _Outputs) -> _Outputs:
        parent = scope.expression.parent
        if isinstance(parent, exp.CTE):
            return _renamed(outputs, parent.args.get("alias"))
        return outputs

    def _compute(self, scope: Scope) -> _Outputs:
        node = scope.expression
        if isinstance(node, exp.SetOperation):
            return self._set_operation(scope, node)
        if isinstance(node, exp.Select):
            items: list[_Item] = []
            ordered = True
            for projection in node.selects:
                part = self._projection(projection, scope)
                items.extend(part.items)
                ordered = ordered and part.ordered
            return _Outputs(tuple(items), ordered)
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
            [name for b in branches for name in b.names()],
            frozenset(c for b in branches for c in b.everything()),
        )

    def _projection(self, projection: exp.Expr, scope: Scope) -> _Outputs:
        star, table, pattern = self._star_of(projection)
        if star is not None:
            sources = self._named(scope, table) if table else _selected(scope)
            merged = not table and self._merges_columns(scope)
            outputs = self._star(star, sources, scope, open_places=merged or pattern)
            applied = self._applied(projection)
            if not applied:
                return outputs
            # * APPLY(upper): upper(name), upper(email) -- and APPLY(count) a
            # count of each column, none of its values.
            values = self._applies_values(projection)
            return _Outputs(
                tuple(
                    (
                        self._applied_name(name, applied),
                        found if values else frozenset(),
                    )
                    for name, found in outputs.items
                ),
                outputs.ordered,
            )
        matchers = spreading_matchers(projection, self._dialect)
        if matchers:
            # COLUMNS(...) making an output per column it matches -- in
            # ClickHouse a column * leaves out too -- each named after it, or
            # all after the alias (DuckDB). Elsewhere it is one output, of its
            # name or alias, its arguments read by _value.
            every = frozenset(self._value(projection, scope))
            applied = self._applied(projection)
            names = [
                self._applied_name(n, applied)
                for matched in matchers
                for node, s in self._matched(scope, matched)
                for n in self._source(node, s).names(hidden=True)
            ]
            if isinstance(projection, exp.Alias) and projection.alias:
                names = _template_names(projection.alias, names)
            return _spread(names, every)
        name = projection.alias_or_name.lower()
        return _Outputs(((name, frozenset(self._value(projection, scope))),))

    @staticmethod
    def _star_of(projection: exp.Expr) -> tuple[exp.Star | None, str, bool]:
        """The star *projection* is, the table it is of, and if a pattern picks.

        ``*``, ``c.*``, ``* ILIKE '%mail%'`` and ``* LIKE 'e%'`` (which sqlglot
        reads as a comparison of the star) all return columns, and so does
        ClickHouse's ``* APPLY(upper)``, each through the function.
        """
        node = projection
        while isinstance(node, exp.Apply):
            node = node.this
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
        return name.lower()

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
    ) -> _Outputs:
        excluded = {
            column.name.lower()
            for key in ("except_", "except")
            for column in star.args.get(key) or []
        }
        # REPLACE (lower(email) AS email): the output keeps its name and place
        # and holds the replacement's value.
        replaced = {
            alias.alias.lower(): frozenset(self._value(alias.this, scope))
            for alias in star.args.get("replace") or []
            if isinstance(alias, exp.Alias)
        }
        renamed = {
            alias.this.name.lower(): alias.alias.lower()
            for alias in star.args.get("rename") or []
            if isinstance(alias, exp.Alias)
        }
        parts = [self._source(node, source) for node, source in sources]
        ordered = not open_places and all(part.ordered for part in parts)
        items: list[_Item] = []
        seen = set()
        for part in parts:
            for name, found in part.items:
                if name in excluded:
                    continue
                seen.add(name)
                items.append((renamed.get(name, name), replaced.get(name, found)))
        for name, found in replaced.items():
            # A column the catalog lacks: its replacement is still returned.
            if name not in seen and name not in excluded:
                items.append((name, found))
                ordered = False
        return _Outputs(tuple(items), ordered)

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
        if isinstance(expr, exp.Column):
            if isinstance(expr.this, exp.Star):
                return self._everything(self._named(scope, expr.table))
            return self._column(expr, scope)
        table = matched_table(expr)
        if table is not None:
            # ClickHouse matches a column * leaves out too (MATERIALIZED, ALIAS).
            return self._everything(self._matched(scope, table), hidden=True)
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
        name = column.name.lower()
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
            else:
                found: set[Column] | None = None
                for node, source in _selected(current):
                    outputs = self._source(node, source)
                    hit = outputs.named(name)
                    if hit is not None and outputs.has(name):
                        found = (found or set()) | hit
                    elif hit is not None:
                        unnamed |= hit
                if found is not None:
                    return found | unnamed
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
                and projection.alias.lower() == name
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
        return _as_read(_renamed(outputs, alias))

    def _table(self, table: exp.Table) -> _Outputs:
        key = id(table)
        if key not in self._tables:
            known = self._catalog(table)
            self._tables[key] = (
                _Outputs(
                    tuple((c.lower(), frozenset({(t, c)})) for t, c in known.columns),
                    known.ordered,
                    tuple((c.lower(), frozenset({(t, c)})) for t, c in known.hidden),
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
