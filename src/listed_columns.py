# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1
"""Tables read by the names a query's alias lists, as tables of their own.

``FROM orders AS o(order_id, buyer, amount)`` gives the columns of ``orders``
other names, by place. SQL then knows them by those only, however it names
them: ``amount``, ``USING (order_id)``, ``COLUMNS('am.*')``, ``o.*``. So it is
not the query that is rewritten but the schema it is judged against: one whose
``orders`` has these columns, and its keys and relationships with them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import product
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .obqc_validator import ColumnSchema, OntologySchema, TableSchema


@dataclass(frozen=True)
class Listing:
    """One way a query reads a table: under which names its columns go."""

    #: The table, lower-cased.
    table: str
    #: What the schema is to call it read so; the table's own name or a new one.
    name: str
    #: The names an alias lists, lower-cased; empty for the columns' own.
    listed: tuple[str, ...]

    def names(self, schema: TableSchema) -> dict[str, str] | None:
        """The name each column of *schema*, lower-cased, goes by; None if unknown.

        By their places, where the ontology has them. An alias may name the
        first columns only; the others keep theirs, and so do those ``*``
        leaves out (MySQL's ``INVISIBLE``), which have no place.
        """
        own = {key: column.name for key, column in schema.columns.items()}
        if not self.listed:
            return own
        width = schema.star_width()
        if width is None or len(self.listed) > width or schema.case_twins():
            return None
        places = {
            column.ordinal: key
            for key, column in schema.columns.items()
            if column.ordinal is not None
        }
        for place, name in enumerate(self.listed, start=1):
            own[places[place]] = name
        return own if len({name.lower() for name in own.values()}) == len(own) else None


def _read_as(schema: TableSchema, listing: Listing) -> TableSchema:
    """*schema* as *listing* reads it."""
    names = listing.names(schema)
    if names is None:
        # Which column has which name is not known: it has the listed ones,
        # and may have any of its own.
        from .obqc_validator import ColumnSchema

        unknown = {
            name: ColumnSchema(
                name=name,
                table_name=listing.name,
                sql_data_type="VARCHAR",
                sql_type_declared=False,
            )
            for name in listing.listed
            if name not in schema.columns
        }
        return replace(
            schema,
            name=listing.name,
            columns={**schema.columns, **unknown},
            all_columns=[*schema.all_columns, *unknown.values()],
            star_columns=None,
        )

    def named(column: ColumnSchema) -> ColumnSchema:
        return replace(
            column,
            name=names.get(column.name.lower(), column.name),
            table_name=listing.name,
        )

    return replace(
        schema,
        name=listing.name,
        columns={names[key].lower(): named(c) for key, c in schema.columns.items()},
        primary_keys=[names.get(key.lower(), key) for key in schema.primary_keys],
        all_columns=[named(column) for column in schema.all_columns],
    )


def schema_as_read(
    schema: OntologySchema, listings: Iterable[Listing]
) -> OntologySchema:
    """*schema* with each table of *listings* once for each way it is read."""
    ways: dict[str, list[Listing]] = {}
    for listing in listings:
        ways.setdefault(listing.table, []).append(listing)

    def reads(table: str) -> list[tuple[str, dict[str, str]]]:
        """Each name of *table*, and its columns' names there."""
        key = table.lower()
        if key not in ways:
            return [(table, {})]
        return [(way.name, way.names(schema.tables[key]) or {}) for way in ways[key]]

    tables = {key: table for key, table in schema.tables.items() if key not in ways}
    for key, read in ways.items():
        for listing in read:
            tables[listing.name.lower()] = _read_as(schema.tables[key], listing)

    relationships = {}
    for rel_key, rel in schema.relationships.items():
        if not {rel.from_table.lower(), rel.to_table.lower()} & ways.keys():
            relationships[rel_key] = rel
            continue
        for (child, child_names), (parent, parent_names) in product(
            reads(rel.from_table), reads(rel.to_table)
        ):
            pairs = tuple(
                (child_names.get(a.lower(), a), parent_names.get(b.lower(), b))
                for a, b in rel.pairs
            )
            relationships[f"{rel_key} {child} {parent}"] = replace(
                rel,
                from_table=child,
                from_column=pairs[0][0],
                to_table=parent,
                to_column=pairs[0][1],
                join_condition=" AND ".join(
                    f"{child}.{a} = {parent}.{b}" for a, b in pairs
                ),
                column_pairs=pairs if rel.column_pairs else (),
            )

    return replace(
        schema,
        tables=tables,
        relationships=relationships,
        refuted_links={
            (a.lower(), b.lower())
            for left, right in schema.refuted_links
            for (a, _), (b, _) in product(reads(left), reads(right))
        },
        personal_columns={
            (name.lower(), names.get(column, column).lower()): kind
            for (table, column), kind in schema.personal_columns.items()
            for name, names in reads(table)
        },
    )
