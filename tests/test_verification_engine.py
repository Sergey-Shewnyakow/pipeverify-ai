"""Fault-injection tests use source-derived expectations, not compiler output."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

from backend.demo import demo_pipeline
from backend.executor import ExecutionError, TableSnapshot
from backend.models import (
    Cast, Column, ContractProvenance, LocalContract, PipelineSpec, Read,
    Requirement, Schema, Source, Target,
)
from backend.verification import VerificationReport
from backend.verification_engine import VerificationEngine


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def check(report: VerificationReport, check_id: str):
    return next(item for item in report.checks if item.id == check_id)


def mutated_demo(change) -> PipelineSpec:
    document = demo_pipeline().model_dump(mode="json")
    change(document)
    document["dependencies"] = []
    return PipelineSpec.model_validate(document)


def node(document: dict, node_id: str) -> dict:
    return next(item for item in document["operations"] if item["id"] == node_id)


@pytest.fixture(scope="module")
def good_report() -> VerificationReport:
    return VerificationEngine().verify(demo_pipeline(), EXAMPLES)


@pytest.mark.parametrize("claim_coverage", [False, True])
def test_unchecked_revenue_threshold_blocks_success(claim_coverage: bool) -> None:
    def add_threshold(document: dict) -> None:
        document["requirements"].append({
            "id": "min_revenue", "text": "Keep customers with revenue over 100000",
        })
        if claim_coverage:
            for contract in document["contracts"]:
                contract["requirement_ids"].append("min_revenue")

    report = VerificationEngine().verify(mutated_demo(add_threshold), EXAMPLES)
    assert report.result == [{"customer_id": 1, "revenue": Decimal("55000.00")}]
    assert report.status == "not_executed"
    coverage = check(report, "verification_coverage")
    assert coverage.requirement_ids == ["min_revenue"]
    assert coverage.observed["min_revenue"]["check_ids"] == []
    assert coverage.observed["line_price"]["check_ids"] == ["paid_revenue:line_amount"]


def test_changed_rule_cannot_reuse_coverage_by_id() -> None:
    def change_rule(document: dict) -> None:
        document["requirements"][0]["text"] = "Use only cancelled orders"

    report = VerificationEngine().verify(mutated_demo(change_rule), EXAMPLES)
    assert check(report, "paid_revenue").status == "passed"
    assert report.status == "not_executed"
    assert check(report, "verification_coverage").requirement_ids == ["paid_only"]


def test_optional_proposal_does_not_override_confirmed_evidence() -> None:
    def propose(document: dict) -> None:
        document["contracts"][0]["provenance"]["status"] = "proposed"

    report = VerificationEngine().verify(mutated_demo(propose), EXAMPLES)
    assert check(report, "orders_key").status == "not_executed"
    assert report.passed


def test_inapplicable_oracle_cannot_supply_coverage() -> None:
    spec = demo_pipeline(include_reference_row_count_contract=False)
    document = spec.model_dump(mode="json")
    oracle = next(c for c in document["contracts"] if c["id"] == "paid_revenue")
    document["contracts"] = [oracle]
    oracle["preconditions"] = [{"kind": "non_empty", "node_id": "orders"}]
    report = VerificationEngine().verify(document, EXAMPLES, source_rows={"orders": []})
    coverage = check(report, "verification_coverage")
    assert report.status == coverage.status == "not_applicable"
    assert coverage.observed["paid_only"]["status"] == "not_applicable"
    assert coverage.observed["paid_only"]["reason"] == "precondition not met"


def test_reference_checks_and_machine_readable_report(good_report: VerificationReport) -> None:
    assert good_report.passed
    assert good_report.result == [{"customer_id": 1, "revenue": Decimal("55000.00")}]
    assert check(good_report, "joined_item_count").status == "passed"
    assert check(good_report, "paid_revenue:paid_item_rows").status == "passed"
    assert check(good_report, "paid_revenue:aggregate_flow").status == "passed"
    assert check(good_report, "grain_customer_revenue").status == "passed"
    restored = VerificationReport.model_validate_json(good_report.model_dump_json())
    assert restored.model_dump(mode="json") == good_report.model_dump(mode="json")


def test_missing_filter_positive_and_negative(good_report: VerificationReport) -> None:
    assert check(good_report, "paid_revenue:paid_filter").status == "passed"
    report = VerificationEngine().verify(demo_pipeline(include_paid_filter=False), EXAMPLES)
    assert report.status == "violation"
    broken = check(report, "paid_revenue:paid_filter")
    assert broken.status == "violation"
    assert broken.contract_id == "paid_revenue"
    assert "joined_items" in broken.task_ids
    assert check(report, "paid_revenue").status == "violation"


def test_wrong_join_positive_and_negative(good_report: VerificationReport) -> None:
    assert check(good_report, "paid_revenue:join_keys").status == "passed"
    spec = mutated_demo(lambda doc: node(doc, "joined_items").update(left_on="customer_id"))
    report = VerificationEngine().verify(spec, EXAMPLES)
    assert check(report, "paid_revenue:join_keys").status == "violation"
    assert check(report, "paid_revenue:join_keys").task_ids == ["joined_items"]


def test_row_multiplication_positive_and_negative(good_report: VerificationReport) -> None:
    assert check(good_report, "paid_revenue:paid_item_rows").status == "passed"

    def multiply(doc: dict) -> None:
        joined = node(doc, "joined_items")
        duplicate_join = deepcopy(joined)
        duplicate_join.update(id="duplicate_join", inputs=["joined_items", "read_items"])
        doc["operations"].insert(-2, duplicate_join)
        node(doc, "priced_items")["inputs"] = ["duplicate_join"]

    report = VerificationEngine().verify(mutated_demo(multiply), EXAMPLES)
    broken = check(report, "paid_revenue:paid_item_rows")
    assert broken.status == "violation"
    assert "multiplied" in broken.detail
    assert "duplicate_join" in broken.task_ids


def test_wrong_aggregation_positive_and_negative(good_report: VerificationReport) -> None:
    assert check(good_report, "paid_revenue:aggregate_flow").status == "passed"
    spec = mutated_demo(lambda doc: node(doc, "customer_revenue")["aggregates"][0].update(
        column="unit_price"))
    report = VerificationEngine().verify(spec, EXAMPLES)
    broken = check(report, "paid_revenue:aggregate_flow")
    assert broken.status == "violation"
    assert set(broken.task_ids) == {"priced_items", "customer_revenue"}


def simple_read_spec(schema: Schema, *, with_non_null: bool = False) -> PipelineSpec:
    provenance = ContractProvenance(origin="user", evidence="test requirement", status="confirmed")
    return PipelineSpec(
        format_version="1.0", id="simple_read", sources=[Source(
            id="input", file="input.csv", input_schema=schema)],
        operations=[Read(id="read_input", inputs=["input"], output_schema=schema)],
        target=Target(id="output", operation_id="read_input", output_schema=schema),
        requirements=[Requirement(id="rule", text="Preserve input grain")],
        contracts=([LocalContract(id="required_value", target="read_input",
                                  related_nodes=["read_input"], requirement_ids=["rule"],
                                  provenance=provenance, rule="non_null", column="value")]
                   if with_non_null else []),
    )


def test_final_grain_positive_and_negative(tmp_path: Path) -> None:
    schema = Schema(columns=[Column(name="id", type="integer"),
                             Column(name="value", type="integer")], grain=["id"])
    spec = simple_read_spec(schema)
    path = tmp_path / "input.csv"
    path.write_text("id,value\n1,10\n2,20\n", encoding="utf-8")
    good = VerificationEngine().verify(spec, tmp_path)
    assert check(good, "grain_read_input").status == "passed"
    path.write_text("id,value\n1,10\n1,20\n", encoding="utf-8")
    bad = VerificationEngine().verify(spec, tmp_path)
    assert check(bad, "grain_read_input").status == "violation"
    assert check(bad, "grain_input").status == "violation"


def test_null_handling_positive_and_negative(tmp_path: Path) -> None:
    raw = Schema(columns=[Column(name="id", type="integer"),
                          Column(name="raw", type="text")], grain=["id"])
    converted = Schema(columns=raw.columns + [Column(name="value", type="integer", nullable=True)],
                       grain=["id"])
    provenance = ContractProvenance(origin="user", evidence="parsed value is required",
                                    status="confirmed")
    spec = PipelineSpec(
        format_version="1.0", id="null_cast", sources=[Source(
            id="input", file="input.csv", input_schema=raw)],
        operations=[Read(id="read_input", inputs=["input"], output_schema=raw),
                    Cast(id="cast_value", inputs=["read_input"], output_schema=converted,
                         column="raw", name="value", to_type="integer", on_error="null")],
        target=Target(id="output", operation_id="cast_value", output_schema=converted),
        requirements=[Requirement(id="parsed", text="Parsed values must be present")],
        contracts=[LocalContract(id="parsed_value", target="cast_value",
                                 related_nodes=["cast_value"], requirement_ids=["parsed"],
                                 provenance=provenance, rule="non_null", column="value")],
    )
    path = tmp_path / "input.csv"
    path.write_text("id,raw\n1,5\n", encoding="utf-8")
    assert check(VerificationEngine().verify(spec, tmp_path), "parsed_value").status == "passed"
    path.write_text("id,raw\n1,bad\n", encoding="utf-8")
    report = VerificationEngine().verify(spec, tmp_path)
    assert check(report, "parsed_value").status == "violation"
    assert check(report, "schema_cast_value").status == "passed"


def test_record_loss_positive_and_negative(good_report: VerificationReport) -> None:
    assert check(good_report, "paid_revenue:paid_item_rows").status == "passed"

    def drop_item(doc: dict) -> None:
        filtered = {
            "id": "drop_item", "kind": "filter", "inputs": ["joined_items"],
            "output_schema": deepcopy(node(doc, "joined_items")["output_schema"]),
            "requirement_ids": ["paid_only"], "column": "quantity", "equals": 1,
        }
        doc["operations"].insert(-2, filtered)
        node(doc, "priced_items")["inputs"] = ["drop_item"]

    report = VerificationEngine().verify(mutated_demo(drop_item), EXAMPLES)
    broken = check(report, "paid_revenue:paid_item_rows")
    assert broken.status == "violation"
    assert "lost" in broken.detail


def test_row_count_contract_positive_and_negative(tmp_path: Path) -> None:
    schema = Schema(columns=[Column(name="id", type="integer")], grain=["id"])
    spec = simple_read_spec(schema)
    doc = spec.model_dump(mode="json")
    doc["contracts"] = [LocalContract(
        id="two_rows", target="read_input", related_nodes=["read_input"],
        requirement_ids=["rule"], provenance=ContractProvenance(
            origin="dataset", evidence="fixture contains exactly two records", status="confirmed"),
        rule="row_count", min_rows=2, max_rows=2,
    ).model_dump(mode="json")]
    spec = PipelineSpec.model_validate(doc)
    path = tmp_path / "input.csv"
    path.write_text("id\n1\n2\n", encoding="utf-8")
    assert check(VerificationEngine().verify(spec, tmp_path), "two_rows").status == "passed"
    path.write_text("id\n1\n", encoding="utf-8")
    report = VerificationEngine().verify(spec, tmp_path)
    assert check(report, "two_rows").status == "violation"


def test_input_and_output_schema_checks(tmp_path: Path, monkeypatch) -> None:
    schema = Schema(columns=[Column(name="id", type="integer")])
    spec = simple_read_spec(schema)
    path = tmp_path / "input.csv"
    path.write_text("id\n1\n", encoding="utf-8")
    assert check(VerificationEngine().verify(spec, tmp_path), "schema_read_input").status == "passed"
    from backend import verification_engine as module
    original = module.execute_pipeline_detailed

    def corrupt(*args, **kwargs):
        result, stages = original(*args, **kwargs)
        damaged = TableSnapshot(columns=("wrong",), types=result.types, rows=result.rows)
        stages["read_input"] = damaged
        return damaged, stages

    monkeypatch.setattr(module, "execute_pipeline_detailed", corrupt)
    report = VerificationEngine().verify(spec, tmp_path)
    assert check(report, "schema_read_input").status == "violation"
    path.write_text("wrong\n1\n", encoding="utf-8")
    assert check(VerificationEngine().verify(spec, tmp_path), "input_input").status == "violation"


def test_static_invalid_spec_and_five_statuses(tmp_path: Path, monkeypatch) -> None:
    engine = VerificationEngine()
    bad = demo_pipeline().model_dump(mode="json")
    bad["operations"][0]["inputs"] = ["missing"]
    assert check(engine.verify(bad, EXAMPLES), "static_spec").status == "violation"
    assert check(engine.verify(demo_pipeline(), EXAMPLES), "paid_revenue").status == "passed"
    empty = tmp_path / "input.csv"
    empty.write_text("id\n", encoding="utf-8")
    spec = simple_read_spec(Schema(columns=[Column(name="id", type="integer")]))
    doc = spec.model_dump(mode="json")
    doc["contracts"] = [LocalContract(
        id="only_when_rows", target="read_input", related_nodes=["read_input"],
        requirement_ids=["rule"], rule="row_count", min_rows=1,
        provenance=ContractProvenance(origin="user", evidence="test", status="confirmed"),
        preconditions=[{"kind": "non_empty", "node_id": "input"}],
    ).model_dump(mode="json")]
    spec = PipelineSpec.model_validate(doc)
    assert check(engine.verify(spec, tmp_path), "only_when_rows").status == "not_applicable"
    doc["contracts"][0]["provenance"]["status"] = "proposed"
    spec = PipelineSpec.model_validate(doc)
    assert check(engine.verify(spec, tmp_path), "only_when_rows").status == "not_executed"

    from backend import verification_engine as module
    monkeypatch.setattr(module, "execute_pipeline_detailed",
                        lambda *args, **kwargs: (_ for _ in ()).throw(ExecutionError("probe failure")))
    report = engine.verify(demo_pipeline(), EXAMPLES)
    assert report.status == "infrastructure_error"
    assert check(report, "execution").status == "infrastructure_error"
    assert check(report, "paid_revenue").status == "not_executed"
