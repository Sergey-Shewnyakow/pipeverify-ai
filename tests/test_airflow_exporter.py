from __future__ import annotations

import ast
import sys
import types
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from airflow_adapter.exporter import AirflowExportError, AirflowExporter
from airflow_adapter.models import AirflowState, AirflowTestSummary
from airflow_adapter.registry import AirflowRegistry
from backend.demo import demo_pipeline
from backend.models import PipelineSpec, Read


def table_spec(project_id: str = "p1") -> PipelineSpec:
    template = demo_pipeline(include_reference_row_count_contract=False)
    sources = [source.model_copy(update={
        "kind": "table", "file": None, "connection_id": "db_" + "a" * 32,
        "namespace": "public", "table": source.id,
    }).model_dump(mode="python") for source in template.sources]
    return PipelineSpec.model_validate(template.model_dump(mode="python") | {"sources": sources})


def exported(spec=None, version=1):
    spec = spec or table_spec()
    return AirflowExporter().export(
        spec, version=version, schedule="@daily",
        source_connection_ids={source.id: f"pv_{source.id}" for source in spec.sources},
        sink_connection_id="pv_clickhouse", project_id="p1",
    )


def test_generated_dag_imports_with_airflow_sdk_template_and_correct_dependencies():
    spec = table_spec()
    artifact = exported(spec)
    generated_tasks = {}
    generated_edges = set()
    calls = []

    class FakeTaskInstance:
        def __init__(self, task_id):
            self.task_id = task_id

        def __rshift__(self, downstream):
            generated_edges.add((self.task_id, downstream.task_id))
            return downstream

    class FakeDAG:
        def __init__(self, *, dag_id, **kwargs):
            self.dag_id = dag_id
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def task(**kwargs):
        def decorate(function):
            def create_task(operation_id):
                calls.append((kwargs["task_id"], operation_id))
                node = FakeTaskInstance(kwargs["task_id"])
                generated_tasks[node.task_id] = node
                return node
            return create_task
        return decorate

    sdk = types.ModuleType("airflow.sdk")
    sdk.DAG = FakeDAG
    sdk.task = task
    airflow = types.ModuleType("airflow")
    airflow.sdk = sdk
    pendulum = types.ModuleType("pendulum")
    pendulum.datetime = lambda *args, **kwargs: (*args, kwargs.get("tz"))
    runtime = types.ModuleType("airflow_adapter.runtime")
    runtime.run_operation = lambda *args: None
    with patch.dict(sys.modules, {"airflow": airflow, "airflow.sdk": sdk,
                                  "airflow_adapter.runtime": runtime, "pendulum": pendulum}):
        namespace = {}
        exec(compile(artifact.source, f"{artifact.dag_id}.py", "exec"), namespace)

    assert namespace["dag"].dag_id == artifact.dag_id
    assert set(generated_tasks) == set(artifact.task_ids.values())
    assert {operation_id for _, operation_id in calls} == {op.id for op in spec.operations}
    expected_edges = {(artifact.task_ids[upstream], artifact.task_ids[downstream])
                      for upstream, downstream in artifact.dependencies}
    assert generated_edges == expected_edges
    assert ast.parse(artifact.source)
    assert "from airflow.sdk import DAG, task" in artifact.source
    assert "airflow.models" not in artifact.source


def test_dag_task_ids_are_unique_and_schedule_and_parameters_are_preserved():
    first = exported(version=3)
    second = exported(version=3)
    assert first.dag_id == second.dag_id
    assert first.task_ids == second.task_ids
    assert len(first.task_ids.values()) == len(set(first.task_ids.values()))
    assert "schedule='@daily'" in first.source
    assert "PIPELINE_VERSION = 3" in first.source
    assert "operation_id: str" in first.source
    assert all(len(task_id) < 100 for task_id in first.task_ids.values())

    test_dag = AirflowExporter().export(
        table_spec(), version=3, schedule="@daily",
        source_connection_ids={source.id: f"pv_{source.id}" for source in table_spec().sources},
        sink_connection_id="pv_clickhouse", project_id="p1", test_mode=True,
    )
    assert "schedule=None" in test_dag.source
    assert "is_paused_upon_creation=False" in test_dag.source


