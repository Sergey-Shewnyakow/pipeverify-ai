"""Controlled, typed mutations of valid pipeline specifications."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from backend.models import PipelineSpec

from .templates import Domain


@dataclass(frozen=True)
class FaultDefinition:
    name: str
    origin_task: str
    expected_violation: str


FAULTS = (
    FaultDefinition("missing_filter", "paid_orders", "paid_revenue:paid_filter"),
    FaultDefinition("wrong_join_key", "joined_items", "paid_revenue:join_keys"),
    FaultDefinition("row_multiplication", "duplicate_join", "paid_revenue:paid_item_rows"),
    FaultDefinition("wrong_aggregation", "customer_revenue", "paid_revenue:aggregate_flow"),
    FaultDefinition("record_loss", "drop_item", "paid_revenue:paid_item_rows"),
)


def _node(document: dict, node_id: str) -> dict:
    return next(node for node in document["operations"] if node["id"] == node_id)


def inject(specification: PipelineSpec, domain: Domain,
           fault: FaultDefinition) -> PipelineSpec:
    """Return a structurally valid mutant; never change the source data or label."""
    document = specification.model_dump(mode="json")
    operations = document["operations"]
    if fault.name == "missing_filter":
        operations[:] = [node for node in operations if node["id"] != "paid_orders"]
        _node(document, "joined_items")["inputs"][0] = "read_orders"
    elif fault.name == "wrong_join_key":
        _node(document, "joined_items")["left_on"] = domain.entity
    elif fault.name == "row_multiplication":
        joined = _node(document, "joined_items")
        duplicate = deepcopy(joined)
        duplicate.update(id="duplicate_join", inputs=["joined_items", joined["inputs"][1]])
        operations.insert(next(index for index, node in enumerate(operations)
                               if node["id"] == "priced_items"), duplicate)
        _node(document, "priced_items")["inputs"] = ["duplicate_join"]
    elif fault.name == "wrong_aggregation":
        _node(document, "customer_revenue")["aggregates"][0]["column"] = domain.price
    elif fault.name == "record_loss":
        joined = _node(document, "joined_items")
        dropped = {
            "id": "drop_item", "kind": "filter", "inputs": ["joined_items"],
            "output_schema": deepcopy(joined["output_schema"]),
            "requirement_ids": ["paid_only"], "column": domain.quantity, "equals": 1,
        }
        operations.insert(next(index for index, node in enumerate(operations)
                               if node["id"] == "priced_items"), dropped)
        _node(document, "priced_items")["inputs"] = ["drop_item"]
    else:
        raise ValueError(f"unsupported fault: {fault.name}")
    document["id"] = f'{specification.id}_{fault.name}'
    document["dependencies"] = []
    return PipelineSpec.model_validate(document)
