"""B4 diagnoses and repairs only through confirmed typed contracts."""

from __future__ import annotations

from pathlib import Path
import json

import pytest

from agents.repair_cycle import BoundedRepairCycle
from agents.provider import ProviderConfig, ScriptedMockProvider
from backend.models import PipelineSpec
from backend.demo import demo_pipeline
from backend.stock_demo import STOCK_FAULTS, stock_pipeline
from experiments.b4 import DiagnosticPolicyProvider, benchmark_confirmation, run_b4
from experiments.runner import run_experiment
from experiments.stock_cases import make_stock_scenarios


ROOT = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.parametrize("fault,check_id", [
    ("wrong_grouping", "stock_balance:group_keys"),
    ("wrong_join", "stock_balance:join_keys"),
    ("wrong_sign", "stock_balance:sign"),
    ("missing_category", "stock_balance:categories"),
])
def test_stock_fault_is_repaired_and_regression_checked(fault: str, check_id: str) -> None:
    assert fault in STOCK_FAULTS
    original = stock_pipeline(fault)
    result = run_b4(original, ROOT / "stock")
    assert result.status == "completed"
    assert result.repair_outcome == "success"
    assert len(result.versions) == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].report is not None
    assert result.attempts[1].report is not None
    assert result.attempts[0].report.status == "violation"
    assert result.attempts[1].report.passed
    assert check_id in [item.check_id for item in result.attempts[0].counterexamples]
    assert "stock_balance" in result.attempts[0].violated_contract_ids
    # The complete report, including unchanged checks, is rerun after the patch.
    assert {check.id for check in result.attempts[0].report.checks} <= {
        check.id for check in result.attempts[1].report.checks}
    assert result.versions[0].specification == original
    assert result.versions[1].specification.contracts == original.contracts
    assert result.versions[1].specification.requirements == original.requirements
    assert result.versions[1].specification.target == original.target


def test_missing_paid_filter_repaired_with_independent_result() -> None:
    original = demo_pipeline(include_paid_filter=False)
    result = run_b4(original, ROOT)
    assert result.status == "completed" and result.repair_outcome == "success"
    assert "paid_revenue:paid_filter" in [
        item.check_id for item in result.attempts[0].counterexamples]
    assert result.attempts[-1].report is not None
    assert result.attempts[-1].report.passed
    assert result.attempts[-1].report.result == [{"customer_id": 1, "revenue": 55000.0}]


def test_limit_zero_does_not_claim_failed_pipeline_is_correct() -> None:
    original = stock_pipeline("wrong_sign")
    result = run_b4(original, ROOT / "stock", max_repair_attempts=0)
    assert result.status == "repair_limit_exceeded"
    assert result.repair_outcome == "unrepairable"
    assert len(result.versions) == len(result.attempts) == 1
    assert result.attempts[0].report is not None
    assert not result.attempts[0].report.passed
    with pytest.raises(ValueError, match="zero to three"):
        BoundedRepairCycle(DiagnosticPolicyProvider(), ProviderConfig(provider="mock", model="test"),
                           max_repair_attempts=4)


def test_one_patch_leaves_second_fault_as_partial() -> None:
    joined = stock_pipeline("wrong_join").model_dump(mode="json")
    reversed_sign = stock_pipeline("wrong_sign").model_dump(mode="json")
    calculation = next(op for op in reversed_sign["operations"]
                       if op["id"] == "calculate_balance")
    index = next(index for index, op in enumerate(joined["operations"])
                 if op["id"] == "calculate_balance")
    joined["operations"][index] = calculation
    combined = PipelineSpec.model_validate(joined)
    result = run_b4(combined, ROOT / "stock", max_repair_attempts=1)
    assert result.status == "repair_limit_exceeded"
    assert result.repair_outcome == "partial"
    assert len(result.versions) == 2
    assert result.attempts[-1].report is not None
    assert not result.attempts[-1].report.passed
    assert result.versions[0].specification.contracts == result.versions[1].specification.contracts


def test_ambiguous_repair_requests_clarification_without_modification() -> None:
    original = stock_pipeline("wrong_sign")
    response = json.dumps({
        "based_on_check_id": "stock_balance:sign",
        "requirement_ids": ["stock_formula"],
        "explanation": "The safe edit is unclear",
        "clarifications": [{"id": "confirm_sign", "question": "Confirm the stock formula?",
                            "reason": "The diagnosis cannot justify a patch"}],
    })
    cycle = BoundedRepairCycle(
        ScriptedMockProvider({"verifier": [response]}),
        ProviderConfig(provider="mock", model="test"),
    )
    result = cycle.run(original, benchmark_confirmation(original), ROOT / "stock")
    assert result.status == "needs_clarification"
    assert result.repair_outcome == "needs_clarification"
    assert len(result.versions) == 1
    assert result.attempts[0].repair is not None
    assert result.attempts[0].report is not None
    assert not result.attempts[0].report.passed


def test_b3_b4_use_same_cases_and_report_repair_separately() -> None:
    scenarios = make_stock_scenarios(42, families=("core",))
    result = run_experiment(42, include_b4=True, _scenarios=scenarios)
    b3 = {row["case_id"]: row for row in result["scores"] if row["method"] == "B3"}
    b4 = {row["case_id"]: row for row in result["scores"] if row["method"] == "B4"}
    assert set(b3) == set(b4) == {item.id for item in scenarios}
    assert all(b3[key]["prediction"] == b4[key]["prediction"] for key in b3)
    assert all(row["repair_outcome"] == "success" for row in b4.values() if row["faulty"])
    assert all(row["post_repair_status"] == "passed" for row in b4.values())
    assert all(row["llm_calls"] == row["input_tokens"] == row["output_tokens"] == 0
               for row in b4.values())
    assert all(row["time_ms"] >= 0 for row in b4.values())
    assert all(case["b4"]["versions"] for case in result["cases"])
