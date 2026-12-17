"""Deterministic verification over typed PipelineSpec and bounded DuckDB evidence."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .compiler import CompilationError, compile_pipeline
from .executor import ExecutionError, TableSnapshot, execute_pipeline_detailed
from .models import CrossStageContract, CustomerMetricRelation, LocalContract, PipelineSpec, Schema, StockRelation
from .customer_metrics import customer_metric_checks
from .requirement_coverage import contract_scope_digest, requirement_coverage
from .revenue_checks import cancelled_order_invariance, revenue_stage_checks
from .stock_checks import stock_balance_check, stock_metamorphic_check, stock_stage_checks
from .verification import (
    InputError,
    VerificationCheck,
    VerificationReport,
    cross_stage_check,
    local_check,
    read_source,
    validate_source_rows,
)


def _check(check_id: str, kind: str, status: str, detail: str,
           *, tasks: list[str] | None = None, expected: Any = None,
           observed: Any = None) -> VerificationCheck:
    return VerificationCheck(id=check_id, kind=kind, status=status, detail=detail,
                             task_ids=tasks or [], expected=expected, observed=observed)


def _grain_check(node_id: str, grain: list[str], rows: list[dict[str, Any]]) -> VerificationCheck:
    try:
        values = [tuple(row[key] for key in grain) for row in rows]
        duplicates = [key for key, count in Counter(values).items() if count > 1]
    except (KeyError, TypeError) as error:
        return _check(f"grain_{node_id}", "grain", "not_executed",
                      f"grain values unavailable: {error}", tasks=[node_id])
    return _check(f"grain_{node_id}", "grain", "violation" if duplicates else "passed",
                  "declared grain is not unique" if duplicates else "declared grain satisfied",
                  tasks=[node_id], expected={"unique_by": grain},
                  observed={"duplicates": duplicates})


def _type_matches(expected: str, actual: str) -> bool:
    actual = actual.upper()
    if expected == "integer":
        return actual in {"BIGINT", "INTEGER", "HUGEINT", "SMALLINT", "TINYINT"}
    if expected == "decimal":
        return actual.startswith("DECIMAL(")
    if expected == "date":
        return actual == "DATE"
    if expected == "datetime":
        return actual.startswith("TIMESTAMP")
    return actual in {"VARCHAR", "STRING"}


def _schema_check(node_id: str, schema: Schema, table: TableSnapshot) -> VerificationCheck:
    expected_names = tuple(column.name for column in schema.columns)
    errors = []
    if table.columns != expected_names:
        errors.append("column names or order differ")
    else:
        for column, actual_type in zip(schema.columns, table.types):
            if not _type_matches(column.type, actual_type):
                errors.append(f"{column.name}: expected {column.type}, got {actual_type}")
        for number, row in enumerate(table.rows, start=1):
            for column in schema.columns:
                value = row.get(column.name)
                if value is None:
                    if not column.nullable:
                        errors.append(f"row {number}: {column.name} is NULL")
                    continue
                valid = ((column.type == "integer" and type(value) is int)
                         or (column.type == "decimal" and isinstance(value, Decimal))
                         or (column.type == "text" and isinstance(value, str))
                         or (column.type == "date" and type(value) is date)
                         or (column.type == "datetime" and isinstance(value, datetime)))
                if not valid:
                    errors.append(f"row {number}: {column.name} has wrong value type")
                if len(errors) >= 5:
                    break
            if len(errors) >= 5:
                break
    return _check(f"schema_{node_id}", "output_schema",
                  "violation" if errors else "passed",
                  "; ".join(errors) if errors else "output schema and NULL values match declaration",
                  tasks=[node_id], expected=schema.model_dump(mode="json"),
                  observed={"columns": table.columns, "types": table.types,
                            "rows": len(table.rows), "errors": errors})


class VerificationEngine:
    """Runs static and dynamic checks without model calls or generated code."""

    revision = "generic-queries-v1"

    def verify(self, specification: PipelineSpec | dict | str | bytes,
               data_dir: Path, timeout_seconds: float = 10.0, *,
               source_rows: dict[str, list[dict[str, Any]]] | None = None) -> VerificationReport:
        try:
            if isinstance(specification, PipelineSpec):
                spec = PipelineSpec.from_json(specification.to_json())
            elif isinstance(specification, dict):
                spec = PipelineSpec.model_validate(specification)
            else:
                spec = PipelineSpec.from_json(specification)
        except ValidationError as error:
            raw_id = (specification.get("id") if isinstance(specification, dict)
                      else getattr(specification, "id", "unknown"))
            return VerificationReport.from_checks(
                pipeline_id=raw_id if isinstance(raw_id, str) else "unknown",
                format_version=None, result=[],
                checks=[_check("static_spec", "static", "violation",
                               f"invalid PipelineSpec: {error}")],
            )
        checks = [_check("static_spec", "static", "passed",
                         "DAG, dependencies, operations and declared schemas are valid",
                         tasks=[operation.id for operation in spec.operations])]
        sources: dict[str, list[dict[str, Any]]] = {}
        source_failure = False
        for source in spec.sources:
            try:
                if source_rows is not None and source.id in source_rows:
                    rows = validate_source_rows(source, source_rows[source.id])
                else:
                    rows = read_source(source, data_dir)
                sources[source.id] = rows
                origin = "CSV" if source.kind == "csv" else "external table"
                checks.append(_check(f"input_{source.id}", "input_schema", "passed",
                                     f"{origin} schema and values valid; {len(rows)} rows",
                                     tasks=[source.id]))
                if source.input_schema.grain:
                    checks.append(_grain_check(source.id, source.input_schema.grain, rows))
            except InputError as error:
                source_failure = True
                checks.append(_check(f"input_{source.id}", "input_schema", "violation",
                                     str(error), tasks=[source.id]))
            except (OSError, UnicodeError) as error:
                source_failure = True
                checks.append(_check(f"input_{source.id}", "input_schema",
                                     "infrastructure_error", str(error), tasks=[source.id]))
        if source_failure:
            checks.append(_check("execution", "execution", "not_executed",
                                 "input sources unavailable"))
            checks.extend(self._unrun_contracts(spec, "input sources unavailable"))
            return self._report(spec, [], checks)

        try:
            sql = compile_pipeline(spec)
            stage_sql = {operation.id: compile_pipeline(spec, operation.id)
                         for operation in spec.operations}
            checks.append(_check("compile", "static", "passed",
                                 "typed SQL compiled from validated operations"))
        except (CompilationError, ValidationError, ValueError) as error:
            checks.append(_check("compile", "static", "infrastructure_error",
                                 f"compiler failed on valid specification: {error}"))
            checks.extend(self._unrun_contracts(spec, "SQL compilation failed"))
            return self._report(spec, [], checks)
        try:
            result, stages = execute_pipeline_detailed(
                spec, sources, sql, stage_sql, timeout_seconds,
            )
            checks.append(_check("execution", "execution", "passed",
                                 f"DuckDB returned {len(result.rows)} result rows",
                                 tasks=[spec.result]))
        except (ExecutionError, OSError) as error:
            checks.append(_check("execution", "execution", "infrastructure_error",
                                 str(error), tasks=[spec.result]))
            checks.extend(self._unrun_contracts(spec, "execution failed"))
            return self._report(spec, [], checks, sql=sql)

        for operation in spec.operations:
            table = stages.get(operation.id)
            if table is None:
                checks.append(_check(f"schema_{operation.id}", "output_schema",
                                     "not_executed", "stage result missing",
                                     tasks=[operation.id]))
                continue
            checks.append(_schema_check(operation.id, operation.output_schema, table))
            if operation.output_schema.grain:
                checks.append(_grain_check(operation.id, operation.output_schema.grain,
                                           table.rows))
        stage_counts = {node_id: len(table.rows) for node_id, table in stages.items()}

        for contract in spec.contracts:
            target_rows = (sources[contract.target] if contract.target in sources
                           else stages[contract.target].rows if contract.target in stages
                           else None)
            if not contract.provenance.confirmed:
                checks.append(self._contract_status(contract, "not_executed",
                                                    "contract not confirmed"))
                continue
            approval = contract.provenance.approval
            if approval and approval.scope_digest != contract_scope_digest(spec, contract):
                checks.append(self._contract_status(contract, "not_executed",
                                                    "Reviewed requirements or contract changed; confirm a new revision"))
                continue
            if target_rows is None:
                checks.append(self._contract_status(contract, "not_executed",
                                                    "contract target was not materialized"))
                continue
            if not self._applicable(contract, sources, target_rows):
                checks.append(self._contract_status(contract, "not_applicable",
                                                    "precondition not met"))
                continue
            if isinstance(contract, LocalContract):
                checks.append(local_check(contract, target_rows))
            elif contract.scope == "cross_stage":
                if any(check.id == f"grain_{source.id}" and check.status == "violation"
                       for source in spec.sources for check in checks):
                    checks.append(self._contract_status(contract, "not_executed",
                                                        "source grain violation invalidates oracle"))
                else:
                    from .models import QueryRelation
                    if isinstance(contract.relation, QueryRelation):
                        from .query_semantics import query_result_check
                        checks.append(query_result_check(spec, contract, sources, target_rows))
                    elif isinstance(contract.relation, CustomerMetricRelation):
                        checks.extend(customer_metric_checks(spec, contract, sources, target_rows))
                    elif isinstance(contract.relation, StockRelation):
                        checks.append(stock_balance_check(contract, sources, target_rows))
                        checks.extend(stock_stage_checks(spec, contract, sources, stages))
                    else:
                        checks.append(cross_stage_check(contract, sources, target_rows, spec))
                        checks.extend(revenue_stage_checks(spec, contract, sources, stages))
            else:
                if isinstance(contract.relation, StockRelation):
                    checks.append(stock_metamorphic_check(
                        spec, contract, sources, result, sql, timeout_seconds,
                    ))
                else:
                    checks.append(cancelled_order_invariance(
                        spec, contract, sources, result, sql, timeout_seconds,
                    ))
        return self._report(spec, result.rows, checks, sql=sql,
                            stage_row_counts=stage_counts)

    @staticmethod
    def _applicable(contract, sources: dict, target_rows: list) -> bool:
        return all(condition.kind == "always"
                   or bool(sources.get(condition.node_id, target_rows))
                   for condition in contract.preconditions)

    @staticmethod
    def _contract_status(contract, status: str, detail: str) -> VerificationCheck:
        return VerificationCheck(id=contract.id, status=status, kind="contract",
                                 detail=detail, contract_id=contract.id,
                                 task_ids=contract.related_nodes,
                                 requirement_ids=contract.requirement_ids)

    def _unrun_contracts(self, spec: PipelineSpec, reason: str) -> list[VerificationCheck]:
        return [self._contract_status(contract, "not_executed", reason)
                for contract in spec.contracts]

    @staticmethod
    def _report(spec: PipelineSpec, result: list[dict[str, Any]],
                checks: list[VerificationCheck], *, sql: str | None = None,
                stage_row_counts: dict[str, int] | None = None) -> VerificationReport:
        checks.append(requirement_coverage(spec, checks))
        return VerificationReport.from_checks(
            pipeline_id=spec.id, format_version=spec.format_version,
            result=[{name: _report_value(value) for name, value in row.items()}
                    for row in result], checks=checks, sql=sql,
            stage_row_counts=stage_row_counts,
            informational_contracts={c.id for c in spec.contracts if not c.provenance.confirmed},
        )


def _report_value(value: Any) -> Any:
    """Drop type-padding zeros from decimals without rounding meaningful digits."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            return value
        text = format(value, "f")
        if "." not in text:
            return Decimal(f"{text}.00")
        whole, fraction = text.split(".", 1)
        fraction = fraction.rstrip("0")
        fraction = fraction.ljust(2, "0")
        return Decimal(f"{whole}.{fraction}")
    if isinstance(value, dict):
        return {key: _report_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_report_value(item) for item in value]
    return value
