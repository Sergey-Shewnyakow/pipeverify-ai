"""Independent stock oracle, DAG diagnostics and bounded input perturbations."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any

from .compiler import compile_pipeline
from .executor import ExecutionError, TableSnapshot, execute_pipeline_detailed
from .models import CrossStageContract, Derive, Filter, Group, Join, PipelineSpec, StockRelation
from .verification import VerificationCheck


def stock_oracle(sources: dict[str, list[dict[str, Any]]],
                 relation: StockRelation) -> list[dict[str, int]]:
    """Fold raw movements by product ID; never read compiled SQL or stage output."""
    products = {row[relation.product_key]: row for row in sources[relation.products_source]}
    if len(products) != len(sources[relation.products_source]):
        raise ValueError("duplicate product key")
    balances = {key: 0 for key in products}
    for movement in sources[relation.movements_source]:
        product = movement[relation.product_key]
        if product not in balances:
            raise ValueError(f"movement references unknown product {product}")
        kind = movement[relation.type_column]
        if kind not in {relation.receipt_value, relation.shipment_value}:
            raise ValueError(f"unknown movement type {kind}")
        quantity = movement[relation.quantity_column]
        balances[product] += quantity if kind == relation.receipt_value else -quantity
    return [{relation.result_product_column: key, relation.result_balance_column: balances[key]}
            for key in sorted(balances)]


def _linked(contract: CrossStageContract, check_id: str, status: str, detail: str,
            tasks: list[str], *, expected: Any = None, observed: Any = None,
            kind: str = "cross_stage_diagnostic") -> VerificationCheck:
    return VerificationCheck(
        id=f"{contract.id}:{check_id}" if check_id else contract.id,
        kind=kind, status=status, detail=detail, contract_id=contract.id,
        task_ids=tasks, requirement_ids=contract.requirement_ids,
        expected=expected, observed=observed,
    )


def stock_balance_check(contract: CrossStageContract,
                        sources: dict[str, list[dict[str, Any]]],
                        result: list[dict[str, Any]]) -> VerificationCheck:
    relation = contract.relation
    assert isinstance(relation, StockRelation)
    try:
        expected = stock_oracle(sources, relation)
        observed = sorted(({
            relation.result_product_column: row[relation.result_product_column],
            relation.result_balance_column: row[relation.result_balance_column],
        } for row in result), key=lambda row: row[relation.result_product_column])
        matches = (len(expected) == len(observed) and all(
            a[relation.result_product_column] == b[relation.result_product_column]
            and abs(a[relation.result_balance_column] - b[relation.result_balance_column]) <= contract.tolerance
            for a, b in zip(expected, observed)))
    except (KeyError, TypeError, ValueError, ArithmeticError) as error:
        return _linked(contract, "", "violation", f"stock oracle cannot reconcile sources/result: {error}",
                       contract.related_nodes, kind="cross_stage_contract")
    return _linked(contract, "", "passed" if matches else "violation",
                   "balances match source movements" if matches else "balances differ from source movements",
                   contract.related_nodes, expected=expected, observed=observed,
                   kind="cross_stage_contract")


def stock_stage_checks(spec: PipelineSpec, contract: CrossStageContract,
                       sources: dict[str, list[dict[str, Any]]],
                       stages: dict[str, TableSnapshot]) -> list[VerificationCheck]:
    relation = contract.relation
    assert isinstance(relation, StockRelation)
    operations = {op.id: op for op in spec.operations}

    def lineage(node_id: str) -> set[str]:
        if node_id not in operations:
            return {node_id}
        return {node_id} | set().union(*(lineage(item) for item in operations[node_id].inputs))

    path = lineage(spec.result)
    filters = [op for op in spec.operations if isinstance(op, Filter) and op.id in path
               and op.column == relation.type_column]
    filter_values = {op.equals for op in filters}
    groups = [op for op in spec.operations if isinstance(op, Group) and op.id in path]
    joins = [op for op in spec.operations if isinstance(op, Join) and op.id in path]
    calculations = [op for op in spec.operations if isinstance(op, Derive) and op.id in path
                    and op.name == relation.result_balance_column]
    valid_types = {relation.receipt_value, relation.shipment_value}
    invalid_types = sum(row[relation.type_column] not in valid_types
                        for row in sources[relation.movements_source])
    checks = [_linked(contract, "input_categories", "violation" if invalid_types else "passed",
                      "validated movement types in source rows", [relation.movements_source],
                      expected=0, observed=invalid_types)]
    target = stages.get(spec.result)
    if target is None or relation.result_product_column not in target.columns:
        checks.append(_linked(contract, "product_grain", "not_executed",
                              "result product keys unavailable", [spec.result]))
    else:
        products = Counter(row[relation.product_key] for row in sources[relation.products_source])
        output_keys = Counter(row[relation.result_product_column] for row in target.rows)
        checks.append(_linked(contract, "product_grain", "passed" if products == output_keys else "violation",
                              "compared result product keys and multiplicities with the product source",
                              [relation.products_source, spec.result],
                              expected=len(products), observed={"missing": (products - output_keys).total(),
                                                                "extra": (output_keys - products).total()}))
    for suffix, valid, tasks, expected, observed in (
        ("categories", {relation.receipt_value, relation.shipment_value} <= filter_values,
         [op.id for op in filters], [relation.receipt_value, relation.shipment_value],
         [op.equals for op in filters]),
        ("group_keys", bool(groups) and all(op.by == [relation.product_key] for op in groups),
         [op.id for op in groups], [relation.product_key], [op.by for op in groups]),
        ("join_keys", bool(joins) and all(op.left_on == relation.product_key
                                          and op.right_on == relation.product_key for op in joins),
         [op.id for op in joins], relation.product_key,
         [(op.left_on, op.right_on) for op in joins]),
        ("sign", bool(calculations) and all(
            op.subtract == (relation.receipt_total_column, relation.shipment_total_column)
            and op.null_as_zero for op in calculations),
         [op.id for op in calculations],
         [relation.receipt_total_column, relation.shipment_total_column],
         [op.subtract for op in calculations]),
    ):
        checks.append(_linked(contract, suffix, "passed" if valid else "violation",
                              f"stock {suffix} {'matches' if valid else 'differs from'} confirmed requirement",
                              tasks or [spec.result], expected=expected, observed=observed))
    return checks


def stock_metamorphic_check(spec: PipelineSpec, contract: CrossStageContract,
                            sources: dict[str, list[dict[str, Any]]],
                            baseline: TableSnapshot, sql: str,
                            timeout_seconds: float) -> VerificationCheck:
    relation = contract.relation
    assert isinstance(relation, StockRelation)
    if not sources[relation.products_source]:
        return _linked(contract, "", "not_applicable", "no product available for movement probe",
                       contract.related_nodes, kind="metamorphic")
    product_id = sources[relation.products_source][0][relation.product_key]
    altered = deepcopy(sources)
    rows = altered[relation.movements_source]
    rows.append({
        relation.movement_key: max((row[relation.movement_key] for row in rows), default=0) + 1,
        relation.product_key: product_id,
        relation.type_column: (relation.receipt_value if contract.rule == "receipt_increase"
                               else relation.shipment_value),
        relation.quantity_column: relation.probe_quantity,
    })
    try:
        changed, _ = execute_pipeline_detailed(spec, altered, sql, {}, timeout_seconds)
        key = relation.result_product_column
        value = relation.result_balance_column
        original = {row[key]: row[value] for row in baseline.rows}
        actual = {row[key]: row[value] for row in changed.rows}
        if len(original) != len(baseline.rows) or len(actual) != len(changed.rows):
            return _linked(contract, "", "violation", "duplicate product in probe result",
                           contract.related_nodes, kind="metamorphic")
        expected = original.copy()
        expected[product_id] += (relation.probe_quantity if contract.rule == "receipt_increase"
                                 else -relation.probe_quantity)
        matches = (actual.keys() == expected.keys() and all(
            abs(actual[item] - expected[item]) <= contract.tolerance for item in expected))
    except (ExecutionError, OSError) as error:
        return _linked(contract, "", "infrastructure_error", str(error),
                       contract.related_nodes, kind="metamorphic")
    except (KeyError, TypeError, ValueError, ArithmeticError) as error:
        return _linked(contract, "", "not_executed", f"probe values unavailable: {error}",
                       contract.related_nodes, kind="metamorphic")
    return _linked(contract, "", "passed" if matches else "violation",
                   "new movement changes balance by its quantity" if matches
                   else "new movement changed balance incorrectly",
                   contract.related_nodes, expected=expected, observed=actual,
                   kind="metamorphic")
