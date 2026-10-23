"""Generate Airflow 3 DAG source from the validated typed PipelineSpec."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass

from backend.compiler import CompilationError, compile_pipeline
from backend.models import PipelineSpec, Read
from backend.spec_validation import topological_operations


class AirflowExportError(ValueError):
    pass


@dataclass(frozen=True)
class ExportedDag:
    dag_id: str
    source: str
    task_ids: dict[str, str]
    dependencies: list[tuple[str, str]]


def validate_schedule(value: str | None) -> str | None:
    if value is None:
        return None
    if value in {"@once", "@hourly", "@daily", "@weekly", "@monthly", "@yearly"}:
        return value
    fields = value.strip().split()
    if len(fields) != 5:
        raise AirflowExportError("Schedule must be a supported preset or a five-field cron expression")
    if len(value) > 100:
        raise AirflowExportError("Schedule is too long")
    bounds = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    for field, (minimum, maximum) in zip(fields, bounds):
        for component in field.split(","):
            if not component:
                raise AirflowExportError("Cron expression contains an empty list item")
            base, slash, step_text = component.partition("/")
            if slash and (not step_text.isdigit() or int(step_text) < 1):
                raise AirflowExportError("Cron steps must be positive integers")
            if base == "*":
                continue
            start_text, dash, end_text = base.partition("-")
            if not start_text.isdigit() or (dash and not end_text.isdigit()):
                raise AirflowExportError("Cron fields may contain only numbers, ranges, lists and steps")
            start = int(start_text)
            end = int(end_text) if dash else start
            if start < minimum or end > maximum or start > end:
                raise AirflowExportError("Cron field is outside its supported range")
    return " ".join(fields)


class AirflowExporter:
    """Exporter has no Airflow runtime dependency; it emits trusted templates only."""

    def export(self, specification: PipelineSpec | dict, *, version: int,
               schedule: str | None, source_connection_ids: dict[str, str],
               sink_connection_id: str, project_id: str,
               test_mode: bool = False) -> ExportedDag:
        try:
            spec = (specification if isinstance(specification, PipelineSpec)
                    else PipelineSpec.model_validate(specification))
            spec = PipelineSpec.from_json(spec.to_json())
            compile_pipeline(spec)
        except Exception as error:
            if isinstance(error, AirflowExportError):
                raise
            raise AirflowExportError(f"PipelineSpec validation or SQL compilation failed: {error}") from error
        if version < 1:
            raise AirflowExportError("DAG version must be a positive integer")
        schedule = None if test_mode else validate_schedule(schedule)
        if any(source.kind != "table" for source in spec.sources):
            raise AirflowExportError("Airflow export currently supports PostgreSQL table sources only")
        read_operations = [operation for operation in spec.operations if isinstance(operation, Read)]
        read_sources = [operation.inputs[0] for operation in read_operations]
        if len(read_sources) != len(set(read_sources)) or set(read_sources) != {
                source.id for source in spec.sources}:
            raise AirflowExportError("Each PostgreSQL source must have exactly one read operation")
        ancestors = {spec.result}
        changed = True
        while changed:
            changed = False
            for dependency in spec.dependencies:
                if dependency.downstream in ancestors and dependency.upstream in {
                        operation.id for operation in spec.operations}:
                    if dependency.upstream not in ancestors:
                        ancestors.add(dependency.upstream)
                        changed = True
        if ancestors != {operation.id for operation in spec.operations}:
            raise AirflowExportError("Every operation must contribute to the verified target")
        if set(source_connection_ids) != {source.id for source in spec.sources}:
            raise AirflowExportError("An Airflow connection mapping is required for each source")
        if not sink_connection_id:
            raise AirflowExportError("A ClickHouse sink connection is required")
        if not spec.contracts or any(not contract.provenance.confirmed for contract in spec.contracts):
            raise AirflowExportError("Export requires at least one independently confirmed contract")
        if [column.name for column in spec.target.output_schema.columns] != ["customer_id", "revenue"]:
            raise AirflowExportError("The current ClickHouse target adapter supports customer_id/revenue output")
        if "customer_id" not in spec.target.output_schema.grain:
            raise AirflowExportError("The ClickHouse output grain must include customer_id")

        suffix = hashlib.sha256(f"{spec.id}:{version}".encode()).hexdigest()[:8]
        slug = re.sub(r"[^a-z0-9_]+", "_", spec.id.lower()).strip("_") or "pipeline"
        dag_id = f"pv_{slug[:80]}_v{version}_{suffix}"
        task_ids = {
            operation.id: f"op_{re.sub(r'[^a-z0-9_]+', '_', operation.id.lower())[:72]}_"
                           f"{hashlib.sha256(operation.id.encode()).hexdigest()[:8]}"
            for operation in spec.operations
        }
        if len(set(task_ids.values())) != len(task_ids):
            raise AirflowExportError("Operation IDs produce duplicate Airflow task IDs")

        spec_json = spec.to_json(indent=None)
        connections_json = json.dumps(source_connection_ids, sort_keys=True)
        source = f'''"""Generated by PipeVerify AI from a validated PipelineSpec. Do not edit."""
from datetime import timedelta
import json
import pendulum

from airflow.sdk import DAG, task
from airflow_adapter.runtime import run_operation

PIPELINE_SPEC_JSON = {spec_json!r}
SOURCE_CONNECTION_IDS = {connections_json!r}
SINK_CONNECTION_ID = {sink_connection_id!r}
PIPELINE_INSTANCE_ID = {project_id!r}
TASK_IDS = {json.dumps(task_ids, sort_keys=True)!r}
PIPELINE_VERSION = {version}

with DAG(
    dag_id={dag_id!r},
    schedule={schedule!r},
    start_date=pendulum.datetime(2025, 1, 1, tz="UTC"),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation={not test_mode!r},
    tags=["pipeverify", "validated-ir"],
) as dag:
    task_refs = {{}}
    for operation in json.loads(PIPELINE_SPEC_JSON)["operations"]:
        task_id = json.loads(TASK_IDS)[operation["id"]]

        @task(task_id=task_id, retries=0, execution_timeout=timedelta(minutes=15))
        def execute_operation(operation_id: str):
            return run_operation(
                PIPELINE_SPEC_JSON,
                SOURCE_CONNECTION_IDS,
                SINK_CONNECTION_ID,
                PIPELINE_INSTANCE_ID,
                operation_id,
                PIPELINE_VERSION,
            )

        task_refs[operation["id"]] = execute_operation(operation["id"])

    for dependency in json.loads(PIPELINE_SPEC_JSON)["dependencies"]:
        if dependency["upstream"] in task_refs:
            task_refs[dependency["upstream"]] >> task_refs[dependency["downstream"]]
'''
        try:
            tree = ast.parse(source)
            compile(tree, f"{dag_id}.py", "exec")
        except (SyntaxError, ValueError) as error:
            raise AirflowExportError(f"Generated DAG is not valid Python: {error}") from error
        self.validate_generated_source(source)
        ordered = topological_operations(spec)
        if len(ordered) != len(spec.operations):
            raise AirflowExportError("Pipeline graph has a cycle")
        operation_ids = set(task_ids)
        dependencies = [(dep.upstream, dep.downstream) for dep in spec.dependencies
                        if dep.upstream in operation_ids]
        return ExportedDag(dag_id=dag_id, source=source, task_ids=task_ids,
                           dependencies=dependencies)

    @staticmethod
    def validate_generated_source(source: str) -> None:
        """Reject statements outside the closed generated template vocabulary."""
        tree = ast.parse(source)
        allowed_imports = {
            ("datetime",), ("json",), ("pendulum",),
            ("airflow", "sdk"), ("airflow_adapter", "runtime"),
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(tuple(alias.name.split(".")) not in allowed_imports for alias in node.names):
                    raise AirflowExportError("Generated DAG contains an unapproved import")
            elif isinstance(node, ast.ImportFrom):
                module = tuple((node.module or "").split("."))
                if module not in allowed_imports:
                    raise AirflowExportError("Generated DAG contains an unapproved import")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in {"exec", "eval", "compile", "__import__"}:
                    raise AirflowExportError("Generated DAG cannot execute dynamic Python")
        if "airflow.sdk" not in source or "airflow.models" in source or "airflow.decorators" in source:
            raise AirflowExportError("DAG must use the Airflow 3 public airflow.sdk API")
