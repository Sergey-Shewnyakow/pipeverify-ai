"""Seeded stock cases, kept separate from the older revenue-shaped domains."""

from __future__ import annotations

import random

from backend.models import PipelineSpec, StockRelation
from backend.stock_checks import stock_oracle
from backend.stock_demo import STOCK_FAULTS, stock_pipeline

from .templates import Scenario


STOCK_DOMAIN = "stock_ledger"
STOCK_FAMILIES = {"core": "development", "projection": "validation",
                  "source_select": "holdout"}


def stock_rows(rng: random.Random) -> dict[str, list[dict]]:
    quantities = [rng.randint(low, high) for low, high in
                  ((15, 30), (3, 8), (2, 9), (8, 16), (1, 5), (1, 4), (4, 12))]
    return {
        "products": [
            {"product_id": key, "product_name": name}
            for key, name in enumerate(("Phone", "Laptop", "Cable", "Mouse"), start=1)
        ],
        "stock_movements": [
            {"movement_id": index, "product_id": product,
             "movement_type": kind, "quantity": qty}
            for index, (product, kind, qty) in enumerate(zip(
                (1, 1, 1, 2, 2, 2, 3),
                ("receipt", "receipt", "shipment", "receipt", "shipment", "shipment", "receipt"),
                quantities,
            ), start=1)
        ],
    }


def expected_stock(rows: dict[str, list[dict]]) -> list[dict]:
    contract = next(item for item in stock_pipeline().contracts if item.id == "stock_balance")
    relation = contract.relation
    assert isinstance(relation, StockRelation)
    balances = {item["product_id"]: item["balance"] for item in stock_oracle(rows, relation)}
    return [{"product_id": item["product_id"], "product_name": item["product_name"],
             "balance": balances[item["product_id"]]} for item in rows["products"]]


def _family_spec(fault: str | None, family: str, case_id: str) -> PipelineSpec:
    document = stock_pipeline(fault).model_dump(mode="json")
    document["id"] = case_id
    if family == "projection":
        calculation = next(op for op in document["operations"] if op["id"] == "calculate_balance")
        output = document["target"]["output_schema"]
        document["operations"].insert(-1, {
            "id": "project_balance", "kind": "select", "inputs": ["calculate_balance"],
            "output_schema": output, "requirement_ids": ["product_grain"],
            "columns": [column["name"] for column in output["columns"]],
        })
        assert calculation["id"] == "calculate_balance"
        next(op for op in document["operations"] if op["id"] == "stock_result")["inputs"] = ["project_balance"]
    elif family == "source_select":
        source = next(op for op in document["operations"] if op["id"] == "read_movements")
        document["operations"].insert(2, {
            "id": "selected_movements", "kind": "select", "inputs": ["read_movements"],
            "output_schema": source["output_schema"], "requirement_ids": ["movement_types"],
            "columns": [column["name"] for column in source["output_schema"]["columns"]],
        })
        for op in document["operations"]:
            if op["id"] in {"receipts", "shipments"}:
                op["inputs"] = ["selected_movements"]
    elif family != "core":
        raise ValueError(f"unknown stock family: {family}")
    document["dependencies"] = []
    return PipelineSpec.model_validate(document)


def make_stock_scenarios(seed: int, replicates: int = 1,
                         *, families: tuple[str, ...] = tuple(STOCK_FAMILIES)) -> list[Scenario]:
    if replicates < 1:
        raise ValueError("replicates must be positive")
    rng = random.Random(seed)
    scenarios: list[Scenario] = []
    expected_by_fault = {
        "wrong_sign": ("calculate_balance", "stock_balance:sign"),
        "wrong_join": ("products_with_movements", "stock_balance:join_keys"),
        "missing_category": ("shipments", "stock_balance:categories"),
        "wrong_grouping": ("receipt_totals", "stock_balance:group_keys"),
    }
    for family in families:
        if family not in STOCK_FAMILIES:
            raise ValueError(f"unknown stock family: {family}")
        for replicate in range(1, replicates + 1):
            rows = stock_rows(rng)
            correct = expected_stock(rows)
            prefix = f"stock_ledger_{family}_r{replicate:03d}"
            for fault in (None, *STOCK_FAULTS):
                case_id = f"{prefix}_{fault or 'clean'}"
                specification = _family_spec(fault, family, case_id)
                origin, violation = expected_by_fault[fault] if fault else (None, None)
                scenarios.append(Scenario(
                    id=case_id, domain=STOCK_DOMAIN, family=f"stock_{family}",
                    split=STOCK_FAMILIES[family], specification=specification, source_rows=rows,
                    fault_type=fault, origin_task=origin, expected_violation=violation,
                    correct_result=correct,
                ))
    return scenarios
