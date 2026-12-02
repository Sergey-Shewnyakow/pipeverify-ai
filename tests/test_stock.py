"""Stock ledger checks use changing CSV rows and an independent source oracle."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.models import PipelineSpec
from backend.run import run_pipeline
from backend.stock_checks import stock_oracle
from backend.stock_demo import STOCK_FAULTS, stock_pipeline
from backend.verification import read_source


DATA = Path(__file__).resolve().parents[1] / "examples" / "stock"


def copy_data(tmp_path: Path) -> Path:
    root = tmp_path / "stock"
    root.mkdir()
    for name in ("products.csv", "stock_movements.csv"):
        shutil.copyfile(DATA / name, root / name)
    return root


def append_movement(data: Path, row: tuple[int, int, str, int]) -> None:
    with (data / "stock_movements.csv").open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(row)


def contract(report, check_id: str):
    return next(item for item in report.checks if item.id == check_id)


def test_stock_positive_json_roundtrip_and_source_oracle() -> None:
    spec = PipelineSpec.from_json(stock_pipeline().to_json())
    report = run_pipeline(spec, DATA)
    assert report.passed, report.model_dump()
    assert [(row["product_id"], row["balance"]) for row in report.result] == [
        (1, 18), (2, 5), (3, 8), (4, 0),
    ]
    assert contract(report, "stock_balance").status == "passed"
    assert contract(report, "receipt_increase").status == "passed"
    assert contract(report, "shipment_decrease").status == "passed"
    assert "COALESCE" in report.sql and " - " in report.sql


def test_stock_oracle_follows_changed_receipts_and_shipments(tmp_path: Path) -> None:
    data = copy_data(tmp_path)
    append_movement(data, (8, 1, "receipt", 11))
    append_movement(data, (9, 3, "shipment", 2))
    spec = stock_pipeline()
    report = run_pipeline(spec, data)
    assert report.passed, report.model_dump()
    assert {row["product_id"]: row["balance"] for row in report.result} == {
        1: 29, 2: 5, 3: 6, 4: 0,
    }
    sources = {source.id: read_source(source, data) for source in spec.sources}
    expected = stock_oracle(sources,
                            next(item.relation for item in spec.contracts if item.id == "stock_balance"))
    assert [(row["product_id"], row["balance"]) for row in expected] == [
        (1, 29), (2, 5), (3, 6), (4, 0),
    ]
    assert contract(report, "stock_balance").expected == expected


@pytest.mark.parametrize("fault,diagnostic,probe", [
    ("wrong_sign", "stock_balance:sign", "receipt_increase"),
    ("wrong_join", "stock_balance:join_keys", "shipment_decrease"),
    ("missing_category", "stock_balance:categories", "receipt_increase"),
    ("wrong_grouping", "stock_balance:group_keys", "receipt_increase"),
])
def test_stock_fault_is_localized_by_confirmed_contract(
        fault: str, diagnostic: str, probe: str) -> None:
    assert fault in STOCK_FAULTS
    report = run_pipeline(stock_pipeline(fault), DATA)
    assert report.status == "violation", report.model_dump()
    if fault == "wrong_sign":
        coverage = contract(report, "verification_coverage").observed
        assert coverage["stock_formula"]["status"] == "violation"
        assert coverage["movement_types"]["status"] == coverage["product_grain"]["status"] == "passed"
    assert contract(report, "stock_balance").status == "violation"
    assert contract(report, diagnostic).status == "violation"
    assert contract(report, diagnostic).task_ids
    assert contract(report, probe).status == "violation"


def test_stock_contract_provenance_and_unconfirmed_rule(tmp_path: Path) -> None:
    spec = stock_pipeline()
    for item in spec.contracts:
        assert item.requirement_ids and item.related_nodes
        assert item.provenance.evidence and item.provenance.confirmed
    document = spec.model_dump(mode="json")
    contract_data = next(item for item in document["contracts"] if item["id"] == "stock_balance")
    contract_data["provenance"] = {
        "origin": "llm", "evidence": "unreviewed proposal", "status": "proposed",
        "confirmed_by": None,
    }
    candidate = PipelineSpec.model_validate(document)
    report = run_pipeline(candidate, DATA)
    assert not report.passed
    assert contract(report, "stock_balance").status == "not_executed"


def test_invalid_calculate_expression_is_rejected() -> None:
    document = stock_pipeline().model_dump(mode="json")
    operation = next(item for item in document["operations"] if item["id"] == "calculate_balance")
    operation["multiply"] = ["received_quantity", "shipped_quantity"]
    with pytest.raises(ValidationError, match="exactly one"):
        PipelineSpec.model_validate(document)


def test_invalid_stock_contract_binding_is_rejected() -> None:
    document = stock_pipeline().model_dump(mode="json")
    item = next(contract for contract in document["contracts"]
                if contract["id"] == "stock_balance")
    item["relation"]["product_key"] = "missing_key"
    with pytest.raises(ValidationError, match="unknown column"):
        PipelineSpec.model_validate(document)
