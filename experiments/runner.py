"""Seeded scenario generation, shared evidence, scoring, and stable exports."""

from __future__ import annotations

import csv
import hashlib
import json
import random
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.verification_engine import VerificationEngine

from .baselines import METHODS, prediction, selected_checks
from .metamorphic import operation_probes
from .metrics import confusion
from .mutations import FAULTS, inject
from .templates import DOMAINS, FAMILY_SPLITS, Scenario, generated_rows, independent_result, template
from .stock_cases import STOCK_DOMAIN, make_stock_scenarios
from .stock_probes import stock_operation_probes
from .b4 import run_b4


GENERATOR_VERSION = "1"


def make_scenarios(seed: int, replicates: int = 1, *, include_stock: bool = False) -> list[Scenario]:
    if replicates < 1:
        raise ValueError("replicates must be positive")
    rng = random.Random(seed)
    combinations = [(family, domain, replicate)
                    for family in FAMILY_SPLITS
                    for domain in DOMAINS
                    for replicate in range(1, replicates + 1)]
    faults = [FAULTS[index % len(FAULTS)] for index in range(len(combinations))]
    rng.shuffle(faults)
    scenarios: list[Scenario] = []
    for (family, domain, replicate), fault in zip(combinations, faults):
        correct = template(domain, family)
        rows = generated_rows(domain, rng)
        result = independent_result(domain, rows)
        prefix = f"{domain.name}_{family}_r{replicate:03d}"
        scenarios.append(Scenario(
            id=f"{prefix}_clean", domain=domain.name, family=family,
            split=FAMILY_SPLITS[family], specification=correct,
            source_rows=rows, fault_type=None, origin_task=None,
            expected_violation=None, correct_result=result,
        ))
        scenarios.append(Scenario(
            id=f"{prefix}_{fault.name}", domain=domain.name, family=family,
            split=FAMILY_SPLITS[family], specification=inject(correct, domain, fault),
            source_rows=rows, fault_type=fault.name, origin_task=fault.origin_task,
            expected_violation=fault.expected_violation, correct_result=result,
        ))
    if include_stock:
        scenarios.extend(make_stock_scenarios(seed, replicates))
    return scenarios


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def scenario_manifest(scenario: Scenario) -> dict[str, Any]:
    return {
        "id": scenario.id, "domain": scenario.domain, "family": scenario.family,
        "split": scenario.split, "faulty": scenario.faulty,
        "fault_type": scenario.fault_type, "origin_task": scenario.origin_task,
        "expected_violation": scenario.expected_violation,
        "correct_result": _jsonable(scenario.correct_result),
        "specification": scenario.specification.model_dump(mode="json"),
        "source_rows": _jsonable(scenario.source_rows),
    }


