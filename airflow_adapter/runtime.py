"""Trusted task runtime used by generated Airflow DAGs.

Rows are kept in a private per-run artifact directory rather than XCom. Each
operation is executed by the existing bounded DuckDB executor; only the final
task writes the verified result to ClickHouse.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from backend.compiler import compile_pipeline
from backend.executor import execute_pipeline_detailed
from backend.models import (PipelineSpec, Read, Requirement, Source, Target)
from backend.verification_engine import VerificationEngine


MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_RUN_ARTIFACT_BYTES = 256 * 1024 * 1024
DEFAULT_ARTIFACT_RETENTION_SECONDS = 24 * 60 * 60


def _tag_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return {"__pipeverify_type__": "decimal", "value": str(value)}
    if isinstance(value, datetime):
        return {"__pipeverify_type__": "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__pipeverify_type__": "date", "value": value.isoformat()}
    raise TypeError(f"Unsupported artifact value: {type(value).__name__}")


def _untag_value(value: dict[str, Any]) -> Any:
    kind = value.get("__pipeverify_type__")
    raw = value.get("value")
    if kind == "decimal" and isinstance(raw, str):
        return Decimal(raw)
    if kind == "datetime" and isinstance(raw, str):
        return datetime.fromisoformat(raw)
    if kind == "date" and isinstance(raw, str):
        return date.fromisoformat(raw)
    return value


def _run_directory(dag_id: str, run_id: str) -> Path:
    root = Path(os.getenv("PIPEVERIFY_AIRFLOW_ARTIFACT_DIR", "/tmp/pipeverify-airflow-artifacts"))
    if not root.is_absolute():
        raise ValueError("Airflow artifact directory must be absolute")
    run_key = hashlib.sha256(f"{dag_id}\0{run_id}".encode()).hexdigest()
    directory = (root / run_key).resolve()
    if root.resolve() not in directory.parents:
        raise ValueError("Invalid Airflow artifact path")
    directory.mkdir(parents=True, exist_ok=True)
    _cleanup_expired_runs(root.resolve(), current=directory)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _cleanup_expired_runs(root: Path, *, current: Path) -> None:
    """Remove old per-run row artifacts; never follow links or leave the root."""
    try:
        configured_hours = int(os.getenv("PIPEVERIFY_AIRFLOW_ARTIFACT_RETENTION_HOURS", "24"))
    except ValueError:
        configured_hours = 24
    retention_seconds = max(1, min(configured_hours, 168)) * 60 * 60
    cutoff = time.time() - retention_seconds
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                candidate = Path(entry.path)
                if candidate == current or not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        resolved = candidate.resolve()
                        if root == resolved.parent:
                            shutil.rmtree(resolved, ignore_errors=True)
                except OSError:
                    continue
    except OSError:
        # Retention cleanup is best-effort; the current run can still proceed.
        return


def _artifact_path(directory: Path, operation_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", operation_id):
        raise ValueError("Invalid operation artifact ID")
    path = (directory / f"{operation_id}.json").resolve()
    if directory.resolve() not in path.parents:
        raise ValueError("Invalid artifact path")
    return path


def _write_artifact(directory: Path, operation_id: str, value: dict[str, Any]) -> None:
    path = _artifact_path(directory, operation_id)
    encoded = json.dumps(value, default=_tag_value, ensure_ascii=False, separators=(",", ":"))
    encoded_size = len(encoded.encode("utf-8"))
    if encoded_size > MAX_ARTIFACT_BYTES:
        raise ValueError("Per-operation artifact exceeds the 32 MiB limit")
    used = 0
    for existing in directory.iterdir():
        if existing.suffix == ".json" and existing.is_file() and not existing.is_symlink():
            used += existing.stat().st_size
    old_size = path.stat().st_size if path.is_file() and not path.is_symlink() else 0
    if used - old_size + encoded_size > MAX_RUN_ARTIFACT_BYTES:
        raise ValueError("Per-run artifacts exceed the 256 MiB limit")
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory,
                                         prefix=".stage-", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        temp.replace(path)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def _read_artifact(directory: Path, operation_id: str) -> dict[str, Any]:
    path = _artifact_path(directory, operation_id)
    if not path.is_file() or path.stat().st_size > MAX_ARTIFACT_BYTES:
        raise ValueError(f"Missing or oversized upstream artifact for {operation_id}")
    return json.loads(path.read_text(encoding="utf-8"), object_hook=_untag_value)


def _airflow_connection_config(connection_id: str) -> dict[str, Any]:
    # Connection access goes through Airflow 3's public Task SDK.
    from airflow.sdk import Connection

    connection = Connection.get(connection_id)
    extra: dict[str, Any] = {}
    if connection.extra:
        extra = (json.loads(connection.extra) if isinstance(connection.extra, str)
                 else dict(connection.extra))
    return {
        "host": connection.host,
        "port": connection.port,
        "database": connection.schema,
        "username": connection.login,
        "password": connection.password or "",
        "secure": bool(extra.get("secure", False)),
        "sslmode": extra.get("sslmode", "prefer"),
    }


def _stage_pipeline(spec: PipelineSpec, operation_id: str) -> tuple[PipelineSpec, dict[str, str]]:
    operation = next(item for item in spec.operations if item.id == operation_id)
    requirements = [Requirement(id="pv_stage_requirement", text="Trusted per-operation execution")]
    if isinstance(operation, Read):
        stage_sources = [next(item for item in spec.sources if item.id == source_id)
                         for source_id in operation.inputs]
        stage_operation = operation.model_copy(update={"requirement_ids": []})
        source_keys = {source_id: source_id for source_id in operation.inputs}
        operations = [stage_operation]
    else:
        source_keys = {input_id: f"pv_input_{index}" for index, input_id in enumerate(operation.inputs)}
        stage_sources = []
        operations = []
        schema_by_operation = {item.id: item.output_schema for item in spec.operations}
        for index, input_id in enumerate(operation.inputs):
            schema = schema_by_operation[input_id]
            source_id = source_keys[input_id]
            stage_sources.append(Source(
                id=source_id, kind="csv", file=f"{source_id}.csv", input_schema=schema,
            ))
            operations.append(Read(id=input_id, inputs=[source_id], output_schema=schema,
                                   requirement_ids=[]))
        operations.append(operation.model_copy(update={"requirement_ids": []}))
    stage_id = f"pv_stage_{hashlib.sha256(operation_id.encode()).hexdigest()[:12]}"
    target_id = f"pv_target_{hashlib.sha256(operation_id.encode()).hexdigest()[:12]}"
    ids = ([source.id for source in stage_sources] + [item.id for item in operations]
           + [item.id for item in requirements] + [target_id, stage_id])
    if len(ids) != len(set(ids)):
        raise ValueError("Could not build a unique per-operation execution spec")
    target_operation = operations[-1]
    stage_spec = PipelineSpec.model_validate({
        "format_version": "1.0", "id": stage_id,
        "sources": [item.model_dump(mode="json") for item in stage_sources],
        "operations": [item.model_dump(mode="json") for item in operations],
        "target": Target(id=target_id, operation_id=target_operation.id,
                          output_schema=target_operation.output_schema).model_dump(mode="json"),
        "requirements": [item.model_dump(mode="json") for item in requirements],
        "contracts": [],
    })
    return stage_spec, source_keys


def _read_source(spec: PipelineSpec, source_id: str, airflow_connection_id: str) -> list[dict[str, Any]]:
    source = next(item for item in spec.sources if item.id == source_id)
    if source.kind != "table" or not source.namespace or not source.table:
        raise ValueError("Airflow runtime accepts only validated PostgreSQL table sources")
    from webapi.connectors import PostgreSQLConnector

    connector = PostgreSQLConnector(_airflow_connection_config(airflow_connection_id))
    info = connector.describe_table(source.namespace, source.table)
    expected = [(column.name, column.type, column.nullable) for column in source.input_schema.columns]
    observed = [(column.name, column.type, column.nullable) for column in info.columns]
    if observed != expected:
        raise ValueError(f"Source schema changed after export: {source.namespace}.{source.table}")
    return connector.read_table(source.namespace, source.table)


def _serializable_snapshot(snapshot) -> dict[str, Any]:
    return {"columns": list(snapshot.columns), "types": list(snapshot.types), "rows": snapshot.rows}


def _same_rows(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> bool:
    """Compare output records independent of order and Decimal display scale."""
    if len(left) != len(right):
        return False
    unmatched = list(right)
    for row in left:
        try:
            unmatched.remove(row)
        except ValueError:
            return False
    return not unmatched


def _source_rows_from_artifacts(spec: PipelineSpec, directory: Path) -> dict[str, list[dict[str, Any]]]:
    source_rows: dict[str, list[dict[str, Any]]] = {}
    for operation in spec.operations:
        if isinstance(operation, Read):
            if len(operation.inputs) == 1:
                source_rows[operation.inputs[0]] = _read_artifact(directory, operation.id)["rows"]
    if set(source_rows) != {source.id for source in spec.sources}:
        raise ValueError("Each source must be materialized by one read operation")
    return source_rows


def run_operation(specification_json: str, source_connection_ids_json: str,
                  sink_connection_id: str, pipeline_instance_id: str,
                  operation_id: str, pipeline_version: int) -> dict[str, Any]:
    """Execute one allowlisted IR operation; invoked only inside an Airflow task."""
    from airflow.sdk import get_current_context

    spec = PipelineSpec.from_json(specification_json)
    source_connection_ids = json.loads(source_connection_ids_json)
    if set(source_connection_ids) != {source.id for source in spec.sources}:
        raise ValueError("Airflow connection mapping no longer matches the PipelineSpec")
    operation = next((item for item in spec.operations if item.id == operation_id), None)
    if operation is None:
        raise ValueError("Unknown operation ID")
    context = get_current_context()
    dag_id = context["dag"].dag_id
    run_id = context["dag_run"].run_id
    directory = _run_directory(dag_id, run_id)

    if isinstance(operation, Read):
        source_rows = {source_id: _read_source(spec, source_id, source_connection_ids[source_id])
                       for source_id in operation.inputs}
    else:
        source_rows = {}
        for input_id in operation.inputs:
            artifact = _read_artifact(directory, input_id)
            source_rows[input_id] = artifact["rows"]

    stage_spec, source_key_map = _stage_pipeline(spec, operation_id)
    stage_sources = {source_key_map[key]: rows for key, rows in source_rows.items()}
    sql = compile_pipeline(stage_spec)
    stage_sql = {item.id: compile_pipeline(stage_spec, item.id)
                 for item in stage_spec.operations}
    result, stages = execute_pipeline_detailed(stage_spec, stage_sources, sql, stage_sql,
                                               timeout_seconds=15.0)
    output = stages[operation_id]
    _write_artifact(directory, operation_id, _serializable_snapshot(output))

    if operation_id != spec.result:
        return {"operation_id": operation_id, "rows": len(output.rows), "version": pipeline_version}

    try:
        all_sources = _source_rows_from_artifacts(spec, directory)
        report = VerificationEngine().verify(spec, Path.cwd(), source_rows=all_sources)
        if not report.passed:
            raise RuntimeError(f"Deterministic VerificationEngine rejected DAG output: {report.status}")
        verified_rows = report.result
        if not _same_rows(verified_rows, output.rows):
            raise RuntimeError("Final task output differs from the independently verified result")
        from webapi.connectors import ClickHouseConnector

        sink = ClickHouseConnector(_airflow_connection_config(sink_connection_id))
        identity = f"{pipeline_instance_id}:{spec.id}"
        pipeline_key = f"pv_{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
        loaded = sink.write_revenue(pipeline_key, verified_rows)
        if loaded["read_rows"] != len(verified_rows):
            raise RuntimeError("ClickHouse row-count read-back check failed")
        shutil.rmtree(directory, ignore_errors=True)
        return {
            "verification_status": report.status,
            "clickhouse_status": "verified",
            "output_rows": len(verified_rows),
            "checks_passed": sum(check.status == "passed" for check in report.checks),
            "clickhouse_generation": loaded["generation"],
            "clickhouse_total": loaded["observed_total"],
            "pipeline_version": pipeline_version,
        }
    except Exception:
        # Failure artifacts are kept for diagnosis in the isolated, permission-limited volume.
        raise
