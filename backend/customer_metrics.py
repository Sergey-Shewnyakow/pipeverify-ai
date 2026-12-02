"""Independent customer metrics and bounded diagnostics for typed repairs."""

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext

from .models import Compare, Derive, Filter, Group, Join
from .verification import VerificationCheck


def accepts(value, threshold):
    if threshold is None:
        return True
    return {"gt": value > threshold.value, "gte": value >= threshold.value,
            "lt": value < threshold.value, "lte": value <= threshold.value}[threshold.operator]


def customer_metric_oracle(sources, relation):
    """Use source rows only. Count headers; average completed per-order sums."""
    r = relation
    orders = {row[r.order_key]: row for row in sources[r.orders_source]
              if row[r.status_column] == r.paid_status}
    values = defaultdict(list)
    with localcontext() as context:
        context.prec = 60
        if r.metric == "order_count":
            for row in orders.values():
                values[row[r.customer_column]].append(1)
        else:
            totals = defaultdict(Decimal)
            for item in sources[r.items_source]:
                if item[r.order_key] in orders:
                    totals[item[r.order_key]] += item[r.quantity_column] * item[r.unit_price_column]
            for key, total in totals.items():
                values[orders[key][r.customer_column]].append(total)
        result = []
        for customer, amounts in sorted(values.items()):
            value = len(amounts) if r.metric == "order_count" else sum(amounts, Decimal(0))
            if r.metric == "average_order":
                value = (value / len(amounts)).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
            if accepts(value, r.threshold):
                result.append({r.result_customer_column: customer, r.result_revenue_column: value})
    return result


def customer_metric_checks(spec, contract, sources, target_rows):
    r = contract.relation
    operations = {op.id: op for op in spec.operations}

    def ancestry(node):
        if node not in operations:
            return {node}
        return {node}.union(*(ancestry(parent) for parent in operations[node].inputs))

    lineage = ancestry(spec.result)
    ops = [op for op in spec.operations if op.id in lineage]

    def check(suffix, valid, detail, tasks, expected=None, observed=None):
        return VerificationCheck(id=contract.id + (":" + suffix if suffix else ""),
                                 kind="customer_metric", status="passed" if valid else "violation",
                                 detail=detail, contract_id=contract.id, task_ids=tasks,
                                 requirement_ids=contract.requirement_ids,
                                 expected=expected, observed=observed)

    expected = customer_metric_oracle(sources, r)
    expected_map = {row[r.result_customer_column]: row[r.result_revenue_column] for row in expected}
    actual_map = {row[r.result_customer_column]: row[r.result_revenue_column] for row in target_rows}
    valid = (len(actual_map) == len(target_rows) and expected_map.keys() == actual_map.keys()
             and all(abs(Decimal(actual_map[key]) - Decimal(value)) <= contract.tolerance
                     for key, value in expected_map.items()))
    checks = [check("", valid, "Compare customer metric with independent source calculation",
                    [spec.result], expected, target_rows)]
    groups = [op for op in ops if isinstance(op, Group)
              and any(a.alias == r.result_revenue_column for a in op.aggregates)]
    group = groups[0] if len(groups) == 1 else None
    checks.append(check("group_keys", bool(group and group.by == [r.customer_column]),
                        "One metric row per customer", [op.id for op in groups]))
    filters = [op for op in ops if isinstance(op, Filter)
               and op.column == r.status_column and op.equals == r.paid_status
               and r.orders_source in ancestry(op.inputs[0])]
    joins = [op for op in ops if isinstance(op, Join)]
    before = joins if r.metric != "order_count" else ([group] if group else [])
    paid = bool(before) and all(any(f.id in ancestry(op.inputs[0]) for f in filters) for op in before)
    checks.append(check("paid_filter", paid, "Filter paid orders before joining or counting",
                        [op.id for op in before]))
    function = {"order_count": "count", "average_order": "avg", "revenue": "sum"}[r.metric]
    column = {"order_count": r.order_key, "average_order": r.order_amount_column,
              "revenue": r.line_amount_column}[r.metric]
    aggregate = group.aggregates[0] if group and len(group.aggregates) == 1 else None
    aggregate_valid = bool(aggregate and aggregate.function == function and
                           (aggregate.column == column or
                            r.metric == "order_count" and aggregate.column is None))
    if r.metric == "order_count":
        aggregate_valid = aggregate_valid and not joins
    checks.append(check("aggregate_flow", aggregate_valid,
                        "Use the approved aggregate and input grain", [group.id] if group else []))
    if r.metric != "order_count":
        join_valid = (len(joins) == 1 and joins[0].how == "inner"
                      and joins[0].left_on == joins[0].right_on == r.order_key
                      and r.orders_source in ancestry(joins[0].inputs[0])
                      and r.items_source in ancestry(joins[0].inputs[1]))
        checks.append(check("join_keys", join_valid, "Join paid orders to items by order key",
                            [op.id for op in joins]))
        calculations = [op for op in ops if isinstance(op, Derive) and op.name == r.line_amount_column]
        formula_valid = (len(calculations) == 1 and calculations[0].multiply is not None
                         and set(calculations[0].multiply) == {r.quantity_column, r.unit_price_column})
        checks.append(check("line_amount", formula_valid, "Line amount is quantity times unit price",
                            [op.id for op in calculations]))
        if r.metric == "average_order":
            order_group = operations.get(group.inputs[0]) if group else None
            grain_valid = (isinstance(order_group, Group)
                           and set(order_group.by) == {r.customer_column, r.order_key}
                           and len(order_group.aggregates) == 1
                           and order_group.aggregates[0].function == "sum"
                           and order_group.aggregates[0].column == r.line_amount_column
                           and order_group.aggregates[0].alias == r.order_amount_column)
            checks.append(check("order_grain", grain_valid,
                                "Average per-order totals; orders without items are excluded",
                                [order_group.id] if order_group else []))
    comparisons = [op for op in ops if isinstance(op, Compare)]
    if r.threshold:
        predicate_valid = (len(comparisons) == 1 and comparisons[0].id == spec.result
                           and comparisons[0].column == r.result_revenue_column
                           and comparisons[0].operator == r.threshold.operator
                           and comparisons[0].value == r.threshold.value
                           and group is not None and comparisons[0].inputs == [group.id])
    else:
        predicate_valid = not comparisons
    checks.append(check("result_threshold", predicate_valid,
                        "Apply exactly the approved threshold after customer aggregation",
                        [op.id for op in comparisons] or [spec.result]))
    return checks
