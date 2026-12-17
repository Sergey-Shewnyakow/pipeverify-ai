"""Evidence for the bounded business vocabulary verifiable with PipelineSpec 1.0."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TypedDict

from .models import Contract, CrossStageContract, CustomerMetricRelation, PipelineSpec, RevenueRelation, StockRelation, QueryRelation
from .verification import VerificationCheck, VerificationStatus, combined_status


def contract_scope_digest(spec: PipelineSpec, contract: Contract) -> str:
    # Repairs may change operations while preserving the approved business contract.
    scope = spec.model_dump(mode="json", include={"id", "sources", "target", "requirements"})
    scope["contract"] = contract.model_dump(mode="json", exclude={"provenance": {"approval"}})
    encoded = json.dumps(scope, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class _Evidence(TypedDict):
    status: VerificationStatus
    contract_id: str | None
    check_ids: list[str]
    reason: str


def _revenue_evidence(r: RevenueRelation, oracle: str) -> dict[str, tuple[str, ...]]:
    paid = (oracle + ":paid_filter", oracle + ":paid_item_rows")
    price = (oracle + ":line_amount",)
    total = (oracle, oracle + ":aggregate_flow")
    evidence = {
        f"Use only {r.paid_status} {r.orders_source}": paid,
        f"Line value is {r.quantity_column} times {r.unit_price_column}": price,
        f"Line price equals {r.quantity_column} times {r.unit_price_column}": price,
        f"Стоимость позиции равна {r.quantity_column} * {r.unit_price_column}": price,
        f"Стоимость позиции определяется как {r.quantity_column} * {r.unit_price_column}": price,
        f"Стоимость позиции в заказе рассчитывается как {r.quantity_column} * {r.unit_price_column}": price,
        f"The value of each order item is calculated as {r.quantity_column} multiplied by {r.unit_price_column}": price,
        f"Оплаченный заказ должен иметь {r.status_column} = '{r.paid_status}'": paid,
        f"A paid order is defined by {r.status_column} = '{r.paid_status}'": paid,
        f"Sum {r.result_revenue_column} by {r.customer_column}": total,
        f"Вывести результат в виде {r.customer_column} и суммы выручки ({r.result_revenue_column})": total,
        f"Нужно связать таблицы {r.orders_source} и {r.items_source} по ключу {r.order_key}": (oracle + ":join_keys",),
        f"Связать {r.orders_source} и {r.items_source} по {r.order_key}": (oracle + ":join_keys",),
        f"Join the {r.orders_source} and {r.items_source} tables on {r.order_key}": (oracle + ":join_keys",),
        (f"Связать {r.orders_source} и {r.items_source} по "
         f"{r.orders_source}.{r.order_key} = {r.items_source}.{r.order_key}"): (oracle + ":join_keys",),
    }
    if r.customer_column == "customer_id":
        evidence["Sum revenue by customer"] = total
        evidence["Суммировать выручку по каждому клиенту"] = total
        evidence["Сложить выручку по каждому клиенту"] = total
        evidence[f"Суммировать стоимость позиций по customer_id и вернуть customer_id и сумму {r.result_revenue_column}"] = total
        evidence["Sum the item values by customer_id and return customer_id and total revenue"] = total
        if r.result_revenue_column == "revenue":
            evidence["Sum the position costs by customer_id and output customer_id and revenue"] = total
    if (r.orders_source, r.status_column, r.paid_status) == ("orders", "status", "paid"):
        evidence["Использовать только оплаченные заказы"] = paid
        evidence["Учитывать только оплаченные заказы"] = paid
        evidence["Оплаченный заказ имеет status = 'paid'"] = paid
        if r.customer_column == "customer_id":
            evidence["Рассчитать сумму выручки по каждому клиенту только по оплаченным заказам"] = paid + total
            evidence["Суммировать стоимость позиций по customer_id для каждого клиента, используя только оплаченные заказы"] = paid + total
            evidence["Рассчитать сумму выручки по каждому клиенту, используя только оплаченные заказы"] = paid + total
            evidence["Рассчитать сумму выручки по каждому клиенту customer_id, используя только оплаченные заказы"] = paid + total
            evidence["Calculate the total revenue per customer by summing the value of order items from paid orders only"] = paid + total
            for text in (
                "Calculate the total revenue by customer_id only for orders with status 'paid'",
                "Calculate the revenue sum for each customer_id only for orders with status = 'paid'",
                "Сумма выручки по каждому клиенту должна быть рассчитана только на основе оплаченных заказов, где статус заказа равен 'paid'",
            ):
                evidence[text] = paid + total
    if (r.quantity_column, r.unit_price_column) == ("quantity", "unit_price"):
        evidence["The position cost is calculated as quantity multiplied by unit_price"] = price
        evidence["Стоимость каждой позиции в заказе рассчитывается как произведение количества на единицу цены (quantity * unit_price)"] = price
    if (r.orders_source, r.items_source, r.order_key) == ("orders", "order_items", "order_id"):
        evidence["Таблицы orders и order_items должны быть связаны по ключу orders.order_id = order_items.order_id"] = (oracle + ":join_keys",)
        evidence["Join orders and order_items tables on orders.order_id = order_items.order_id using an INNER JOIN"] = (oracle + ":join_keys", oracle + ":inner_join")
    return evidence


def _stock_evidence(r: StockRelation, oracle: str) -> dict[str, tuple[str, ...]]:
    evidence = {
        f"Only {r.receipt_value} and {r.shipment_value} are valid movement types":
            (oracle + ":input_categories", oracle + ":categories"),
        (f"Balance is {r.receipt_value} {r.quantity_column} minus "
         f"{r.shipment_value} {r.quantity_column}"): (oracle, oracle + ":sign"),
        (f"Balance is calculated as {r.receipt_value} {r.quantity_column} minus "
         f"{r.shipment_value} {r.quantity_column}"): (oracle, oracle + ":sign"),
        "Return one balance for every product, including products without movements":
            (oracle + ":product_grain",),
        "A balance record must be returned for every product, including those with no movements":
            (oracle + ":product_grain",),
    }
    if (r.receipt_value, r.shipment_value, r.quantity_column) == ("receipt", "shipment", "quantity"):
        evidence["Учитывать только движения receipt и shipment"] = evidence["Only receipt and shipment are valid movement types"]
        evidence["Остаток равен сумме поступлений минус сумма отгрузок"] = evidence["Balance is receipt quantity minus shipment quantity"]
    evidence["Вывести остаток каждого товара, включая товары без движений"] = (oracle + ":product_grain",)
    return evidence


def evidence_catalog(relation: RevenueRelation | StockRelation, oracle: str) -> dict[str, tuple[str, ...]]:
    if isinstance(relation, CustomerMetricRelation):
        evidence = _revenue_evidence(relation, oracle)
        # A sum requirement cannot be covered by COUNT or AVG, even by coincidence.
        if relation.metric != "revenue":
            evidence = {text: ids for text, ids in evidence.items()
                        if oracle + ":aggregate_flow" not in ids}
        evidence = {text: tuple(dict.fromkeys((oracle,) + tuple(
            oracle + ":paid_filter" if key.endswith(":paid_item_rows") else
            oracle + ":join_keys" if key.endswith(":inner_join") else key for key in ids)))
                    for text, ids in evidence.items()}
        if relation.metric == "order_count":
            evidence = {text: ids for text, ids in evidence.items()
                        if not any(key.endswith((":join_keys", ":line_amount")) for key in ids)}
            evidence[f"Count paid orders per {relation.customer_column}"] = (
                oracle, oracle + ":paid_filter", oracle + ":aggregate_flow", oracle + ":group_keys")
        elif relation.metric == "average_order":
            evidence[f"Average paid order value per {relation.customer_column}"] = (
                oracle, oracle + ":aggregate_flow", oracle + ":order_grain", oracle + ":group_keys")
        if relation.threshold:
            value = relation.threshold.canonical_value
            evidence[f"Result threshold: {relation.threshold.operator} {value}"] = (
                oracle, oracle + ":result_threshold")
        return evidence
    if isinstance(relation, RevenueRelation):
        return _revenue_evidence(relation, oracle)
    return _stock_evidence(relation, oracle)


def rule_text(text: str) -> str:
    return " ".join(text.split()).removesuffix(".")


def match_evidence(text: str, relation: RevenueRelation | StockRelation,
                   catalog: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """Match a complete clause. Identifiers and filter literals remain case-sensitive."""
    clause = rule_text(text)
    if clause in catalog:
        return catalog[clause]
    if isinstance(relation, RevenueRelation):
        r = relation
        fields = f"{re.escape(r.quantity_column)} (?i:times|multiplied by|×|\\*) {re.escape(r.unit_price_column)}"
        patterns = [
            (rf"(?i:calculate|compute) (?i:(?:the )?(?:line|item|position) (?:price|cost|amount) as) {fields}",
             f"Line value is {r.quantity_column} times {r.unit_price_column}"),
            (rf"(?i:include|keep|select) (?i:only )?{re.escape(r.orders_source)} (?i:where|with) "
             rf"{re.escape(r.status_column)}\s*=\s*'{re.escape(r.paid_status)}'",
             f"Use only {r.paid_status} {r.orders_source}"),
            (rf"(?i:sum|total) {re.escape(r.result_revenue_column)} (?i:for each|per|by) {re.escape(r.customer_column)}",
             f"Sum {r.result_revenue_column} by {r.customer_column}"),
        ]
    else:
        r = relation
        patterns = [
            (rf"(?i:accept|include|allow) (?i:only) {re.escape(r.receipt_value)} (?i:and) "
             rf"{re.escape(r.shipment_value)} (?i:movements|movement types)",
             f"Only {r.receipt_value} and {r.shipment_value} are valid movement types"),
            (rf"(?i:balance)\s*=\s*SUM\({re.escape(r.quantity_column)} (?i:for) {re.escape(r.receipt_value)}\)"
             rf"\s*[-−]\s*SUM\({re.escape(r.quantity_column)} (?i:for) {re.escape(r.shipment_value)}\)",
             f"Balance is {r.receipt_value} {r.quantity_column} minus {r.shipment_value} {r.quantity_column}"),
        ]
    for pattern, canonical in patterns:
        if re.fullmatch(pattern, clause):
            return catalog.get(canonical, ())
    return ()


def _evaluate(contract_id: str, required: tuple[str, ...],
              actual: dict[str, VerificationCheck]) -> _Evidence:
    parent = actual.get(contract_id)
    if parent is None or parent.status not in {"passed", "violation"}:
        return {"status": parent.status if parent else "not_executed", "contract_id": contract_id,
                "reason": parent.detail if parent else "Oracle did not run",
                "check_ids": [parent.id] if parent else []}
    results = [actual[key] for key in required if key in actual]
    statuses = {item.status for item in results}
    if len(results) != len(required):
        statuses.add("not_executed")
    status = combined_status(statuses)
    return {"status": status, "contract_id": contract_id, "check_ids": [item.id for item in results],
            "reason": ("Required checks ran" if status in {"passed", "violation"}
                       else "Required checks did not all run")}


def requirement_coverage(spec: PipelineSpec, checks: list[VerificationCheck]) -> VerificationCheck:
    # A requirement ID records intent. Only independently implemented oracle checks
    # can establish that the declared intent was actually tested.
    observations: dict[str, _Evidence] = {
        req.id: {"status": "not_executed", "contract_id": None, "check_ids": [],
                 "reason": "No confirmed cross-stage contract tests this requirement"}
        for req in spec.requirements
    }
    texts = {req.id: rule_text(req.text) for req in spec.requirements}
    for contract in spec.contracts:
        if not (isinstance(contract, CrossStageContract) and contract.scope == "cross_stage"
                and contract.provenance.confirmed):
            continue
        relation = contract.relation
        if isinstance(relation, QueryRelation):
            actual = {check.id: check for check in checks if check.contract_id == contract.id}
            outcome = _evaluate(contract.id, (contract.id,), actual)
            for req_id in contract.requirement_ids:
                observations[req_id] = outcome
            continue
        evidence = evidence_catalog(relation, contract.id)
        actual = {check.id: check for check in checks if check.contract_id == contract.id}
        for req_id in contract.requirement_ids:
            required = match_evidence(texts[req_id], relation, evidence)
            if not required:
                continue
            outcome = _evaluate(contract.id, required, actual)
            # Keep decisive evidence when multiple contracts refer to the same rule.
            previous = observations[req_id]["status"]
            if previous != "violation" and (previous != "passed" or outcome["status"] == "violation"):
                observations[req_id] = outcome

    missing = [key for key, item in observations.items() if item["status"] not in {"passed", "violation"}]
    status = "passed"
    if missing:
        status = ("not_applicable" if all(observations[key]["status"] == "not_applicable" for key in missing)
                  else "not_executed")
    return VerificationCheck(
        id="verification_coverage", kind="coverage", status=status,
        detail=("Missing functional evidence for: " + ", ".join(missing) if missing
                else "Every requirement has a functional check result"),
        requirement_ids=missing or list(texts), observed=observations,
    )
