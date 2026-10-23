"""Small fixed DAG families and independently labelled CSV cases."""

from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from backend.demo import demo_pipeline
from backend.models import PipelineSpec


@dataclass(frozen=True)
class Domain:
    name: str
    order_source: str
    item_source: str
    key: str
    entity: str
    status: str
    accepted: str
    rejected: str
    label: str
    quantity: str
    price: str
    amount: str
    total: str
    labels: tuple[str, str, str, str]

    def substitutions(self) -> dict[str, str]:
        return {
            "orders": self.order_source, "order_items": self.item_source,
            "order_id": self.key, "customer_id": self.entity,
            "status": self.status, "paid": self.accepted,
            "cancelled": self.rejected, "product": self.label,
            "quantity": self.quantity, "unit_price": self.price,
            "line_amount": self.amount, "revenue": self.total,
        }


DOMAINS = (
    Domain("shop", "orders", "order_items", "order_id", "customer_id", "status",
           "paid", "cancelled", "product", "quantity", "unit_price", "line_amount",
           "revenue", ("phone", "case", "headphones", "keyboard")),
    Domain("logistics", "shipments", "shipment_lines", "shipment_id", "route_id",
           "shipment_status", "delivered", "cancelled", "cargo", "packages", "rate",
           "line_cost", "billed_amount", ("parcel", "crate", "returned", "pallet")),
    Domain("warehouse", "movements", "movement_lines", "movement_id", "warehouse_id",
           "movement_status", "posted", "void", "sku", "units", "unit_cost",
           "stock_value", "inventory_value", ("widget", "bolt", "obsolete", "sensor")),
)

FAMILY_SPLITS = {"core": "development", "projection": "validation",
                 "source_select": "holdout"}


@dataclass(frozen=True)
class Scenario:
    id: str
    domain: str
    family: str
    split: str
    specification: PipelineSpec
    source_rows: dict[str, list[dict[str, Any]]]
    fault_type: str | None
    origin_task: str | None
    expected_violation: str | None
    correct_result: list[dict[str, Any]]

    @property
    def faulty(self) -> bool:
        return self.fault_type is not None


def _replace(value: Any, substitutions: dict[str, str]) -> Any:
    if isinstance(value, str):
        return substitutions.get(value, value)
    if isinstance(value, list):
        return [_replace(item, substitutions) for item in value]
    if isinstance(value, dict):
        return {key: _replace(item, substitutions) for key, item in value.items()}
    return value


def _operation(document: dict, node_id: str) -> dict:
    return next(node for node in document["operations"] if node["id"] == node_id)


def template(domain: Domain, family: str) -> PipelineSpec:
    if family not in FAMILY_SPLITS:
        raise ValueError(f"unknown pipeline family: {family}")
    document = _replace(demo_pipeline().model_dump(mode="json"), domain.substitutions())
    document["id"] = f"{domain.name}_{family}"
    for source in document["sources"]:
        source["file"] = f'{source["id"]}.csv'
    document["contracts"] = [contract for contract in document["contracts"]
                             if contract["id"] != "joined_item_count"]
    document["requirements"][0]["text"] = f"Use only {domain.accepted} {domain.order_source}"
    document["requirements"][1]["text"] = f"Line value is {domain.quantity} times {domain.price}"
    document["requirements"][2]["text"] = f"Sum {domain.total} by {domain.entity}"
    for contract in document["contracts"]:
        contract["provenance"]["evidence"] = "Fixed experiment template and generated fixture"
    if family == "projection":
        priced = _operation(document, "priced_items")
        columns = [domain.entity, domain.price, domain.amount]
        projected = {
            "id": "projected_items", "kind": "select", "inputs": ["priced_items"],
            "output_schema": {"columns": [column for column in priced["output_schema"]["columns"]
                                          if column["name"] in columns], "grain": []},
            "requirement_ids": ["customer_total"], "columns": columns,
        }
        document["operations"].insert(-1, projected)
        _operation(document, "customer_revenue")["inputs"] = ["projected_items"]
    elif family == "source_select":
        read = _operation(document, "read_items")
        selected = {
            "id": "selected_items", "kind": "select", "inputs": ["read_items"],
            "output_schema": read["output_schema"],
            "requirement_ids": ["line_price"],
            "columns": [column["name"] for column in read["output_schema"]["columns"]],
        }
        document["operations"].insert(2, selected)
        _operation(document, "joined_items")["inputs"][1] = "selected_items"
    document["dependencies"] = []
    return PipelineSpec.model_validate(document)


def generated_rows(domain: Domain, rng: random.Random) -> dict[str, list[dict[str, Any]]]:
    start = rng.randrange(100, 900) * 10
    prices = [Decimal(rng.randrange(low, high)) for low, high in
              ((30, 90), (8, 30), (20, 60), (15, 55))]
    orders = [
        {domain.key: start + 1, domain.entity: 1, domain.status: domain.accepted},
        {domain.key: start + 2, domain.entity: 2, domain.status: domain.rejected},
        {domain.key: start + 3, domain.entity: 1, domain.status: domain.accepted},
    ]
    items = [
        {domain.key: start + order, domain.label: label, domain.quantity: qty,
         domain.price: price}
        for order, label, qty, price in zip(
            (1, 1, 2, 3), domain.labels, (1, 2, 1, 1), prices,
        )
    ]
    return {domain.order_source: orders, domain.item_source: items}


def independent_result(domain: Domain, sources: dict[str, list[dict]]) -> list[dict[str, Any]]:
    """Ground truth is calculated from source records, without IR or SQL compilation."""
    accepted = {row[domain.key]: row[domain.entity]
                for row in sources[domain.order_source]
                if row[domain.status] == domain.accepted}
    totals: dict[int, Decimal] = {}
    for item in sources[domain.item_source]:
        entity = accepted.get(item[domain.key])
        if entity is not None:
            totals[entity] = totals.get(entity, Decimal(0)) + item[domain.quantity] * item[domain.price]
    return [{domain.entity: entity, domain.total: value.quantize(Decimal("0.01"))}
            for entity, value in sorted(totals.items())]
