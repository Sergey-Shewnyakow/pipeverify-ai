"""Typed desired-query validation and an independent Python result oracle.

This module reads confirmed declarative requirements, never SQL or candidate DAGs.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .models import Column, QueryRelation, Schema, Source


MAX_QUERY_ROWS = 100000


def ref_key(ref):
    return ref.source, ref.column


def numeric_literal(value):
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) >= Decimal("1e28") or number.as_tuple().exponent < -10:
        raise ValueError("numeric query literal must fit DECIMAL(38,10)")
    return number


def predicate_literal(predicate, column):
    value = predicate.value
    if column.type in {"integer", "decimal"}:
        if predicate.operator == "eq" and column.type == "integer" and type(value) is not int:
            raise ValueError("integer equality requires an integer literal")
        return numeric_literal(value)
    if predicate.operator != "eq" or not isinstance(value, str):
        raise ValueError("text/date queries support typed equality only")
    if column.type == "date":
        return date.fromisoformat(value)
    if column.type == "datetime":
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    return value


def query_fields(query: QueryRelation, sources: list[Source]):
    source_map = {source.id: source for source in sources}
    if query.source not in source_map:
        raise ValueError("query references an unknown base source")
    available = {(query.source, c.name): c for c in source_map[query.source].input_schema.columns}
    used = {query.source}

    def field(ref):
        if ref_key(ref) not in available:
            raise ValueError(f"unknown or unavailable query column: {ref.source}.{ref.column}")
        return available[ref_key(ref)]

    for join in query.joins:
        if join.source not in source_map or join.source in used:
            raise ValueError("query joins require distinct, validated sources")
        left = field(join.left)
        right = source_map[join.source].input_schema.by_name().get(join.right_column)
        if right is None or left.type != right.type:
            raise ValueError("query join keys must exist and have equal types")
        if join.how == "inner":
            available[ref_key(join.left)] = left.model_copy(update={"nullable": False})
        for column in source_map[join.source].input_schema.columns:
            available[join.source, column.name] = column.model_copy(
                update={"nullable": True}) if join.how == "left" else column
        used.add(join.source)
    aliases = set()
    for calculation in query.calculations:
        if calculation.alias in aliases:
            raise ValueError("duplicate calculated alias")
        left, right = field(calculation.left), field(calculation.right)
        if left.type not in {"integer", "decimal"} or right.type not in {"integer", "decimal"}:
            raise ValueError("query arithmetic requires numeric columns")
        if calculation.null_as_zero and calculation.operator != "subtract":
            raise ValueError("NULL as zero is supported only for subtraction")
        available[None, calculation.alias] = Column(name=calculation.alias,
            type="decimal" if "decimal" in {left.type, right.type} else "integer",
            nullable=(left.nullable or right.nullable) and not calculation.null_as_zero)
        aliases.add(calculation.alias)

    def predicates(items):
        for predicate in items:
            column = field(predicate.column)
            predicate_literal(predicate, column)
            available[ref_key(predicate.column)] = column.model_copy(update={"nullable": False})

    predicates(query.filters)
    before_group = dict(available)
    if query.aggregates:
        keys = [ref_key(ref) for ref in query.group_by]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate grouping column")
        grouped = {ref_key(ref): field(ref) for ref in query.group_by}
        if any(column.nullable for column in grouped.values()):
            raise ValueError("nullable group keys require an explicit non-null filter")
        for aggregate in query.aggregates:
            if aggregate.alias in aliases:
                raise ValueError("aggregate and calculation aliases must be distinct")
            column = field(aggregate.column) if aggregate.column else None
            if aggregate.function != "count" and (column is None or column.type not in {"integer", "decimal"}):
                raise ValueError("SUM/AVG require an explicit numeric column")
            grouped[None, aggregate.alias] = Column(name=aggregate.alias,
                type="integer" if aggregate.function == "count" else "decimal" if aggregate.function == "avg" else column.type,
                nullable=False if aggregate.function == "count" else column.nullable or not query.group_by)
            aliases.add(aggregate.alias)
        available = grouped
    elif query.group_by or query.having:
        raise ValueError("grouping and HAVING require aggregates")
    predicates(query.having)
    outputs = [field(item.column).model_copy(update={"name": item.alias}) for item in query.columns]
    if len({item.alias for item in query.columns}) != len(outputs):
        raise ValueError("duplicate output alias")
    return Schema(columns=outputs), before_group


def validate_query(query: QueryRelation, sources: list[Source]) -> Schema:
    return query_fields(query, sources)[0]


def evaluate_query(query: QueryRelation, sources: list[Source], source_rows: dict) -> list[dict]:
    """Independent, bounded bag semantics including SQL NULL and global aggregates."""
    _, fields = query_fields(query, sources)
    metadata = {source.id: source for source in sources}
    normalized = {}
    for source in sources:
        normalized[source.id] = []
        for original in source_rows[source.id]:
            row = dict(original)
            for column in source.input_schema.columns:
                value = row[column.name]
                if column.type == "datetime" and isinstance(value, datetime) and value.tzinfo:
                    row[column.name] = value.astimezone(timezone.utc).replace(tzinfo=None)
                elif column.type == "date" and isinstance(value, datetime):
                    row[column.name] = value.date()
            normalized[source.id].append(row)
    source_rows = normalized
    rows = [{(query.source, key): value for key, value in row.items()} for row in source_rows[query.source]]
    for join in query.joins:
        index = defaultdict(list)
        for row in source_rows[join.source]:
            if row[join.right_column] is not None:
                index[row[join.right_column]].append(row)
        joined = []
        for row in rows:
            value = row[ref_key(join.left)]
            matches = index.get(value, []) if value is not None else []
            if not matches and join.how == "left":
                matches = [{c.name: None for c in metadata[join.source].input_schema.columns}]
            for right in matches:
                joined.append({**row, **{(join.source, name): value for name, value in right.items()}})
                if len(joined) > MAX_QUERY_ROWS:
                    raise ValueError("independent query oracle row limit reached")
        rows = joined

    def keep(row, predicate, columns):
        value = row[ref_key(predicate.column)]
        if value is None:
            return False
        wanted = predicate_literal(predicate, columns[ref_key(predicate.column)])
        if predicate.operator == "eq":
            return value == wanted
        if predicate.operator == "gt":
            return value > wanted
        if predicate.operator == "gte":
            return value >= wanted
        if predicate.operator == "lt":
            return value < wanted
        return value <= wanted

    with localcontext() as context:
        context.prec = 100
        for calculation in query.calculations:
            for row in rows:
                left, right = row[ref_key(calculation.left)], row[ref_key(calculation.right)]
                if calculation.null_as_zero:
                    left, right = left or 0, right or 0
                value = None if left is None or right is None else (
                    left * right if calculation.operator == "multiply" else left - right)
                if isinstance(value, Decimal):
                    value = value.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
                row[None, calculation.alias] = value
        rows = [row for row in rows if all(keep(row, p, fields) for p in query.filters)]
        if query.aggregates:
            buckets = defaultdict(list)
            for row in rows:
                buckets[tuple(row[ref_key(ref)] for ref in query.group_by)].append(row)
            if not query.group_by and not rows:
                buckets[()] = []
            grouped = []
            for keys, bucket in buckets.items():
                row = {ref_key(ref): value for ref, value in zip(query.group_by, keys)}
                for aggregate in query.aggregates:
                    values = ([item[ref_key(aggregate.column)] for item in bucket]
                              if aggregate.column else [1] * len(bucket))
                    values = [value for value in values if value is not None]
                    if aggregate.function == "count":
                        value = len(values)
                    elif not values:
                        value = None
                    elif aggregate.function == "sum":
                        value = sum(values)
                    else:
                        value = (sum(Decimal(v) for v in values) / len(values)).quantize(
                            Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
                    row[None, aggregate.alias] = value
                grouped.append(row)
            rows = grouped
            output_fields = {ref_key(ref): fields[ref_key(ref)] for ref in query.group_by}
            for aggregate in query.aggregates:
                # Only the type is needed to validate a HAVING literal.
                column = fields.get(ref_key(aggregate.column)) if aggregate.column else None
                output_fields[None, aggregate.alias] = Column(name=aggregate.alias,
                    type="integer" if aggregate.function == "count" else "decimal" if aggregate.function == "avg" else column.type)
            rows = [row for row in rows if all(keep(row, p, output_fields) for p in query.having)]
        result = [{item.alias: row[ref_key(item.column)] for item in query.columns} for row in rows]
    if query.distinct:
        names = [item.alias for item in query.columns]
        unique = {}
        for row in result:
            unique.setdefault(tuple(row[name] for name in names), row)
        result = list(unique.values())
    return result


def query_result_check(spec, contract, sources, actual):
    from .verification import VerificationCheck
    try:
        expected = evaluate_query(contract.relation, spec.sources, sources)
        names = [item.alias for item in contract.relation.columns]
        wanted = Counter(tuple(row[name] for name in names) for row in expected)
        observed = Counter(tuple(row[name] for name in names) for row in actual)
        status = "passed" if wanted == observed else "violation"
        detail = ("Result matches the confirmed query, including completeness and duplicate counts"
                  if status == "passed" else "Result differs from the confirmed query (rows or duplicate counts)")
    except (ValueError, KeyError, ArithmeticError, TypeError) as error:
        return VerificationCheck(id=contract.id, kind="query_result", status="not_executed",
            detail=f"Independent query check could not complete: {error}", contract_id=contract.id,
            task_ids=contract.related_nodes, requirement_ids=contract.requirement_ids)
    return VerificationCheck(id=contract.id, kind="query_result", status=status, detail=detail,
        contract_id=contract.id, task_ids=contract.related_nodes, requirement_ids=contract.requirement_ids,
        expected={"row_count": len(expected), "sample": expected[:10]},
        observed={"row_count": len(actual), "sample": actual[:10]})
