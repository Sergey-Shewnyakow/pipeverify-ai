"""Reproducibility, independent labels, method isolation, and metric accounting."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from backend.models import PipelineSpec
from backend.verification import VerificationCheck, VerificationReport
from experiments.baselines import METHODS, prediction, selected_checks
from experiments.metrics import confusion
from experiments.runner import (
    make_scenarios, run_experiment, save_experiment, scenario_fingerprint,
)
from experiments.templates import FAMILY_SPLITS
from experiments.stock_cases import make_stock_scenarios


def test_seeded_corpus_and_family_splits() -> None:
    first = make_scenarios(42)
    again = make_scenarios(42)
    changed = make_scenarios(43)
    assert scenario_fingerprint(first) == scenario_fingerprint(again)
    assert scenario_fingerprint(first) != scenario_fingerprint(changed)
    assert len(first) == 18
    assert {case.domain for case in first} == {"shop", "logistics", "warehouse"}
    assert {case.fault_type for case in first if case.faulty} == {
        "missing_filter", "wrong_join_key", "row_multiplication",
        "wrong_aggregation", "record_loss",
    }
    assert {case.split for case in first} == {"development", "validation", "holdout"}
    assert all(case.split == FAMILY_SPLITS[case.family] for case in first)
    for split in FAMILY_SPLITS.values():
        assert sum(case.split == split for case in first) == 6
        assert sum(case.split == split and case.faulty for case in first) == 3
    for case in first:
        assert PipelineSpec.from_json(case.specification.to_json()) == case.specification
        if case.faulty:
            assert case.origin_task and case.expected_violation and case.correct_result
    expanded = make_scenarios(42, replicates=2)
    assert len(expanded) == 36
    assert len({case.id for case in expanded}) == 36


def test_metric_denominators_and_unresolved_cases() -> None:
    rows = [
        {"faulty": True, "prediction": "fault"},
        {"faulty": False, "prediction": "fault"},
        {"faulty": True, "prediction": "clean"},
        {"faulty": False, "prediction": "clean"},
        {"faulty": True, "prediction": "unresolved"},
    ]
    metric = confusion(rows)
    assert (metric["tp"], metric["fp"], metric["fn"], metric["tn"],
            metric["unresolved"]) == (1, 1, 1, 1, 1)
    assert metric["coverage"] == 0.8
    assert metric["precision"] == metric["recall"] == metric["f1"] == metric["fpr"] == 0.5
    assert prediction([VerificationCheck(id="x", kind="execution", status="infrastructure_error",
                                         detail="timeout")]) == "unresolved"


def test_same_cases_for_methods_repeatable_scores_and_export(tmp_path: Path) -> None:
    scenarios = make_scenarios(42)[:2]
    first = run_experiment(42, _scenarios=scenarios)
    second = run_experiment(42, _scenarios=scenarios)
    assert first == second
    assert len(first["cases"]) == 2
    assert len(first["scores"]) == 2 * len(METHODS)
    for method in METHODS:
        assert {row["case_id"] for row in first["scores"] if row["method"] == method} == {
            case.id for case in scenarios}
    assert next(row for row in first["scores"] if row["method"] == "B3"
                and row["faulty"])["prediction"] == "fault"
    assert all(case["correct_result"] != case["observed_result"]
               for case in first["cases"] if case["faulty"])
    assert all(case["correct_result"] == case["observed_result"]
               for case in first["cases"] if not case["faulty"])

    save_experiment(first, tmp_path)
    assert json.loads((tmp_path / "results.json").read_text(encoding="utf-8")) == first
    with (tmp_path / "cases.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == len(first["scores"])
    assert {row["method"] for row in rows} == set(METHODS)
    with (tmp_path / "metrics.csv").open(encoding="utf-8", newline="") as handle:
        metrics = list(csv.DictReader(handle))
    assert len(metrics) == 4 * len(METHODS)

    report = VerificationReport.model_validate(first["cases"][1]["verification_report"])
    probes = [VerificationCheck.model_validate(check)
              for check in first["cases"][1]["operation_probes"]]
    assert all(check.kind not in {"cross_stage_contract", "cross_stage_diagnostic"}
               for check in selected_checks("B2", report, probes))
    assert all(check.kind != "operation_metamorphic"
               for check in selected_checks("B3", report, probes))


def test_stock_family_uses_same_cases_for_b0_b3_and_seeded_results() -> None:
    scenarios = make_stock_scenarios(42, families=("core",))
    assert scenario_fingerprint(scenarios) == scenario_fingerprint(make_stock_scenarios(42, families=("core",)))
    assert scenario_fingerprint(scenarios) != scenario_fingerprint(make_stock_scenarios(43, families=("core",)))
    assert len(scenarios) == 5
    result = run_experiment(42, _scenarios=scenarios)
    assert len(result["scores"]) == len(scenarios) * len(METHODS)
    assert {row["case_id"] for row in result["scores"] if row["method"] == "B0"} == {
        row["case_id"] for row in result["scores"] if row["method"] == "B3"}
    assert all(row["prediction"] == "fault" for row in result["scores"]
               if row["method"] == "B3" and row["faulty"])
    assert all(row["prediction"] == "clean" for row in result["scores"]
               if row["method"] == "B3" and not row["faulty"])
    assert any(row["prediction"] == "fault" for row in result["scores"]
               if row["method"] == "B2" and row["faulty"])
    assert all(row["correct_result"] != row["observed_result"] for row in result["cases"]
               if row["faulty"])
    combined = make_scenarios(42, include_stock=True)
    assert len(combined) == 33
    assert {case.domain for case in combined} == {"shop", "logistics", "warehouse", "stock_ledger"}
    assert {case.split for case in combined if case.domain == "stock_ledger"} == {
        "development", "validation", "holdout"}
