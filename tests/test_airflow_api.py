from __future__ import annotations

import json
import time
from decimal import Decimal

from fastapi.testclient import TestClient

import webapi.app as web_app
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


class FakePostgreSQL(PostgreSQLConnector):
    def test_connection(self):
        return None

    def describe_table(self, namespace, table):
        if table == "orders":
            columns = [TableColumn(name="order_id", type="integer", nullable=False),
                       TableColumn(name="customer_id", type="integer", nullable=False),
                       TableColumn(name="status", type="text", nullable=False)]
        else:
            columns = [TableColumn(name="order_id", type="integer", nullable=False),
                       TableColumn(name="product", type="text", nullable=False),
                       TableColumn(name="quantity", type="integer", nullable=False),
                       TableColumn(name="unit_price", type="decimal", nullable=False)]
        return TableInfo(namespace=namespace, table=table, columns=columns)

    def read_table(self, namespace, table):
        return ORDERS if table == "orders" else ITEMS


class FakeClickHouse(ClickHouseConnector):
    def test_connection(self):
        return None


class FakeAirflowClient:
    configured = True

    def __init__(self):
        self.connections = []
        self.triggered = []
        self.run_state = "success"
        self.task_state = "success"
        self.xcom_return = {"verification_status": "passed", "clickhouse_status": "verified",
                            "output_rows": 1, "checks_passed": 14}

    def upsert_connection(self, connection):
        self.connections.append(connection)

    def wait_for_dag(self, dag_id, timeout_seconds=30):
        return {"dag_id": dag_id}

    def dag_details(self, dag_id):
        return {"dag_id": dag_id}

    def trigger_dag(self, dag_id, run_id):
        self.triggered.append((dag_id, run_id))
        return {"state": "queued"}

    def get_run(self, dag_id, run_id):
        return {"state": self.run_state}

    def get_task_instances(self, dag_id, run_id):
        return [{"task_id": "op_customer_revenue_abcd1234", "state": self.task_state, "try_number": 1}]

    def get_task_log(self, dag_id, run_id, task_id, try_number=1):
        return "Task failed with password=pg-secret"

    def get_xcom_return(self, dag_id, run_id, task_id):
        return self.xcom_return


def _database_spec(postgres_id: str):
    template = demo_pipeline(include_reference_row_count_contract=False)
    sources = [source.model_copy(update={
        "kind": "table", "file": None, "connection_id": postgres_id,
        "namespace": "public", "table": source.id,
    }).model_dump(mode="python") for source in template.sources]
    return PipelineSpec.model_validate(template.model_dump(mode="python") | {"sources": sources})


