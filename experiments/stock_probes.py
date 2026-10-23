"""B2 probes individual stock filters and aggregations without a cross-stage oracle."""

from __future__ import annotations

from copy import deepcopy

from backend.compiler import compile_pipeline
from backend.executor import ExecutionError, execute_pipeline_detailed
from backend.models import Filter, Group
from backend.verification import VerificationCheck, VerificationReport

from .templates import Scenario


def stock_operation_probes(scenario: Scenario, baseline: VerificationReport,
                           timeout_seconds: float) -> list[VerificationCheck]:
    spec = scenario.specification
    if not any(check.id == "execution" and check.status == "passed" for check in baseline.checks):
        return [VerificationCheck(id="stock_probes", kind="operation_metamorphic",
                                  status="not_executed", detail="baseline unavailable")]
    rows = scenario.source_rows
    filters = [op for op in spec.operations if isinstance(op, Filter)]
    groups = [op for op in spec.operations if isinstance(op, Group)]
    ids = [op.id for op in filters + groups]
    stage_sql = {name: compile_pipeline(spec, name) for name in ids}
    sql = compile_pipeline(spec)
    checks = []
    try:
        _, before = execute_pipeline_detailed(spec, rows, sql, stage_sql, timeout_seconds)
        for op in filters:
            changed = deepcopy(rows)
            opposite = "shipment" if op.equals == "receipt" else "receipt"
            changed["stock_movements"].append({
                "movement_id": max(item["movement_id"] for item in rows["stock_movements"]) + 1,
                "product_id": rows["products"][0]["product_id"],
                "movement_type": opposite, "quantity": 1,
            })
            _, after = execute_pipeline_detailed(
                spec, changed, sql, {op.id: stage_sql[op.id]}, timeout_seconds)
            same = len(before[op.id].rows) == len(after[op.id].rows)
            checks.append(VerificationCheck(
                id=f"stock_filter_{op.id}", kind="operation_metamorphic",
                status="passed" if same else "violation",
                detail="opposite movement type leaves declared filter unchanged",
                task_ids=[op.id], expected=len(before[op.id].rows),
                observed=len(after[op.id].rows),
            ))
        candidate = next((item for item in rows["stock_movements"]
                          if item["movement_type"] == "receipt" and item["quantity"] > 1), None)
        if candidate:
            changed = deepcopy(rows)
            row = next(item for item in changed["stock_movements"]
                       if item["movement_id"] == candidate["movement_id"])
            row["quantity"] -= 1
            new_row = row.copy()
            new_row["movement_id"] = max(item["movement_id"] for item in changed["stock_movements"]) + 1
            new_row["quantity"] = 1
            changed["stock_movements"].append(new_row)
            _, after = execute_pipeline_detailed(
                spec, changed, sql, {op.id: stage_sql[op.id] for op in groups}, timeout_seconds)
            for op in groups:
                normalize = lambda snapshot: sorted(
                    [tuple(sorted(row.items())) for row in snapshot.rows], key=str)
                same = normalize(before[op.id]) == normalize(after[op.id])
                checks.append(VerificationCheck(
                    id=f"stock_aggregate_{op.id}", kind="operation_metamorphic",
                    status="passed" if same else "violation",
                    detail="splitting a receipt preserves aggregate by product",
                    task_ids=[op.id], expected=before[op.id].rows,
                    observed=after[op.id].rows,
                ))
    except (ExecutionError, OSError, KeyError, StopIteration) as error:
        checks.append(VerificationCheck(id="stock_probes", kind="operation_metamorphic",
                                        status="infrastructure_error", detail=str(error),
                                        task_ids=ids))
    return checks
