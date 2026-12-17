"""Lower an approved desired query to typed operations; no SQL or provider access."""
from __future__ import annotations

from .models import (Aggregate, Column, Compare, Derive, Distinct, Filter, Group, Join,
                     PipelineSpec, Project, Projection, Read, Schema, Target)
from .query_semantics import numeric_literal, predicate_literal, query_fields, ref_key
from .spec_validation import _infer


def build_query_pipeline(query, sources, requirements, *, pipeline_id="query_pipeline",
                         result_id=None, target_id=None):
    query_fields(query, sources)
    source_map = {source.id: source for source in sources}
    reserved = {source.id for source in sources} | {r.id for r in requirements}
    if result_id is None:
        result_id = "query_output"
        while result_id in reserved:
            result_id += "_result"
    if target_id is None:
        target_id = "query_target"
        while target_id in reserved | {result_id}:
            target_id += "_target"
    used = reserved | {target_id, result_id}
    if result_id == target_id or result_id in {s.id for s in sources} | {r.id for r in requirements}:
        raise ValueError("query target identifiers conflict with source or requirement identifiers")
    operations = []
    schemas = {source.id: source.input_schema for source in sources}
    names = {}
    requirement_ids = [r.id for r in requirements]

    def unique(base):
        while base in used:
            base += "_step"
        used.add(base)
        return base

    def add(cls, inputs, *, final=False, **fields):
        identifier = result_id if final else unique(f"query_step_{len(operations)}")
        placeholder = Schema(columns=[Column(name="pending", type="text")])
        operation = cls(id=identifier, inputs=inputs, output_schema=placeholder,
                        requirement_ids=requirement_ids, **fields)
        schema = _infer(operation, [schemas[node] for node in inputs])
        operation = operation.model_copy(update={"output_schema": schema})
        operations.append(operation)
        schemas[identifier] = schema
        return identifier

    def read(source_id):
        node = add(Read, [source_id])
        projections = []
        for index, column in enumerate(source_map[source_id].input_schema.columns):
            alias = f"q_source_{len(names)}_column_{index}"
            names[source_id, column.name] = alias
            projections.append(Projection(column=column.name, alias=alias))
        return add(Project, [node], columns=projections)

    node = read(query.source)
    for join in query.joins:
        right = read(join.source)
        node = add(Join, [node, right], how=join.how,
                   left_on=names[ref_key(join.left)], right_on=names[join.source, join.right_column])
    for index, calculation in enumerate(query.calculations):
        alias = f"q_calculation_{index}"
        operands = (names[ref_key(calculation.left)], names[ref_key(calculation.right)])
        node = add(Derive, [node], name=alias, null_as_zero=calculation.null_as_zero,
                   **{calculation.operator: operands})
        names[None, calculation.alias] = alias

    def filter_rows(node, predicates):
        for predicate in predicates:
            column_name = names[ref_key(predicate.column)]
            column = schemas[node].by_name()[column_name]
            if predicate.operator == "eq" and column.type != "decimal":
                value = predicate.value
                if column.type in {"date", "datetime"}:
                    value = predicate_literal(predicate, column).isoformat()
                node = add(Filter, [node], column=column_name, equals=value)
            else:
                node = add(Compare, [node], column=column_name, operator=predicate.operator,
                           value=numeric_literal(predicate.value))
        return node

    node = filter_rows(node, query.filters)
    if query.aggregates:
        aggregates = []
        for index, aggregate in enumerate(query.aggregates):
            alias = f"q_aggregate_{index}"
            column = names[ref_key(aggregate.column)] if aggregate.column else None
            aggregates.append(Aggregate(function=aggregate.function, column=column, alias=alias))
            names[None, aggregate.alias] = alias
        node = add(Group, [node], by=[names[ref_key(ref)] for ref in query.group_by], aggregates=aggregates)
    node = filter_rows(node, query.having)
    node = add(Project, [node], final=not query.distinct,
               columns=[Projection(column=names[ref_key(item.column)], alias=item.alias) for item in query.columns])
    if query.distinct:
        node = add(Distinct, [node], final=True)
    return PipelineSpec(format_version="1.0", id=pipeline_id, sources=sources,
        operations=operations, target=Target(id=target_id, operation_id=node, output_schema=schemas[node]),
        requirements=requirements, contracts=[])
