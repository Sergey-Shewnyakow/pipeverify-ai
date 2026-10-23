from __future__ import annotations

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.compiler import compile_pipeline
from backend.demo import demo_pipeline
from backend.models import PipelineSpec
from backend.run import run_pipeline
from backend.verification import cross_stage_check, read_source


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "paid_revenue.pipeline.json"


def payload() -> dict:
    return demo_pipeline().model_dump(mode="json")


def operation(document: dict, node_id: str) -> dict:
    return next(node for node in document["operations"] if node["id"] == node_id)


def contract(document: dict, contract_id: str) -> dict:
    return next(item for item in document["contracts"] if item["id"] == contract_id)


def validate_with_fresh_edges(document: dict) -> PipelineSpec:
    document["dependencies"] = []
    return PipelineSpec.model_validate(document)


def test_json_round_trip_without_information_loss() -> None:
    expected = demo_pipeline()
    saved = PipelineSpec.from_json(EXAMPLE.read_text(encoding="utf-8"))
    restored = PipelineSpec.from_json(expected.to_json())
    assert saved == expected == restored
    assert json.loads(restored.to_json()) == json.loads(expected.to_json())
    assert len(saved.dependencies) == 7
    assert saved.target.output_schema.grain == ["customer_id"]


def test_cycle_is_detected() -> None:
    document = payload()
    operation(document, "paid_orders")["inputs"] = ["customer_revenue"]
    with pytest.raises(ValidationError, match="cycle"):
        validate_with_fresh_edges(document)


def test_operation_array_order_does_not_define_execution_order() -> None:
    document = payload()
    document["operations"].reverse()
    reordered = PipelineSpec.model_validate(document)
    assert run_pipeline(reordered, EXAMPLE.parent).passed


def test_nonexistent_task_and_mismatched_dependency_are_detected() -> None:
    document = payload()
    operation(document, "paid_orders")["inputs"] = ["missing_task"]
    with pytest.raises(ValidationError, match="unknown or invalid input task"):
        validate_with_fresh_edges(document)

    document = payload()
    document["dependencies"].pop()
    with pytest.raises(ValidationError, match="dependencies do not match"):
        PipelineSpec.model_validate(document)


def test_incompatible_calculation_type_is_detected() -> None:
    document = payload()
    operation(document, "priced_items")["multiply"] = ["quantity", "product"]
    with pytest.raises(ValidationError, match="numeric columns"):
        PipelineSpec.model_validate(document)


def test_invalid_join_key_is_detected() -> None:
    document = payload()
    operation(document, "joined_items")["right_on"] = "product"
    with pytest.raises(ValidationError, match="join key type mismatch"):
        PipelineSpec.model_validate(document)


@pytest.mark.parametrize("mutation,pattern", [
    (lambda doc: contract(doc, "quantity_present").update(column="absent"), "unknown column"),
    (lambda doc: contract(doc, "paid_revenue").update(tolerance="-1"), "greater than or equal"),
    (lambda doc: contract(doc, "paid_revenue").update(related_nodes=["orders"]),
     "relation nodes missing"),
    (lambda doc: contract(doc, "paid_revenue").update(rule="eval"), "literal_error"),
    (lambda doc: contract(doc, "paid_revenue")["preconditions"].append(
        {"kind": "non_empty", "node_id": "missing_task"}), "precondition node outside"),
    (lambda doc: contract(doc, "paid_revenue").update(
        provenance={"origin": "llm", "evidence": "model proposal", "status": "confirmed"}),
     "independent confirmation"),
])
def test_invalid_contracts_are_detected(mutation, pattern: str) -> None:
    document = payload()
    mutation(document)
    with pytest.raises(ValidationError, match=pattern):
        PipelineSpec.model_validate(document)


def test_unknown_operation_and_format_version_are_rejected() -> None:
    document = payload()
    operation(document, "priced_items")["kind"] = "python"
    with pytest.raises(ValidationError, match="union_tag_invalid"):
        PipelineSpec.model_validate(document)

    document = payload()
    document["format_version"] = "2.0"
    with pytest.raises(ValidationError, match="literal_error"):
        PipelineSpec.model_validate(document)


def test_duplicate_ids_and_wrong_null_or_grain_are_rejected() -> None:
    document = payload()
    operation(document, "paid_orders")["id"] = "orders"
    with pytest.raises(ValidationError, match="duplicate ID"):
        validate_with_fresh_edges(document)

    document = payload()
    operation(document, "customer_revenue")["output_schema"]["grain"] = []
    with pytest.raises(ValidationError, match="grain mismatch"):
        PipelineSpec.model_validate(document)

    document = payload()
    operation(document, "joined_items")["output_schema"]["columns"][-1]["nullable"] = True
    with pytest.raises(ValidationError, match="NULL or grain mismatch"):
        PipelineSpec.model_validate(document)


def test_cast_type_and_nullable_rules() -> None:
    document = payload()
    base = operation(document, "priced_items")
    cast_schema = deepcopy(base["output_schema"])
    cast_schema["columns"].append({"name": "quantity_text", "type": "text", "nullable": False})
    document["operations"].insert(-1, {
        "id": "cast_quantity", "kind": "cast", "inputs": ["priced_items"],
        "output_schema": cast_schema, "requirement_ids": ["line_price"],
        "column": "quantity", "name": "quantity_text", "to_type": "text",
        "on_error": "reject",
    })
    operation(document, "customer_revenue")["inputs"] = ["cast_quantity"]
    valid = validate_with_fresh_edges(document)
    assert valid.operations[-2].kind == "cast"
    assert run_pipeline(valid, EXAMPLE.parent).passed

    document = valid.model_dump(mode="json")
    operation(document, "cast_quantity")["to_type"] = "integer"
    with pytest.raises(ValidationError, match="unsupported cast"):
        PipelineSpec.model_validate(document)


def test_nullable_filter_column_becomes_non_null() -> None:
    document = payload()
    document["sources"][0]["input_schema"]["columns"][2]["nullable"] = True
    operation(document, "read_orders")["output_schema"]["columns"][2]["nullable"] = True
    valid = PipelineSpec.model_validate(document)
    assert valid.operations[2].output_schema.by_name()["status"].nullable is False
    assert 'WHERE "status" = \'paid\'' in compile_pipeline(valid)
    assert run_pipeline(valid, EXAMPLE.parent).passed


def test_cross_stage_absolute_tolerance_is_applied() -> None:
    spec = demo_pipeline()
    contract = next(item for item in spec.contracts if item.id == "paid_revenue")
    sources = {source.id: read_source(source, EXAMPLE.parent) for source in spec.sources}
    slightly_wrong = [{"customer_id": 1, "revenue": Decimal("55000.01")}]
    assert cross_stage_check(contract, sources, slightly_wrong, spec).status == "violation"
    tolerant = contract.model_copy(update={"tolerance": Decimal("0.02")})
    assert cross_stage_check(tolerant, sources, slightly_wrong, spec).status == "passed"


def test_invalid_example_files_are_rejected() -> None:
    directory = EXAMPLE.parent / "invalid"
    paths = sorted(directory.glob("*.json"))
    assert len(paths) >= 3
    for path in paths:
        with pytest.raises(ValidationError):
            PipelineSpec.from_json(path.read_text(encoding="utf-8"))