def test_airflow_export_validation_test_approval_and_publish_flow(tmp_path, monkeypatch):
    client = FakeAirflowClient()
    monkeypatch.setenv("PIPEVERIFY_ENCRYPTION_KEY", "airflow-api-test-key")
    monkeypatch.setenv("PIPEVERIFY_AIRFLOW_TEST_API_URL", "http://127.0.0.1:8080")
    monkeypatch.setenv("PIPEVERIFY_AIRFLOW_TEST_DAGS_DIR", str(tmp_path / "test-dags"))
    monkeypatch.setenv("PIPEVERIFY_AIRFLOW_PUBLISH_DAGS_DIR", str(tmp_path / "published-dags"))
    monkeypatch.setattr(web_app, "make_connector", lambda kind, config:
                        FakePostgreSQL(config) if kind == "postgresql" else FakeClickHouse(config))
    monkeypatch.setattr(web_app, "AirflowApiClient", lambda: client)
    app = web_app.create_app(tmp_path / "app")
    with TestClient(app) as http:
        project = http.post("/api/projects", json={"name": "Airflow integration"}).json()
        pg = http.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "postgresql", "name": "read only source", "host": "db.test", "port": 5432,
            "database": "commerce", "username": "reader", "password": "pg-secret",
        }).json()
        ch = http.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "clickhouse", "name": "analytics target", "host": "ch.test", "port": 8123,
            "database": "default", "username": "writer", "password": "ch-secret",
        }).json()
        spec = _database_spec(pg["id"])

        created = http.post(f"/api/projects/{project['id']}/airflow/exports", json={
            "specification": spec.model_dump(mode="json"),
            "clickhouse_connection_id": ch["id"], "schedule": "@daily",
        })
        assert created.status_code == 201, created.text
        record = created.json()
        assert record["state"] == "DRAFT"
        assert record["sink_data_connection_id"] == ch["id"]
        assert "pg-secret" not in record["dag_source"] and "ch-secret" not in record["dag_source"]
        assert "airflow.sdk" in record["dag_source"]
        assert http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/publish",
                         json={"confirmed": True}).status_code == 409

        response = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/validate")
        assert response.status_code == 202
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            record = http.get(f"/api/projects/{project['id']}/airflow/exports/{record['id']}").json()
            if record["validation_status"] in {"passed", "failed"}:
                break
            time.sleep(0.01)
        assert record["state"] == "VALIDATED", record["validation_error"]
        test_dag_source = (tmp_path / "test-dags" / f"{record['dag_id']}.py").read_text(encoding="utf-8")
        assert "schedule=None" in test_dag_source
        assert "is_paused_upon_creation=False" in test_dag_source
        assert "schedule='@daily'" in record["dag_source"]
        assert {item["conn_type"] for item in client.connections} == {"postgres", "generic"}
        assert {item["password"] for item in client.connections} == {"pg-secret", "ch-secret"}

        started = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/test")
        assert started.status_code == 202, started.text
        record = http.get(f"/api/projects/{project['id']}/airflow/exports/{record['id']}").json()
        assert record["state"] == "TESTED"
        assert record["test"]["verification_status"] == "passed"
        assert record["test"]["clickhouse_status"] == "verified"
        assert record["test"]["output_rows"] == 1

        not_confirmed = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/approve",
                                  json={"confirmed": False})
        assert not_confirmed.status_code == 400
        approved = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/approve",
                             json={"confirmed": True})
        assert approved.status_code == 200 and approved.json()["state"] == "APPROVED"
        not_published = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/publish",
                                  json={"confirmed": False})
        assert not_published.status_code == 400
        published = http.post(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/publish",
                              json={"confirmed": True})
        assert published.status_code == 200, published.text
        assert published.json()["state"] == "DEPLOYED"
        assert (tmp_path / "published-dags" / f"{record['dag_id']}.py").is_file()

        all_exports = http.get(f"/api/projects/{project['id']}/airflow/exports").json()
        assert len(all_exports) == 1
        downloaded = http.get(f"/api/projects/{project['id']}/airflow/exports/{record['id']}/dag.py")
        assert downloaded.status_code == 200 and downloaded.text == record["dag_source"]

        client.run_state = "failed"
        client.task_state = "failed"
        failed_export = http.post(f"/api/projects/{project['id']}/airflow/exports", json={
            "specification": spec.model_dump(mode="json"),
            "clickhouse_connection_id": ch["id"], "schedule": None,
        }).json()
        http.post(f"/api/projects/{project['id']}/airflow/exports/{failed_export['id']}/validate")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            failed_export = http.get(
                f"/api/projects/{project['id']}/airflow/exports/{failed_export['id']}").json()
            if failed_export["validation_status"] == "passed":
                break
            time.sleep(0.01)
        http.post(f"/api/projects/{project['id']}/airflow/exports/{failed_export['id']}/test")
        failed_export = http.get(
            f"/api/projects/{project['id']}/airflow/exports/{failed_export['id']}").json()
        assert failed_export["state"] == "VALIDATED"
        assert failed_export["test_status"] == "failed"
        assert failed_export["test"]["tasks"][0]["state"] == "failed"
        assert "pg-secret" not in failed_export["test"]["error"]

        client.run_state = "success"
        client.task_state = "success"
        client.xcom_return = None
        missing_result = http.post(f"/api/projects/{project['id']}/airflow/exports", json={
            "specification": spec.model_dump(mode="json"),
            "clickhouse_connection_id": ch["id"], "schedule": None,
        }).json()
        http.post(f"/api/projects/{project['id']}/airflow/exports/{missing_result['id']}/validate")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            missing_result = http.get(
                f"/api/projects/{project['id']}/airflow/exports/{missing_result['id']}").json()
            if missing_result["validation_status"] == "passed":
                break
            time.sleep(0.01)
        http.post(f"/api/projects/{project['id']}/airflow/exports/{missing_result['id']}/test")
        missing_result = http.get(
            f"/api/projects/{project['id']}/airflow/exports/{missing_result['id']}").json()
        assert missing_result["state"] == "VALIDATED"
        assert missing_result["test_status"] == "failed"
        assert "artifact is missing" in missing_result["test"]["error"]


def test_airflow_export_requires_current_data_contracts_and_local_test_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPEVERIFY_ENCRYPTION_KEY", "airflow-api-test-key")
    monkeypatch.delenv("PIPEVERIFY_AIRFLOW_TEST_API_URL", raising=False)
    monkeypatch.setattr(web_app, "make_connector", lambda kind, config:
                        FakePostgreSQL(config) if kind == "postgresql" else FakeClickHouse(config))
    app = web_app.create_app(tmp_path)
    with TestClient(app) as http:
        project = http.post("/api/projects", json={"name": "Airflow no service"}).json()
        pg = http.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "postgresql", "name": "source", "host": "localhost", "port": 5432,
            "database": "commerce", "username": "reader", "password": "pw",
        }).json()
        ch = http.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "clickhouse", "name": "sink", "host": "localhost", "port": 8123,
            "database": "default", "username": "writer", "password": "pw",
        }).json()
        spec = _database_spec(pg["id"])
        spec.contracts[0].provenance.status = "proposed"
        response = http.post(f"/api/projects/{project['id']}/airflow/exports", json={
            "specification": spec.model_dump(mode="json"),
            "clickhouse_connection_id": ch["id"], "schedule": None,
        })
        assert response.status_code == 422
        assert "confirmed contracts" in response.text
