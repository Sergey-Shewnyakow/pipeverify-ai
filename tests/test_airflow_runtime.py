from __future__ import annotations

import json
import sys
import types
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from backend.demo import demo_pipeline
from backend.models import PipelineSpec
from webapi.connectors import ClickHouseConnector, PostgreSQLConnector, TableColumn, TableInfo


ORDERS = [
    {"order_id": 101, "customer_id": 1, "status": "paid"},
    {"order_id": 102, "customer_id": 2, "status": "cancelled"},
    {"order_id": 103, "customer_id": 1, "status": "paid"},
]
ITEMS = [
    {"order_id": 101, "product": "phone", "quantity": 1, "unit_price": Decimal("50000.00")},
    {"order_id": 101, "product": "case", "quantity": 2, "unit_price": Decimal("1000.00")},
    {"order_id": 102, "product": "headphones", "quantity": 1, "unit_price": Decimal("5000.00")},
    {"order_id": 103, "product": "keyboard", "quantity": 1, "unit_price": Decimal("3000.00")},
]


def database_spec() -> PipelineSpec:
    demo = demo_pipeline(include_reference_row_count_contract=False)
    sources = [source.model_copy(update={
        "kind": "table", "file": None, "connection_id": f"source_{source.id}",
        "namespace": "public", "table": source.id,
    }).model_dump(mode="python") for source in demo.sources]
    return PipelineSpec.model_validate(demo.model_dump(mode="python") | {"sources": sources})


def test_airflow_task_runtime_executes_typed_operations_verifies_and_is_idempotent(tmp_path, monkeypatch):
    spec = database_spec()
    connection_ids = {source.id: f"pv_{source.id}" for source in spec.sources}
    writes = []
    generations: dict[str, int] = {}
    run_context = {"run_id": "run-1"}

    class FakeConnection:
        @staticmethod
        def get(connection_id):
            if connection_id == "pv_clickhouse":
                return SimpleNamespace(host="ch", port=8123, schema="default", login="writer",
                                       password="secret", extra={"secure": False})
            return SimpleNamespace(host="pg", port=5432, schema="commerce", login="reader",
                                   password="secret", extra={"sslmode": "prefer"})

    sdk = types.ModuleType("airflow.sdk")
    sdk.Connection = FakeConnection
    sdk.get_current_context = lambda: {
        "dag": SimpleNamespace(dag_id="pv_runtime_test"),
        "dag_run": SimpleNamespace(run_id=run_context["run_id"]),
    }
    airflow = types.ModuleType("airflow")
    airflow.sdk = sdk
    monkeypatch.setitem(sys.modules, "airflow", airflow)
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk)
    monkeypatch.setenv("PIPEVERIFY_AIRFLOW_ARTIFACT_DIR", str(tmp_path / "private-artifacts"))

    source_by_table = {source.table: source for source in spec.sources}

    def describe_table(_self, namespace, table):
        source = source_by_table[table]
        columns = [TableColumn(name=column.name, type=column.type, nullable=column.nullable)
                   for column in source.input_schema.columns]
        return TableInfo(namespace=namespace, table=table, columns=columns)

    def read_table(_self, namespace, table):
        return ORDERS if table == "orders" else ITEMS

    def write_revenue(_self, pipeline_id, rows):
        generation = generations.get(pipeline_id, 0) + 1
        generations[pipeline_id] = generation
        writes.append((pipeline_id, generation, rows))
        return {"generation": generation, "read_rows": len(rows), "observed_total": "55000.00"}

    monkeypatch.setattr(PostgreSQLConnector, "describe_table", describe_table)
    monkeypatch.setattr(PostgreSQLConnector, "read_table", read_table)
    monkeypatch.setattr(ClickHouseConnector, "write_revenue", write_revenue)

    from airflow_adapter.runtime import run_operation

    for run_number in (1, 2):
        run_context["run_id"] = f"run-{run_number}"
        returned = None
        for operation in spec.operations:
            returned = run_operation(
                spec.to_json(), json.dumps(connection_ids), "pv_clickhouse", "project-demo",
                operation.id, run_number,
            )

        assert returned["verification_status"] == "passed"
        assert returned["clickhouse_status"] == "verified"
        assert returned["output_rows"] == 1
        assert returned["clickhouse_generation"] == run_number
        assert returned["clickhouse_total"] == "55000.00"

    assert len(writes) == 2
    assert writes[0][2] == writes[1][2] == [{"customer_id": 1, "revenue": Decimal("55000.00")}]
    assert not list((tmp_path / "private-artifacts").glob("*"))


def test_artifact_cleanup_removes_only_expired_directories_and_keeps_links_out(tmp_path, monkeypatch):
    import os
    import time

    from airflow_adapter.runtime import _cleanup_expired_runs

    root = tmp_path / "artifacts"
    root.mkdir()
    old = root / "old-run"
    old.mkdir()
    current = root / "current-run"
    current.mkdir()
    old_time = time.time() - 25 * 60 * 60
    os.utime(old, (old_time, old_time))
    os.utime(current, (old_time, old_time))
    monkeypatch.setenv("PIPEVERIFY_AIRFLOW_ARTIFACT_RETENTION_HOURS", "24")

    _cleanup_expired_runs(root, current=current)

    assert not old.exists()
    assert current.exists()
