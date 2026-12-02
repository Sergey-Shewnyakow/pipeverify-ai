"""Prepare and bind user-reviewed contracts for the two executable domain oracles."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from pydantic import ValidationError

from backend.demo import demo_pipeline
from backend.models import (ContractProvenance, CrossStageContract, CustomerMetricRelation,
                            Derive, Filter, Group, PipelineSpec, ResultThreshold,
                            ReviewedApproval, RevenueRelation, StockRelation)
from backend.requirement_coverage import contract_scope_digest, evidence_catalog, match_evidence
from backend.stock_demo import stock_pipeline
from backend.spec_validation import topological_operations
from .models import ContractDecision, ContractReview, RequirementsSpec, ReviewRule


def prepare_review(requirements: RequirementsSpec) -> ContractReview:
    sources = {s.id: s.input_schema for s in requirements.sources}
    rules = []
    gaps = []
    oracle = None
    relation = None
    scope = "Для проверки требуется схема заказов и позиций либо товаров и движений."
    for fixture in (demo_pipeline(), stock_pipeline()):
        if sources != {s.id: s.input_schema for s in fixture.sources}:
            continue
        base = next(c for c in fixture.contracts if isinstance(c, CrossStageContract) and c.scope == "cross_stage")
        oracle, relation = base.rule, base.relation
        if isinstance(relation, RevenueRelation):
            texts = [r.text.removesuffix(".") for r in requirements.requirements]
            count = f"Count paid orders per {relation.customer_column}" in texts
            average = f"Average paid order value per {relation.customer_column}" in texts
            predicates = [re.fullmatch(r"Result threshold: (gt|gte|lt|lte) (-?\d+(?:\.\d+)?)", text)
                          for text in texts]
            predicates = [match for match in predicates if match]
            if count or average or predicates:
                try:
                    threshold = (ResultThreshold(operator=predicates[0][1], value=predicates[0][2])
                                 if predicates else None)
                except ValidationError:
                    threshold = None  # The unrepresentable requirement remains a coverage gap.
                relation = CustomerMetricRelation(**relation.model_dump(),
                    metric="order_count" if count else "average_order" if average else "revenue",
                    threshold=threshold)
                oracle = "customer_metric"
        catalog = evidence_catalog(relation, oracle)
        matches = {r.id: match_evidence(r.text, relation, catalog) for r in requirements.requirements}
        gaps = [f"{r.id} — отсутствует независимая проверка: {r.text}" for r in requirements.requirements
                if not matches[r.id]]
        if isinstance(relation, RevenueRelation):
            scope = "Заказы и позиции заказа. Выручка считается отдельно для каждого клиента."
            join = f"{relation.orders_source}.{relation.order_key} = {relation.items_source}.{relation.order_key}"
            if any(f"{oracle}:inner_join" in ids for ids in matches.values()):
                join = "INNER JOIN " + join
            definitions = [
                ("filter", f"{relation.orders_source}.{relation.status_column} = '{relation.paid_status}'", "paid_filter"),
                ("join", join, "join_keys"),
                ("formula", f"{relation.items_source}.{relation.quantity_column} × {relation.items_source}.{relation.unit_price_column}", "line_amount"),
                ("group", f"SUM(стоимость позиции) по {relation.orders_source}.{relation.customer_column}", "aggregate_flow"),
            ]
        else:
            scope = "Товары и движения склада. В результат входят товары без движений с нулевым остатком."
            definitions = [
                ("filter", f"{relation.movements_source}.{relation.type_column} ∈ {{{relation.receipt_value}, {relation.shipment_value}}}", "categories"),
                ("join", f"{relation.products_source}.{relation.product_key} = {relation.movements_source}.{relation.product_key}", "join_keys"),
                ("formula", f"SUM({relation.quantity_column} для {relation.receipt_value}) − SUM({relation.quantity_column} для {relation.shipment_value})", "sign"),
                ("group", f"Один остаток по {relation.products_source}.{relation.product_key}", "product_grain"),
            ]
        if isinstance(relation, CustomerMetricRelation):
            scope = ("Оплаченные заказы; одна строка на клиента. "
                     + ("Количество включает заказы без позиций." if relation.metric == "order_count" else
                        "Заказы без позиций исключены; средний чек — среднее сумм заказов."
                        if relation.metric == "average_order" else "Выручка равна сумме стоимостей позиций."))
            if relation.metric == "order_count":
                definitions = [("filter", f"{relation.status_column} = '{relation.paid_status}'", "paid_filter"),
                               ("group", f"COUNT({relation.order_key}) BY {relation.customer_column}", "aggregate_flow")]
            elif relation.metric == "average_order":
                definitions[-1] = ("group", f"SUM(quantity * unit_price) BY customer_id, order_id; "
                                    f"AVG(order_total) BY {relation.customer_column}", "aggregate_flow")
            if relation.threshold:
                definitions.append(("filter", f"Result {relation.threshold.operator} {relation.threshold.value} "
                                    "after customer aggregation", "result_threshold"))
        for kind, expression, suffix in definitions:
            ids = [rid for rid, evidence in matches.items() if f"{oracle}:{suffix}" in evidence]
            rules.append(ReviewRule(kind=kind, expression=expression, requirement_ids=ids))
            # The join key can be established independently from validated source metadata.
            if not ids and kind != "join":
                gaps.append(f"В требованиях не установлено правило: {expression}")
        break
    if oracle is None:
        gaps.append(scope)
        gaps.extend(f"{r.id} — {r.text}" for r in requirements.requirements)
    review = ContractReview(revision="", oracle=oracle, parameters=relation, rules=rules,
                            applicability=scope, gaps=gaps)
    snapshot = {"catalog_version": 2 if isinstance(relation, CustomerMetricRelation) else 1,
                "requirements": requirements.model_dump(mode="json"),
                "proposal": review.model_dump(mode="json", exclude={"revision", "decision", "decided_at", "binding_error"})}
    digest = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
    return review.model_copy(update={"revision": digest})


def decide_review(requirements: RequirementsSpec, decision: ContractDecision) -> ContractReview:
    review = prepare_review(requirements)
    if decision.revision != review.revision:
        raise ValueError("Версия требований или параметров контракта изменилась. Проверьте предложение снова.")
    if decision.accept and (review.gaps or requirements.clarifications):
        raise ValueError("Для части требований отсутствует независимая проверка.")
    return review.model_copy(update={"decision": decision, "decided_at": datetime.now(timezone.utc)})


def _stock_aliases(spec: PipelineSpec, relation: StockRelation) -> StockRelation | None:
    # Output aliases are physical names. Resolve each sum from its movement category,
    # keeping the approved receipt-minus-shipment order independent of the candidate.
    categories = {source.id: {None} if source.id == relation.movements_source else set()
                  for source in spec.sources}
    for operation in topological_operations(spec):
        values = set().union(*(categories[node_id] for node_id in operation.inputs))
        if isinstance(operation, Filter) and operation.column == relation.type_column and values:
            values = {operation.equals} if None in values or operation.equals in values else set()
        categories[operation.id] = values
    aliases = {}
    for group in (op for op in spec.operations if isinstance(op, Group)):
        values = categories[group.inputs[0]]
        if len(values) == 1 and None not in values:
            category = next(iter(values))
            for agg in group.aggregates:
                if agg.function == "sum" and agg.column == relation.quantity_column:
                    aliases.setdefault(category, []).append(agg.alias)
    totals = [c.name for c in spec.target.output_schema.columns
              if c.type == "integer" and c.name != relation.result_product_column]
    if relation.result_balance_column in totals:
        totals = [relation.result_balance_column]
    if len(totals) != 1:
        return None
    fields = {c.name for op in spec.operations for c in op.output_schema.columns}
    updates = {"result_balance_column": totals[0]}
    for key, category in (("receipt_total_column", relation.receipt_value),
                          ("shipment_total_column", relation.shipment_value)):
        if getattr(relation, key) in fields:
            continue
        candidates = aliases.get(category, [])
        if len(candidates) != 1:
            return None
        updates[key] = candidates[0]
    return relation.model_copy(update=updates)


def bind_review(spec: PipelineSpec, requirements: RequirementsSpec,
                review: ContractReview) -> tuple[PipelineSpec, str | None]:
    if not review.decision or not review.decision.accept:
        return spec, None
    fresh = prepare_review(requirements)
    if (review.decision.revision != fresh.revision or fresh.gaps or fresh.parameters is None
            or [(r.id, r.text) for r in spec.requirements] != [(r.id, r.text) for r in requirements.requirements]
            or spec.sources != requirements.sources):
        raise ValueError("Подтверждение контракта не соответствует спецификации.")
    relation = fresh.parameters
    fixture = stock_pipeline()
    if isinstance(relation, CustomerMetricRelation):
        totals = [c.name for c in spec.output_schema.columns
                  if c.name != relation.result_customer_column and c.type in {"integer", "decimal"}]
        calculations = [op.name for op in spec.operations if isinstance(op, Derive)]
        if len(totals) != 1 or (relation.metric != "order_count" and len(calculations) != 1):
            return spec, "Не удалось однозначно связать показатель клиента и стоимость позиции с DAG."
        updates = {"result_revenue_column": totals[0]}
        if relation.metric != "order_count":
            updates["line_amount_column"] = calculations[0]
        if relation.metric == "average_order":
            final_groups = [op for op in spec.operations if isinstance(op, Group)
                            and any(a.alias == totals[0] for a in op.aggregates)]
            parent = (next((op for op in spec.operations if op.id == final_groups[0].inputs[0]), None)
                      if len(final_groups) == 1 else None)
            # Bind a physical alias without accepting the candidate's group keys.
            # The independent order_grain check must diagnose wrong grouping.
            if isinstance(parent, Group) and len(parent.aggregates) == 1:
                updates["order_amount_column"] = parent.aggregates[0].alias
            elif len(final_groups) == 1 and len(final_groups[0].aggregates) == 1:
                updates["order_amount_column"] = final_groups[0].aggregates[0].column or relation.order_amount_column
            else:
                return spec, "Не удалось однозначно определить вход среднего чека."
        relation = relation.model_copy(update=updates)
        contract = CrossStageContract(id="customer_metric", scope="cross_stage", rule="customer_metric",
                    target=spec.result,
                    related_nodes=([relation.orders_source] +
                        ([relation.items_source] if relation.metric != "order_count" else []) + [spec.result]),
                    requirement_ids=[r.id for r in requirements.requirements], relation=relation,
                    provenance=ContractProvenance(origin="user", status="confirmed", confirmed_by="user",
                        evidence=f"revision={fresh.revision}\n" + "\n".join(
                            dict.fromkeys(r.evidence for r in requirements.requirements))))
        contract.provenance.approval = ReviewedApproval(revision=fresh.revision,
                                    scope_digest=contract_scope_digest(spec, contract))
        try:
            return PipelineSpec.model_validate(spec.model_dump(mode="python") | {"contracts": [contract]}), None
        except ValidationError:
            return spec, "DAG не соответствует подтверждённым типам, ключам или зерну результата."
    if isinstance(relation, RevenueRelation):
        fixture = demo_pipeline()
        # Bind physical aliases only. The source columns, formula, status and grouping stay fixed.
        amounts = [op.name for op in spec.operations if isinstance(op, Derive)]
        if relation.line_amount_column in amounts:
            amounts = [relation.line_amount_column]
        totals = [c.name for c in spec.target.output_schema.columns
                  if c.type in {"integer", "decimal"} and c.name != relation.result_customer_column]
        if len(amounts) != 1 or len(totals) != 1:
            return spec, "Не удалось однозначно связать стоимость позиции и итоговую выручку со столбцами DAG."
        relation = relation.model_copy(update={"line_amount_column": amounts[0], "result_revenue_column": totals[0]})
    else:
        relation = _stock_aliases(spec, relation)
        if relation is None:
            return spec, "Не удалось однозначно определить суммы поступлений, отгрузок и поле остатка в DAG."
    catalog = evidence_catalog(relation, fresh.oracle)
    if any(not match_evidence(r.text, relation, catalog) for r in requirements.requirements):
        return spec, "Имена выходных полей DAG расходятся с подтверждённым требованием."
    ids_by_kind = {rule.kind: rule.requirement_ids for rule in fresh.rules}
    contracts = []
    for contract in fixture.contracts:
        if not isinstance(contract, CrossStageContract):
            continue
        ids = ([r.id for r in requirements.requirements] if contract.scope == "cross_stage"
               else ids_by_kind["filter" if isinstance(relation, RevenueRelation) else "formula"])
        quotes = list(dict.fromkeys(r.evidence for r in requirements.requirements if r.id in ids))
        bound = contract.model_copy(update={
            "relation": relation, "target": spec.result, "related_nodes": [s.id for s in spec.sources] + [spec.result],
            "requirement_ids": ids, "provenance": contract.provenance.model_copy(update={
                "origin": "user", "confirmed_by": "user", "evidence": f"revision={fresh.revision}\n" + "\n".join(quotes),
            }),
        })
        bound.provenance.approval = ReviewedApproval(revision=fresh.revision, scope_digest=contract_scope_digest(spec, bound))
        contracts.append(bound)
    try:
        return PipelineSpec.model_validate(spec.model_dump(mode="python") | {"contracts": contracts}), None
    except ValidationError:
        return spec, "Поля DAG не соответствуют утверждённым параметрам и схемам контракта."