def scenario_fingerprint(scenarios: list[Scenario]) -> str:
    payload = json.dumps([scenario_manifest(item) for item in scenarios],
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_data(scenario: Scenario, directory: Path) -> None:
    for source in scenario.specification.sources:
        fields = [column.name for column in source.input_schema.columns]
        with (directory / source.file).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(scenario.source_rows[source.id])


def run_experiment(seed: int, replicates: int = 1,
                   timeout_seconds: float = 10.0,
                   *, include_stock: bool = False, include_b4: bool = False,
                   _scenarios: list[Scenario] | None = None) -> dict[str, Any]:
    scenarios = (make_scenarios(seed, replicates, include_stock=include_stock)
                 if _scenarios is None else _scenarios)
    domains = {domain.name: domain for domain in DOMAINS}
    cases: list[dict[str, Any]] = []
    scores: list[dict[str, Any]] = []
    methods = (*METHODS, "B4") if include_b4 else METHODS
    engine = VerificationEngine()
    for scenario in scenarios:
        with tempfile.TemporaryDirectory(prefix="pipeverify_case_") as directory:
            data_dir = Path(directory)
            _write_data(scenario, data_dir)
            started = time.perf_counter()
            report = engine.verify(scenario.specification, data_dir, timeout_seconds)
            b3_time_ms = (time.perf_counter() - started) * 1000
            probes = (stock_operation_probes(scenario, report, timeout_seconds)
                      if scenario.domain == STOCK_DOMAIN else
                      operation_probes(scenario, domains[scenario.domain], report,
                                       timeout_seconds))
            b4 = None
            b4_time_ms = None
            if include_b4:
                started = time.perf_counter()
                b4 = run_b4(scenario.specification, data_dir,
                            timeout_seconds=timeout_seconds)
                b4_time_ms = (time.perf_counter() - started) * 1000
        case = scenario_manifest(scenario)
        case["observed_result"] = report.model_dump(mode="json")["result"]
        if any(check.id == "execution" and check.status == "passed" for check in report.checks):
            if scenario.faulty == (case["observed_result"] == case["correct_result"]):
                raise AssertionError(f"mutation label is not observable: {scenario.id}")
        case["verification_report"] = report.model_dump(mode="json")
        case["operation_probes"] = [check.model_dump(mode="json") for check in probes]
        if b4 is not None:
            case["b4"] = b4.model_dump(mode="json")
        cases.append(case)
        for method in methods:
            # Detection is measured on the original DAG. A successful repair
            # must not retroactively turn a detected fault into a false negative.
            checks = selected_checks("B3" if method == "B4" else method, report, probes)
            predicted = prediction(checks)
            scores.append({
                "case_id": scenario.id, "split": scenario.split,
                "domain": scenario.domain, "family": scenario.family,
                "faulty": scenario.faulty, "fault_type": scenario.fault_type,
                "origin_task": scenario.origin_task,
                "expected_violation": scenario.expected_violation,
                "correct_result": case["correct_result"],
                "observed_result": case["observed_result"],
                "method": method, "prediction": predicted,
                "violation_ids": [check.id for check in checks if check.status == "violation"],
                "unresolved_ids": [check.id for check in checks if check.status in
                                   {"not_applicable", "not_executed", "infrastructure_error"}],
                "time_ms": b4_time_ms if method == "B4" else b3_time_ms if method == "B3" and include_b4 else None,
                "repair_outcome": b4.repair_outcome if method == "B4" and b4 else None,
                "repair_attempts": len(b4.versions) - 1 if method == "B4" and b4 else 0,
                "post_repair_status": (b4.attempts[-1].report.status if b4 and b4.attempts
                                       and b4.attempts[-1].report else None)
                                      if method == "B4" else None,
                "diagnostic_calls": b4.provider_stats.requests if method == "B4" and b4 else 0,
                "llm_calls": 0,  # B4 uses the deterministic policy provider in this benchmark.
                "input_tokens": b4.provider_stats.prompt_tokens if method == "B4" and b4 else 0,
                "output_tokens": b4.provider_stats.completion_tokens if method == "B4" and b4 else 0,
                "cost_usd": (str(b4.provider_stats.cost_usd) if b4.provider_stats.cost_usd is not None
                             else None) if method == "B4" and b4 else "0",
            })
    metrics = []
    for split in ("development", "validation", "holdout", "all"):
        for method in methods:
            subset = [row for row in scores if row["method"] == method
                      and (split == "all" or row["split"] == split)]
            repairable = [row for row in subset if row["faulty"]]
            durations = [row["time_ms"] for row in subset if row["time_ms"] is not None]
            metrics.append({
                "split": split, "method": method, "cases": len(subset),
                **confusion(subset),
                "repair_successes": sum(row["repair_outcome"] == "success" for row in repairable),
                "repair_cases": len(repairable) if method == "B4" else 0,
                "mean_time_ms": sum(durations) / len(durations) if durations else None,
                "llm_calls": sum(row["llm_calls"] for row in subset),
                "diagnostic_calls": sum(row["diagnostic_calls"] for row in subset),
                "input_tokens": sum(row["input_tokens"] for row in subset),
                "output_tokens": sum(row["output_tokens"] for row in subset),
                "cost_usd": str(sum((Decimal(row["cost_usd"] or "0")
                                     for row in subset), Decimal("0"))),
            })
    return {
        "generator_version": GENERATOR_VERSION,
        "seed": seed, "replicates": replicates,
        "include_stock": any(case.domain == STOCK_DOMAIN for case in scenarios),
        "include_b4": include_b4,
        "scenario_sha256": scenario_fingerprint(scenarios),
        "methods": list(methods), "cases": cases, "scores": scores, "metrics": metrics,
    }


def save_experiment(result: dict[str, Any], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "results.json").write_text(
        json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    for filename, rows, fields in (
        ("cases.csv", result["scores"],
         ["case_id", "split", "domain", "family", "faulty", "fault_type", "method",
          "prediction", "origin_task", "expected_violation", "correct_result",
          "observed_result", "violation_ids", "unresolved_ids", "time_ms",
          "repair_outcome", "repair_attempts", "post_repair_status", "diagnostic_calls", "llm_calls",
          "input_tokens", "output_tokens", "cost_usd"]),
        ("metrics.csv", result["metrics"],
         ["split", "method", "cases", "tp", "fp", "fn", "tn", "unresolved", "coverage",
          "precision", "recall", "f1", "fpr", "repair_successes", "repair_cases",
          "mean_time_ms", "diagnostic_calls", "llm_calls", "input_tokens", "output_tokens", "cost_usd"]),
    ):
        with (output_dir / filename).open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: json.dumps(row[key], ensure_ascii=False)
                                 if isinstance(row[key], (list, dict)) else row[key] for key in fields})
