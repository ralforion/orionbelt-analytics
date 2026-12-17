# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

"""Checking a relationship against the data, and recording the verdict.

An inferred relationship -- or one an uploaded ontology states -- is a claim
about the data that nothing had checked. A model asked to confirm one ran its
own queries and wrote free-form triples into a side graph nothing reads, so
the work changed nothing: the relationship stayed "inferred, medium", the
result was not in the ontology file, and a regeneration forgot it.

This module measures a relationship the same way every time and records the
result in the ontology itself, with terms the OBA vocabulary defines.

No MCP dependencies: importable and testable on its own.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, RDF, RDFS, XSD
from rdflib.term import Node
from sqlglot import exp

from .constants import DB_SQLGLOT_DIALECTS, OBA_NAMESPACE
from .sql_build import quoted_path

OBA = Namespace(OBA_NAMESPACE)

# At or above: every key, give or take a few rows of drift, finds its target.
CONFIRMED_RATIO = 0.99
# At or above: the relationship holds for most rows; joins drop the rest.
PARTIAL_RATIO = 0.90

STATUS_CONFIRMED = "confirmed"
STATUS_PARTIAL = "partial"
STATUS_REFUTED = "refuted"
# The referenced column repeats values: each key matches several rows, so the
# join multiplies rows instead of looking one up.
STATUS_TARGET_NOT_UNIQUE = "target_not_unique"
# No key values to check.
STATUS_NO_DATA = "no_data"

# Properties the verdict is recorded with (ontology/oba.ttl, section 4b).
VALIDATION_PROPERTIES = (
    OBA.validationStatus,
    OBA.validationMatchRatio,
    OBA.validationCheckedRows,
    OBA.validationCheckedAt,
)


@dataclass(frozen=True)
class RelationshipRef:
    """One relationship as the ontology states it."""

    from_table: str
    column: str
    to_table: str
    to_column: str
    from_schema: str | None
    to_schema: str | None
    property_uri: str


@dataclass
class ValidationRecord:
    """What a check found, as recorded in the ontology and the workspace."""

    from_schema: str | None
    from_table: str
    column: str
    to_schema: str | None
    to_table: str
    to_column: str
    status: str
    match_ratio: float | None
    checked_rows: int
    matched_rows: int
    target_rows: int
    target_distinct: int
    checked_at: str

    def key(self) -> str:
        """Identity of the relationship, independent of name case."""
        return relationship_key(
            self.from_schema,
            self.from_table,
            self.column,
            self.to_schema,
            self.to_table,
            self.to_column,
        )

    def as_dict(self) -> dict[str, Any]:
        """The record as plain data, for metadata and tool results."""
        return asdict(self)


def relationship_key(
    from_schema: str | None,
    from_table: str,
    column: str,
    to_schema: str | None,
    to_table: str,
    to_column: str,
) -> str:
    """The key a relationship's validation is filed under.

    Both ends in full -- schema, table and column -- so a verdict never moves
    to a same-named table in another schema, nor survives its target column
    changing (``id`` to ``legacy_id``). Exactly as written: quoted identifiers
    such as ``"id"`` and ``"ID"`` are different columns. A JSON list, so no
    character in a name can make two keys collide.
    """
    return json.dumps(
        [from_schema or "", from_table, column, to_schema or "", to_table, to_column]
    )


def states(ref: RelationshipRef, record: ValidationRecord) -> bool:
    """Whether an ontology relationship is the one a verdict was recorded for.

    Tables and columns must match exactly. A schema the ontology leaves out
    matches the verdict's resolved schema -- a schema-less ontology describes
    the tables of the schema it is used with -- but a schema it states must
    be the same.
    """
    if (ref.from_table, ref.column, ref.to_table, ref.to_column) != (
        record.from_table,
        record.column,
        record.to_table,
        record.to_column,
    ):
        return False
    return (ref.from_schema in (None, record.from_schema)) and (
        ref.to_schema in (None, record.to_schema)
    )


def _table(schema: str | None, table: str, alias: str, db_type: str) -> exp.Table:
    # A Dremio schema is a path, space.folder, split on its dots as the Dremio
    # driver splits it: quoted whole, "space.folder" names no container.
    parts = schema.split(".") if schema and db_type == "dremio" else [schema]
    node = quoted_path(*parts, table)
    node.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
    return node


def _col(alias: str, name: str) -> exp.Column:
    return exp.Column(
        this=exp.to_identifier(name, quoted=True), table=exp.to_identifier(alias)
    )


def build_check_queries(ref: RelationshipRef, db_type: str) -> tuple[str, str]:
    """The two read-only queries that measure a relationship.

    The first counts the non-null key values and how many of them exist in the
    referenced column; the second whether that column is unique. The match is
    an uncorrelated ``IN (SELECT ...)`` rather than a join, because a join to a
    non-unique column would count a key once per matching row, and every
    supported engine runs this form (ClickHouse's joins fill a missing match
    with a default value, not NULL).

    Built as syntax trees, not text: the names come from the ontology, which a
    user may have uploaded, so they are always emitted as quoted identifiers
    in the engine's own syntax -- keeping their case and escaping any quote
    they contain.

    Args:
        ref: The relationship.
        db_type: The connected database type.

    Returns:
        ``(coverage query, uniqueness query)``.
    """
    dialect = DB_SQLGLOT_DIALECTS.get(db_type, "postgres")
    key = _col("s", ref.column)
    referenced = _col("t", ref.to_column)
    lookup = exp.select(referenced.copy()).from_(
        _table(ref.to_schema, ref.to_table, "t", db_type)
    )
    # CASE, not IF: some dialects write IF(...), which Dremio does not parse.
    matched = exp.Sum(
        this=exp.Case()
        .when(
            exp.In(this=key.copy(), query=exp.Subquery(this=lookup)),
            exp.Literal.number(1),
        )
        .else_(exp.Literal.number(0))
    )
    coverage = (
        exp.select(
            exp.alias_(exp.Count(this=exp.Star()), "checked_rows"),
            exp.alias_(matched, "matched_rows"),
        )
        .from_(_table(ref.from_schema, ref.from_table, "s", db_type))
        .where(exp.Not(this=exp.Is(this=key.copy(), expression=exp.Null())))
    )
    uniqueness = exp.select(
        exp.alias_(exp.Count(this=referenced.copy()), "target_rows"),
        exp.alias_(
            exp.Count(this=exp.Distinct(expressions=[referenced.copy()])),
            "target_distinct",
        ),
    ).from_(_table(ref.to_schema, ref.to_table, "t", db_type))
    return coverage.sql(dialect=dialect), uniqueness.sql(dialect=dialect)


def classify(
    checked_rows: int, matched_rows: int, target_rows: int, target_distinct: int
) -> tuple[str, float | None]:
    """The verdict for measured counts.

    Args:
        checked_rows: Non-null key values.
        matched_rows: Of those, how many exist in the referenced column.
        target_rows: Non-null values in the referenced column.
        target_distinct: Distinct values among them.

    Returns:
        ``(status, match ratio or None when there was nothing to check)``.
    """
    if checked_rows <= 0:
        return STATUS_NO_DATA, None
    ratio = matched_rows / checked_rows
    if target_distinct < target_rows:
        return STATUS_TARGET_NOT_UNIQUE, ratio
    if ratio >= CONFIRMED_RATIO:
        return STATUS_CONFIRMED, ratio
    if ratio >= PARTIAL_RATIO:
        return STATUS_PARTIAL, ratio
    return STATUS_REFUTED, ratio


def _literal(graph: Graph, subject: Any, predicate: URIRef) -> str | None:
    value = graph.value(subject, predicate)
    return str(value) if value is not None else None


def column_pairs(graph: Graph, prop: Node, from_table: str) -> list[tuple[str, str]]:
    """Every (key column, referenced column) of a relationship, sorted.

    A composite key is one property holding several ``oba:foreignKeyColumn``
    and ``oba:referencedColumn`` values, which say nothing about which goes
    with which; its ``oba:sqlJoinCondition`` values, one equality per
    column, do. A single-column key needs no pairing.

    Args:
        graph: The ontology.
        prop: The relationship's object property.
        from_table: Its key table.

    Returns:
        The pairs; empty when the key columns cannot be paired.
    """
    fk_columns = [str(o) for o in graph.objects(prop, OBA.foreignKeyColumn)]
    ref_columns = [str(o) for o in graph.objects(prop, OBA.referencedColumn)]
    if len(fk_columns) == 1:
        # One key column onto each referenced column the property names:
        # an older ontology may hold customer_ref -> id and -> legacy_id
        # on one property, and both joins are relationships.
        targets = sorted({c.lower(): c for c in ref_columns}.values()) or ["id"]
        return [(fk_columns[0], target) for target in targets]
    wanted = {c.lower() for c in fk_columns}
    pairs: dict[str, tuple[str, str]] = {}
    for cond in graph.objects(prop, OBA.sqlJoinCondition):
        sides = str(cond).split("=")
        if len(sides) != 2:
            continue
        refs = [side.strip().rsplit(".", 1) for side in sides]
        if any(len(ref) != 2 for ref in refs):
            continue
        (left_table, left), (right_table, right) = refs
        # Written key side first; accept either order from other authors.
        if left_table.lower() == from_table.lower() and left.lower() in wanted:
            pairs[left.lower()] = (left, right)
        elif right_table.lower() == from_table.lower() and right.lower() in wanted:
            pairs[right.lower()] = (right, left)
    if len(pairs) != len(wanted):
        return []
    return sorted(pairs.values())


def is_composite_key(graph: Graph, prop: Node) -> bool:
    """Whether a relationship is one key over several columns.

    A property can hold several key columns for two reasons: they form one
    composite key, or separate keys to the same table share the property
    (billing and shipping customer, in ontologies generated before keys were
    named apart). Only the first is a composite key, and only the ontology
    can say which: it names the key's constraint (``oba:constraintName``)
    exactly once.

    Args:
        graph: The ontology.
        prop: The relationship's object property.

    Returns:
        True for a composite key the ontology identifies as one constraint.
    """
    columns = {str(c).lower() for c in graph.objects(prop, OBA.foreignKeyColumn)}
    constraints = set(graph.objects(prop, OBA.constraintName))
    return len(columns) > 1 and len(constraints) == 1


# Why a single-column check cannot judge a relationship.
REASON_COMPOSITE_KEY = "composite_key_not_supported"
REASON_AMBIGUOUS_KEY = "ambiguous_key_columns"


def why_not_checkable(graph: Graph, prop: Node) -> str | None:
    """Why validate_relationship cannot judge this relationship, if it cannot.

    The check counts one key column against one referenced column, so it can
    only speak for a property stating exactly one key column and one
    referenced column. A composite
    key is unique as a tuple, which one column's values cannot show. A
    property with several key columns and no single constraint -- as
    ontologies generated before keys were named apart, or written by hand,
    may hold -- says neither which column references which nor whether they
    form one key, so any verdict could land on the wrong key.

    Args:
        graph: The ontology.
        prop: The relationship's object property.

    Returns:
        None if checkable, else REASON_COMPOSITE_KEY or REASON_AMBIGUOUS_KEY.
    """
    columns = {str(c).lower() for c in graph.objects(prop, OBA.foreignKeyColumn)}
    targets = {str(c).lower() for c in graph.objects(prop, OBA.referencedColumn)}
    if len(columns) <= 1 and len(targets) <= 1:
        return None
    if len(columns) <= 1:
        # One key column onto several referenced ones (customer_ref -> id
        # and -> legacy_id): a verdict on one target would be read as one
        # on all of them.
        return REASON_AMBIGUOUS_KEY
    return (
        REASON_COMPOSITE_KEY if is_composite_key(graph, prop) else REASON_AMBIGUOUS_KEY
    )


def find_relationships(
    graph: Graph,
    from_table: str,
    column: str,
    to_table: str | None = None,
    from_schema: str | None = None,
) -> list[RelationshipRef]:
    """The ontology's relationships from a key column, matched ignoring case.

    Args:
        graph: The ontology.
        from_table: Table holding the key.
        column: The key column.
        to_table: The referenced table, to choose between several.
        from_schema: The key table's schema, to choose between several.

    Returns:
        Every matching relationship that names its columns and tables.
    """
    found: list[RelationshipRef] = []
    for prop in graph.subjects(RDF.type, OWL.ObjectProperty):
        fk_column = _literal(graph, prop, OBA.foreignKeyColumn)
        ref_table = _literal(graph, prop, OBA.referencedTable)
        if not fk_column or not ref_table:
            continue
        domain = graph.value(prop, RDFS.domain)
        domain_table = _literal(graph, domain, OBA.tableName) if domain else None
        if not domain_table:
            continue
        if domain_table.lower() != from_table.lower():
            continue
        # Any of the property's key columns: a composite key lists several.
        fk_columns = {str(c).lower() for c in graph.objects(prop, OBA.foreignKeyColumn)}
        if column.lower() not in fk_columns:
            continue
        fk_column = next(
            str(c)
            for c in graph.objects(prop, OBA.foreignKeyColumn)
            if str(c).lower() == column.lower()
        )
        if to_table and ref_table.lower() != to_table.lower():
            continue
        domain_schema = _literal(graph, domain, OBA.schemaName)
        if from_schema and (domain_schema or "").lower() != from_schema.lower():
            continue
        # The relationship's own statement of where its target lives comes
        # first: its range class may be a same-named table in another schema.
        range_class = graph.value(prop, RDFS.range)
        to_schema = (
            _literal(graph, prop, OBA.referencedSchema)
            or (_literal(graph, range_class, OBA.schemaName) if range_class else None)
            or domain_schema
        )
        found.append(
            RelationshipRef(
                from_table=domain_table,
                column=fk_column,
                to_table=ref_table,
                to_column=_literal(graph, prop, OBA.referencedColumn) or "id",
                from_schema=domain_schema,
                to_schema=to_schema,
                property_uri=str(prop),
            )
        )
    return found


def inferred_relationships_to_check(graph: Graph) -> list[RelationshipRef]:
    """The relationships the ontology only guessed and nobody has checked yet.

    Inferred from column names (``oba:isInferredRelationship``), carrying no
    verdict yet, and checkable -- one key column against one referenced
    column. Declared foreign keys need no check, and a recorded verdict is
    not measured again.

    Args:
        graph: The ontology.

    Returns:
        One reference per relationship, in a stable order.
    """
    found: dict[str, RelationshipRef] = {}
    for prop in sorted(
        graph.subjects(OBA.isInferredRelationship, Literal(True)), key=str
    ):
        if graph.value(prop, OBA.validationStatus) is not None:
            continue
        if why_not_checkable(graph, prop) is not None:
            continue
        domain = graph.value(prop, RDFS.domain)
        from_table = _literal(graph, domain, OBA.tableName) if domain else None
        column = _literal(graph, prop, OBA.foreignKeyColumn)
        to_table = _literal(graph, prop, OBA.referencedTable)
        if not (from_table and column and to_table):
            continue
        for ref in find_relationships(graph, from_table, column, to_table):
            if ref.property_uri == str(prop):
                key = relationship_key(
                    ref.from_schema,
                    ref.from_table,
                    ref.column,
                    ref.to_schema,
                    ref.to_table,
                    ref.to_column,
                )
                found.setdefault(key, ref)
    return list(found.values())


def record_in_graph(graph: Graph, record: ValidationRecord) -> int:
    """Write a verdict onto every property stating the relationship.

    Replaces an earlier verdict rather than adding a second one, so the
    ontology always says what the latest check found.

    Args:
        graph: The ontology, changed in place.
        record: The verdict.

    Returns:
        How many properties carry it now; 0 if the ontology no longer states
        the relationship.
    """
    refs = [
        ref
        for ref in find_relationships(
            graph, record.from_table, record.column, record.to_table
        )
        # The same relationship end to end: a changed target column or schema
        # is a different claim, which this verdict says nothing about.
        if states(ref, record)
    ]
    for ref in refs:
        prop = URIRef(ref.property_uri)
        for predicate in VALIDATION_PROPERTIES:
            graph.remove((prop, predicate, None))
        graph.add((prop, OBA.validationStatus, Literal(record.status)))
        if record.match_ratio is not None:
            graph.add(
                (
                    prop,
                    OBA.validationMatchRatio,
                    Literal(round(record.match_ratio, 4), datatype=XSD.decimal),
                )
            )
        graph.add((prop, OBA.validationCheckedRows, Literal(record.checked_rows)))
        graph.add(
            (
                prop,
                OBA.validationCheckedAt,
                Literal(record.checked_at, datatype=XSD.dateTime),
            )
        )
    return len(refs)


def apply_recorded(graph: Graph, records: dict[str, dict[str, Any]]) -> int:
    """Re-apply verdicts recorded for a schema to a freshly generated ontology.

    Args:
        graph: The ontology, changed in place.
        records: Recorded verdicts, keyed by :func:`relationship_key`.

    Returns:
        How many verdicts found their relationship again.
    """
    applied = 0
    for data in records.values():
        try:
            record = ValidationRecord(**data)
        except TypeError:
            continue
        if record_in_graph(graph, record):
            applied += 1
    return applied
