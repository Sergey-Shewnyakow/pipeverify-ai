from __future__ import annotations

import csv
import json
import shutil
import sys
from decimal import Decimal
from pathlib import Path

from backend.demo import demo_pipeline
from backend.cli import main as cli_main
from backend.models import ContractProvenance
from backend.run import run_pipeline
from backend.verification_engine import _report_value


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def fixture_copy(tmp_path: Path) -> Path:
    for name in ("orders.csv", "order_items.csv"):
        shutil.copyfile(EXAMPLES / name, tmp_path / name)
    return tmp_path


def append_csv(path: Path, values: list[str]) -> None:
    with path.open("a", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(values)


def test_report_decimal_scale_removes_only_padding_zeros() -> None:
    assert _report_value(Decimal("55000.0000000000")) == Decimal("55000.00")
    assert _report_value(Decimal("1.2345678901")) == Decimal("1.2345678901")


def test_reference_pipeline_reaches_expected_result() -> None:
    report = run_pipeline(demo_pipeline(), EXAMPLES)
    assert report.passed, report.model_dump()
    assert report.result == [{"customer_id": 1, "revenue": Decimal("55000.00")}]
    assert {check.id for check in report.checks if check.status == "passed"} >= {
        "input_orders", "input_order_items", "orders_key", "quantity_present",
        "line_amount_present",
        "compile", "execution", "paid_revenue", "cancelled_order_invariance",
    }


def test_revenue_and_independent_oracle_follow_input_values(tmp_path: Path) -> None:
    data_dir = fixture_copy(tmp_path)
    items = data_dir / "order_items.csv"
    contents = items.read_text(encoding="utf-8")
    items.write_text(contents.replace("50000", "60000"), encoding="utf-8")

    report = run_pipeline(demo_pipeline(), data_dir)

    assert report.passed, report.model_dump()
    assert report.result == [{"customer_id": 1, "revenue": Decimal("65000.00")}]
    contract = next(check for check in report.checks if check.id == "paid_revenue")
    assert contract.status == "passed"
    assert contract.expected == [{"customer_id": 1, "revenue": Decimal("65000")}]


def test_cli_custom_csv_does_not_use_reference_only_row_count(
        tmp_path: Path, monkeypatch, capsys) -> None:
    data_dir = fixture_copy(tmp_path)
    append_csv(data_dir / "orders.csv", ["104", "1", "paid"])
    append_csv(data_dir / "order_items.csv", ["104", "mouse", "1", "5000"])
    monkeypatch.setattr(sys, "argv", ["pipeverify", "--data-dir", str(data_dir)])

    assert cli_main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "passed"
    assert report["result"] == [{"customer_id": 1, "revenue": "60000.00"}]
    assert not any(check["id"] == "joined_item_count" for check in report["checks"])
    assert next(check for check in report["checks"]
                if check["id"] == "paid_revenue")["status"] == "passed"


def test_cancelled_order_is_metamorphically_irrelevant(tmp_path: Path) -> None:
    data_dir = fixture_copy(tmp_path)
    before = run_pipeline(demo_pipeline(), data_dir)
    append_csv(data_dir / "orders.csv", ["104", "3", "cancelled"])
    append_csv(data_dir / "order_items.csv", ["104", "monitor", "2", "9999"])
    after = run_pipeline(demo_pipeline(), data_dir)
    assert before.passed and after.passed
    assert after.result == before.result


def test_missing_paid_filter_is_detected() -> None:
    report = run_pipeline(demo_pipeline(include_paid_filter=False), EXAMPLES)
    assert not report.passed
    assert any(check.id == "paid_revenue" and check.status == "violation"
               for check in report.checks)
    assert any(check.id == "cancelled_order_invariance" and check.status == "violation"
               for check in report.checks)
    assert {row["customer_id"] for row in report.result} == {1, 2}


def test_wrong_csv_schema_is_rejected(tmp_path: Path) -> None:
    data_dir = fixture_copy(tmp_path)
    (data_dir / "orders.csv").write_text(
        "order_id,customer_id\n101,1\n", encoding="utf-8",
    )
    report = run_pipeline(demo_pipeline(), data_dir)
    assert not report.passed
    assert any(check.id == "input_orders" and check.status == "violation"
               for check in report.checks)


def test_local_unique_key_contract_fails(tmp_path: Path) -> None:
    data_dir = fixture_copy(tmp_path)
    append_csv(data_dir / "orders.csv", ["101", "9", "paid"])
    report = run_pipeline(demo_pipeline(), data_dir)
    assert not report.passed
    assert any(check.id == "orders_key" and check.status == "violation"
               for check in report.checks)


def test_unconfirmed_contract_cannot_authorize_result() -> None:
    pipeline = demo_pipeline()
    index = next(i for i, contract in enumerate(pipeline.contracts)
                 if contract.id == "paid_revenue")
    contract = pipeline.contracts[index]
    pipeline.contracts[index] = contract.model_copy(update={
        "provenance": ContractProvenance(origin="llm", evidence="proposal only", status="proposed"),
    })
    report = run_pipeline(pipeline, EXAMPLES)
    assert not report.passed
    assert any(check.id == "paid_revenue" and check.status == "not_executed"
               for check in report.checks)
