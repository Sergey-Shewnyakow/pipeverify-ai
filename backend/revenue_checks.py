"""Independent revenue invariants for the bounded demonstration vocabulary."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Any

from .executor import ExecutionError, TableSnapshot, execute_pipeline_detailed
from .models import CrossStageContract, Derive, Filter, Group, Join, PipelineSpec
from .spec_validation import topological_operations
from .verification import VerificationCheck


def _linked(contract: CrossStageContract, check_id: str, status: str, detail: str,
            tasks: list[str], expected: Any = None, observed: Any = None) -> VerificationCheck:
    return VerificationCheck(
        id=f"{contract.id}:{check_id}", status=status, kind="cross_stage_diagnostic",
        detail=detail, contract_id=contract.id, task_ids=tasks,
        requirement_ids=contract.requirement_ids, expected=expected, observed=observed,
    )


def revenue_stage_checks(
    spec: PipelineSpec,
    contract: CrossStageContract,
    sources: dict[str, list[dict[str, Any]]],
    stages: dict[str, TableSnapshot],
) -> list[VerificationCheck]:
    """Compare selected stages to source-derived paid items and to each other."""
    relation = contract.relation
    operations = {operation.id: operation for operation in spec.operations}

    def lineage(node_id: str) -> set[str]:
        if node_id not in operations:
            return {node_id}
        found = {node_id}
        for upstream in operations[node_id].inputs:
            found |= lineage(upstream)
        return found

    path = lineage(spec.result)
    ordered = topological_operations(spec)
    joins = [operation for operation in ordered
             if isinstance(operation, Join) and operation.id in path
             and relation.orders_source in lineage(operation.inputs[0])
             and relation.items_source in lineage(operation.inputs[1])]
    checks: list[VerificationCheck] = []
    from .requirement_coverage import evidence_catalog, rule_text
    inner_check = f"{contract.id}:inner_join"
    catalog = evidence_catalog(relation, contract.id)
    if any(req.id in contract.requirement_ids and inner_check in catalog.get(rule_text(req.text), ())
           for req in spec.requirements):
        checks.append(_linked(contract, "inner_join",
                              "passed" if joins and all(op.how == "inner" for op in joins) else "violation",
                              "checked the requested INNER JOIN", [op.id for op in joins] or [spec.result]))
    if joins:
        first = joins[0]
        paid_filters = [operation for operation in ordered
                        if isinstance(operation, Filter)
                        and operation.id in lineage(first.inputs[0])
                        and operation.column == relation.status_column
                        and operation.equals == relation.paid_status]
        checks.append(_linked(
            contract, "paid_filter", "passed" if paid_filters else "violation",
            "paid-order filter precedes item join" if paid_filters
            else "required paid-order filter is absent before item join",
            [first.id] + [item.id for item in paid_filters],
            expected={"column": relation.status_column, "equals": relation.paid_status},
            observed=[item.id for item in paid_filters],
        ))
        invalid_joins = [operation.id for operation in joins
                         if operation.left_on != relation.order_key
                         or operation.right_on != relation.order_key]
        checks.append(_linked(
            contract, "join_keys", "violation" if invalid_joins else "passed",
            "join key differs from required order key" if invalid_joins
            else "item joins use the required order key",
            invalid_joins or [item.id for item in joins],
            expected=relation.order_key, observed=invalid_joins or relation.order_key,
        ))
    else:
        checks.append(_linked(contract, "paid_filter", "not_executed",
                              "no order-item join found", [spec.result]))
        checks.append(_linked(contract, "join_keys", "not_executed",
                              "no order-item join found", [spec.result]))

    calculations = [operation for operation in ordered
                    if isinstance(operation, Derive) and operation.id in path
                    and relation.line_amount_column in operation.output_schema.by_name()]
    if not calculations:
        checks.append(_linked(contract, "paid_item_rows", "not_executed",
                              "line amount stage not found", [spec.result]))
        checks.append(_linked(contract, "aggregate_flow", "not_executed",
                              "line amount stage not found", [spec.result]))
        return checks
    calculation = calculations[-1]
    grouping = next((operation for operation in reversed(ordered)
                     if isinstance(operation, Group) and operation.id in path
                     and any(aggregate.alias == relation.result_revenue_column
                             for aggregate in operation.aggregates)), None)
    population_id = grouping.inputs[0] if grouping else calculation.id
    table = stages.get(population_id)
    target = stages.get(spec.result)
    if table is None or target is None:
        checks.append(_linked(contract, "paid_item_rows", "not_executed",
                              "required stage was not materialized", [population_id]))
        checks.append(_linked(contract, "aggregate_flow", "not_executed",
                              "required stage was not materialized", [population_id, spec.result]))
        return checks

    fields = (relation.order_key, relation.item_label_column,
              relation.quantity_column, relation.unit_price_column)
    try:
        paid_ids = {row[relation.order_key] for row in sources[relation.orders_source]
                    if row[relation.status_column] == relation.paid_status}
        expected_rows = Counter(tuple(row[name] for name in fields)
                                for row in sources[relation.items_source]
                                if row[relation.order_key] in paid_ids)
        actual_rows = Counter(tuple(row[name] for name in fields) for row in table.rows)
        expected_count = sum(expected_rows.values())
        actual_count = sum(actual_rows.values())
        if actual_rows == expected_rows:
            row_status, row_detail = "passed", "paid item rows preserved"
        elif actual_count > expected_count:
            row_status, row_detail = "violation", "paid item rows multiplied or extra rows included"
        elif actual_count < expected_count:
            row_status, row_detail = "violation", "paid item rows lost"
        else:
            row_status, row_detail = "violation", "paid item rows changed"
        checks.append(_linked(contract, "paid_item_rows", row_status, row_detail,
                              list(dict.fromkeys([population_id, calculation.id] + [item.id for item in joins])),
                              expected={"count": expected_count, "rows": list(expected_rows.elements())},
                              observed={"count": actual_count, "rows": list(actual_rows.elements())}))
    except (KeyError, TypeError) as error:
        checks.append(_linked(contract, "paid_item_rows", "not_executed",
                              f"stage data unavailable: {error}", [population_id]))
    try:
        wrong_amounts = [
            row for row in table.rows
            if row[relation.line_amount_column] != (
                row[relation.quantity_column] * row[relation.unit_price_column]
            )
        ]
        checks.append(_linked(
            contract, "line_amount", "violation" if wrong_amounts else "passed",
            "calculated line amount differs from quantity * unit_price" if wrong_amounts
            else "line amounts match source fields",
            [calculation.id], expected="quantity * unit_price",
            observed={"mismatched_rows": len(wrong_amounts)},
        ))
    except (KeyError, TypeError, ArithmeticError) as error:
        checks.append(_linked(contract, "line_amount", "not_executed",
                              f"stage data unavailable: {error}", [calculation.id]))
    try:
        stage_sum = sum((row[relation.line_amount_column] for row in table.rows), Decimal("0"))
        final_sum = sum((row[relation.result_revenue_column] for row in target.rows), Decimal("0"))
        checks.append(_linked(
            contract, "aggregate_flow",
            "passed" if stage_sum == final_sum else "violation",
            "aggregate totals agree across stages" if stage_sum == final_sum
            else "aggregate total changed between line items and final result",
            [population_id, spec.result], expected=stage_sum, observed=final_sum,
        ))
    except (KeyError, TypeError, ArithmeticError) as error:
        checks.append(_linked(contract, "aggregate_flow", "not_executed",
                              f"stage data unavailable: {error}", [population_id, spec.result]))
    return checks


def cancelled_order_invariance(
    spec: PipelineSpec,
    contract: CrossStageContract,
    sources: dict[str, list[dict[str, Any]]],
    baseline: TableSnapshot,
    sql: str,
    timeout_seconds: float,
) -> VerificationCheck:
    relation = contract.relation
    linked = dict(kind="metamorphic", contract_id=contract.id,
                  task_ids=contract.related_nodes,
                  requirement_ids=contract.requirement_ids)
    altered = {name: [row.copy() for row in rows] for name, rows in sources.items()}
    try:
        order_id = max((row[relation.order_key] for row in altered[relation.orders_source]),
                       default=0) + 1
        customer_id = max((row[relation.customer_column]
                           for row in altered[relation.orders_source]), default=0) + 1
        altered[relation.orders_source].append({
            relation.order_key: order_id,
            relation.customer_column: customer_id,
            relation.status_column: relation.cancelled_status,
        })
        altered[relation.items_source].append({
            relation.order_key: order_id,
            relation.item_label_column: relation.probe_label,
            relation.quantity_column: relation.probe_quantity,
            relation.unit_price_column: relation.probe_unit_price,
        })
        changed, _ = execute_pipeline_detailed(spec, altered, sql, {}, timeout_seconds)
        key = lambda row: row[relation.result_customer_column]
        original_rows = sorted(baseline.rows, key=key)
        changed_rows = sorted(changed.rows, key=key)
    except ExecutionError as error:
        return VerificationCheck(id=contract.id, status="infrastructure_error",
                                 detail=f"metamorphic execution failed: {error}", **linked)
    except (KeyError, TypeError, ValueError) as error:
        return VerificationCheck(id=contract.id, status="not_executed",
                                 detail=f"metamorphic probe unavailable: {error}", **linked)
    ok = changed_rows == original_rows
    return VerificationCheck(
        id=contract.id, status="passed" if ok else "violation",
        detail="cancelled order leaves result unchanged" if ok
        else "cancelled order changed result", expected=original_rows,
        observed=changed_rows, **linked,
    )
