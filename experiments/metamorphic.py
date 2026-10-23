"""Operation-level metamorphic probes used only by experimental baseline B2."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from backend.compiler import compile_pipeline
from backend.executor import ExecutionError, execute_pipeline_detailed
from backend.models import Filter, Group
from backend.verification import VerificationCheck, VerificationReport

from .templates import Domain, Scenario


def operation_probes(scenario: Scenario, domain: Domain,
                     baseline: VerificationReport, timeout_seconds: float) -> list[VerificationCheck]:
    """A rejected input must not change a filter; splitting an item must not change SUM."""
    spec = scenario.specification
    if not any(check.id == "execution" and check.status == "passed"
               for check in baseline.checks):
        return [VerificationCheck(id="op_probes", kind="operation_metamorphic",
                                  status="not_executed", detail="baseline execution unavailable")]
    checks: list[VerificationCheck] = []
    filters = [operation for operation in spec.operations if isinstance(operation, Filter)]
    if filters:
        changed = deepcopy(scenario.source_rows)
        next_id = max(row[domain.key] for row in changed[domain.order_source]) + 1
        changed[domain.order_source].append({
            domain.key: next_id, domain.entity: 9999, domain.status: domain.rejected,
        })
        stage_sql = {operation.id: compile_pipeline(spec, operation.id) for operation in filters}
        try:
            _, stages = execute_pipeline_detailed(
                spec, changed, compile_pipeline(spec), stage_sql, timeout_seconds,
            )
            for operation in filters:
                before = baseline.stage_row_counts.get(operation.id)
                after = len(stages[operation.id].rows)
                checks.append(VerificationCheck(
                    id=f"op_filter_{operation.id}", kind="operation_metamorphic",
                    status="passed" if before == after else "violation",
                    detail="rejected input leaves filter row count unchanged",
                    task_ids=[operation.id], expected=before, observed=after,
                ))
        except (ExecutionError, OSError, KeyError) as error:
            checks.append(VerificationCheck(
                id="op_filter_probe", kind="operation_metamorphic",
                status="infrastructure_error", detail=str(error),
                task_ids=[operation.id for operation in filters],
            ))

    groups = [operation for operation in spec.operations if isinstance(operation, Group)]
    if groups:
        changed = deepcopy(scenario.source_rows)
        item = next(row for row in changed[domain.item_source] if row[domain.quantity] == 2)
        item[domain.quantity] = 1
        changed[domain.item_source].append(item.copy())
        try:
            result, stages = execute_pipeline_detailed(
                spec, changed, compile_pipeline(spec),
                {operation.id: compile_pipeline(spec, operation.id) for operation in groups},
                timeout_seconds,
            )
            for operation in groups:
                before: list[dict[str, Any]] | None = (
                    baseline.result if operation.id == spec.result else None
                )
                if before is None:
                    checks.append(VerificationCheck(
                        id=f"op_aggregate_{operation.id}", kind="operation_metamorphic",
                        status="not_executed", detail="baseline stage values unavailable",
                        task_ids=[operation.id],
                    ))
                    continue
                output = result.rows if operation.id == spec.result else stages[operation.id].rows
                normalize = lambda rows: sorted(rows, key=lambda row: tuple(str(value) for value in row.values()))
                checks.append(VerificationCheck(
                    id=f"op_aggregate_{operation.id}", kind="operation_metamorphic",
                    status="passed" if normalize(before) == normalize(output) else "violation",
                    detail="splitting a quantity-two item preserves aggregated value",
                    task_ids=[operation.id], expected=before, observed=output,
                ))
        except (ExecutionError, OSError, KeyError, StopIteration) as error:
            checks.append(VerificationCheck(
                id="op_aggregate_probe", kind="operation_metamorphic",
                status="infrastructure_error", detail=str(error),
                task_ids=[operation.id for operation in groups],
            ))
    return checks