def test_clickhouse_repeated_dag_load_exposes_one_current_snapshot(monkeypatch):
    from webapi.connectors import ClickHouseConnector

    class Result:
        def __init__(self, rows):
            self.result_rows = rows

    class Client:
        rows = []

        def command(self, _query):
            return None

        def insert(self, _table, rows, column_names):
            Client.rows.extend(dict(zip(column_names, row)) for row in rows)

        def query(self, query, parameters=None):
            parameters = parameters or {}
            if "max(generation)" in query:
                generations = [row["generation"] for row in Client.rows
                               if row["pipeline_id"] == parameters["pid"]]
                return Result([(max(generations, default=0),)])
            if "SELECT customer_id, revenue" in query:
                rows = [row for row in Client.rows
                        if row["pipeline_id"] == parameters["pid"]
                        and row["generation"] == parameters["generation"]]
                rows.sort(key=lambda row: row["customer_id"])
                return Result([(row["customer_id"], row["revenue"]) for row in rows])
            return Result([])

        def close(self):
            return None

    Client.rows = []
    clickhouse_connect = types.ModuleType("clickhouse_connect")
    clickhouse_connect.get_client = lambda **_kwargs: Client()
    monkeypatch.setitem(sys.modules, "clickhouse_connect", clickhouse_connect)
    connector = ClickHouseConnector({"host": "localhost", "port": 8123,
                                     "username": "writer", "password": "",
                                     "database": "default"})
    rows = [{"customer_id": 1, "revenue": Decimal("55000.00")}]
    first = connector.write_revenue("pv_airflow_test", rows)
    second = connector.write_revenue("pv_airflow_test", rows)
    assert first["generation"] == 1 and second["generation"] == 2
    assert first["read_rows"] == second["read_rows"] == 1
    assert second["observed_total"] == "55000.00"
    assert len(Client.rows) == 2  # Append-only generations; FINAL exposes the latest one logical row.


def test_generated_source_contains_no_dynamic_execution_or_user_python():
    spec = table_spec()
    spec.requirements[0].text = "Try __import__('os').system('whoami')"
    artifact = exported(spec)
    tree = ast.parse(artifact.source)
    dynamic_calls = [node.func.id for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id in {"exec", "eval", "compile", "__import__"}]
    assert dynamic_calls == []
    assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr == "system" for node in ast.walk(tree))
    assert "Try __import__" in artifact.source


def test_export_rejects_unconfirmed_contract_and_unknown_schedule():
    spec = table_spec()
    spec.contracts[0].provenance.status = "proposed"
    with pytest.raises(AirflowExportError, match="confirmed contract"):
        exported(spec)
    with pytest.raises(AirflowExportError, match="cron expression"):
        AirflowExporter().export(
            table_spec(), version=1, schedule="__import__('os')",
            source_connection_ids={source.id: f"pv_{source.id}" for source in table_spec().sources},
            sink_connection_id="pv_clickhouse", project_id="p1",
        )
    with pytest.raises(AirflowExportError, match="range"):
        AirflowExporter().export(
            table_spec(), version=1, schedule="99 99 * * *",
            source_connection_ids={source.id: f"pv_{source.id}" for source in table_spec().sources},
            sink_connection_id="pv_clickhouse", project_id="p1",
        )


def test_export_rejects_missing_read_task_and_invalid_spec_graph():
    spec = table_spec()
    orders = next(source for source in spec.sources if source.id == "orders")
    spec.operations.append(Read(id="read_orders_duplicate", inputs=["orders"],
                                output_schema=orders.input_schema))
    spec.dependencies = []
    with pytest.raises(AirflowExportError, match="exactly one read operation"):
        exported(spec)

    raw = table_spec().model_dump(mode="json")
    raw["operations"][2]["inputs"] = ["customer_revenue"]
    with pytest.raises(ValueError):
        PipelineSpec.model_validate(raw)


def test_versioned_lifecycle_forbids_test_approval_or_deploy_shortcuts(tmp_path: Path):
    registry = AirflowRegistry(tmp_path / "registry.sqlite3")
    artifact = exported()
    record = registry.create(
        export_id="export_1", project_id="p1", pipeline_id="paid_revenue", version=1,
        dag_id=artifact.dag_id, schedule="@daily", specification=table_spec().model_dump(mode="json"),
        source_code=artifact.source, source_connection_ids={"orders": "pv_orders", "order_items": "pv_items"},
        sink_connection_id="pv_clickhouse", sink_data_connection_id="ch_saved_id",
    )
    assert record.state == AirflowState.DRAFT
    with pytest.raises(ValueError, match="successfully tested"):
        registry.approve(record.id)
    with pytest.raises(ValueError, match="requires successful tests"):
        registry.deploy(record.id, str(tmp_path / "dag.py"))
    with pytest.raises(ValueError, match="Airflow-imported DAG"):
        registry.start_test(record.id, "manual__invalid")

    registry.start_validation(record.id)
    registry.finish_validation(record.id, success=True, detail="Airflow import passed")
    assert registry.get(record.id).state == AirflowState.VALIDATED
    registry.start_test(record.id, "manual__failed")
    registry.update_test(record.id, AirflowTestSummary(
        dag_run_id="manual__failed", state="failed", error="task failed",
        updated_at=datetime.now(timezone.utc)))
    assert registry.get(record.id).state == AirflowState.VALIDATED
    with pytest.raises(ValueError, match="successfully tested"):
        registry.approve(record.id)

    registry.start_test(record.id, "manual__success")
    registry.update_test(record.id, AirflowTestSummary(
        dag_run_id="manual__success", state="success", verification_status="passed",
        clickhouse_status="verified", output_rows=1, checks_passed=12,
        updated_at=datetime.now(timezone.utc)))
    assert registry.get(record.id).state == AirflowState.TESTED
    registry.approve(record.id)
    assert registry.get(record.id).approval_confirmed
    registry.deploy(record.id, str(tmp_path / "published.py"))
    assert registry.get(record.id).state == AirflowState.DEPLOYED

    assert registry.next_version("p1", "paid_revenue") == 2
