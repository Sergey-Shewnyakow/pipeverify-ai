from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
import json

from backend.demo import demo_pipeline
from backend.models import Column, PipelineSpec, Schema, Source
from backend.verification import InputError, validate_source_rows
from backend.verification_engine import VerificationEngine
from webapi.connectors import (_identifier, _to_ir_type, decrypt_config,
                               encrypt_config, TableInfo, TableColumn,
                               PostgreSQLConnector, ClickHouseConnector)
from webapi.storage import Store


def test_connection_secrets_are_encrypted_and_project_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPEVERIFY_ENCRYPTION_KEY", "test-only-not-a-production-secret")
    store = Store(tmp_path)
    project = store.create_project("Database test")
    config = {"name": "source", "host": "127.0.0.1", "port": 5433,
              "database": "pipeverify", "username": "reader", "password": "must-not-leak",
              "kind": "postgresql", "secure": False, "sslmode": "prefer"}
    record = store.create_data_connection(project["id"], "source", "postgresql", config)
    raw = (tmp_path / "pipeverify.sqlite3").read_bytes()
    assert b"must-not-leak" not in raw
    public = store.list_data_connections(project["id"])[0]
    assert "password" not in json.loads(public["public_json"])
    assert store.get_data_connection(project["id"], record["id"])["config"] == config
    with pytest.raises(Exception):
        decrypt_config(record["encrypted_config"], "different-connection")


def test_database_identifiers_and_type_mapping_are_restricted():
    assert _identifier("order_items") == "order_items"
    for value in ("orders; DROP TABLE orders", '"orders"', "a.b", ""):
        with pytest.raises(ValueError):
            _identifier(value)
    assert _to_ir_type("int8") == "integer"
    assert _to_ir_type("numeric") == "decimal"
    assert _to_ir_type("character varying") == "text"
    assert _to_ir_type("date") == "date"
    assert _to_ir_type("Date32") == "date"
    assert _to_ir_type("timestamp with time zone") == "datetime"
    assert _to_ir_type("UInt64") == "integer"
    with pytest.raises(ValueError):
        _to_ir_type("bytea")


def test_postgres_reader_rejects_sources_larger_than_the_limit(monkeypatch):
    connector = PostgreSQLConnector({})
    monkeypatch.setattr(connector, "_select", lambda *args: [{}] * 10_001)
    with pytest.raises(ValueError, match="row limit exceeded"):
        connector.read_table("public", "orders")


def test_external_source_rows_validate_nulls_and_temporal_types():
    source = Source(id="temporal", kind="table", connection_id="db_0123456789abcdef",
                    namespace="public", table="events",
                    input_schema=Schema(columns=[
                        Column(name="event_id", type="integer"),
                        Column(name="amount", type="decimal", nullable=True),
                        Column(name="event_date", type="date"),
                        Column(name="created_at", type="datetime"),
                    ]))
    rows = validate_source_rows(source, [{"event_id": 1, "amount": None,
                                         "event_date": date(2026, 10, 23),
                                         "created_at": datetime(2026, 10, 23, 10)}])
    assert rows[0]["amount"] is None
    with pytest.raises(InputError, match="is NULL"):
        validate_source_rows(source, [{"event_id": 1, "amount": Decimal("2.5"),
                                       "event_date": date(2026, 10, 23), "created_at": None}])


def test_verifier_accepts_external_rows_without_database_imports(tmp_path):
    template = demo_pipeline(include_reference_row_count_contract=False)
    table_sources = [source.model_copy(update={
        "kind": "table", "file": None, "connection_id": "db_0123456789abcdef",
        "namespace": "public", "table": source.id,
    }) for source in template.sources]
    spec = PipelineSpec.model_validate(template.model_dump(mode="python") | {"sources": table_sources})
    rows = {
        "orders": [
            {"order_id": 101, "customer_id": 1, "status": "paid"},
            {"order_id": 102, "customer_id": 2, "status": "cancelled"},
            {"order_id": 103, "customer_id": 1, "status": "paid"},
        ],
        "order_items": [
            {"order_id": 101, "product": "phone", "quantity": 1, "unit_price": Decimal("50000.00")},
            {"order_id": 101, "product": "case", "quantity": 2, "unit_price": Decimal("1000.00")},
            {"order_id": 102, "product": "headphones", "quantity": 1, "unit_price": Decimal("5000.00")},
            {"order_id": 103, "product": "keyboard", "quantity": 1, "unit_price": Decimal("3000.00")},
        ],
    }
    report = VerificationEngine().verify(spec, tmp_path, source_rows=rows)
    assert report.passed
    assert report.result == [{"customer_id": 1, "revenue": Decimal("55000.0000000000")}]


def test_database_api_hides_password_and_runs_verified_flow_through_core(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import webapi.app as web_app

    class FakePostgres(PostgreSQLConnector):
        def test_connection(self):
            return None

        def describe_table(self, namespace, table):
            if table == "orders":
                cols = [TableColumn(name="order_id", type="integer", nullable=False),
                        TableColumn(name="customer_id", type="integer", nullable=False),
                        TableColumn(name="status", type="text", nullable=False)]
            else:
                cols = [TableColumn(name="order_id", type="integer", nullable=False),
                        TableColumn(name="product", type="text", nullable=False),
                        TableColumn(name="quantity", type="integer", nullable=False),
                        TableColumn(name="unit_price", type="decimal", nullable=False)]
            return TableInfo(namespace=namespace, table=table, columns=cols)

        def list_tables(self, namespace="public"):
            return ["order_items", "orders"]

        def read_table(self, namespace, table):
            return ({
                "orders": [
                    {"order_id": 101, "customer_id": 1, "status": "paid"},
                    {"order_id": 102, "customer_id": 2, "status": "cancelled"},
                    {"order_id": 103, "customer_id": 1, "status": "paid"},
                ],
                "order_items": [
                    {"order_id": 101, "product": "phone", "quantity": 1, "unit_price": Decimal("50000.00")},
                    {"order_id": 101, "product": "case", "quantity": 2, "unit_price": Decimal("1000.00")},
                    {"order_id": 102, "product": "headphones", "quantity": 1, "unit_price": Decimal("5000.00")},
                    {"order_id": 103, "product": "keyboard", "quantity": 1, "unit_price": Decimal("3000.00")},
                ],
            })[table]

    class FakeClickHouse(ClickHouseConnector):
        generation = 0

        def test_connection(self):
            return None

        def write_revenue(self, project_id, rows):
            self.generation += 1
            total = sum((Decimal(row["revenue"]) for row in rows), Decimal("0"))
            return {"table": "customer_revenue", "generation": self.generation,
                    "written_rows": len(rows), "read_rows": len(rows),
                    "expected_total": str(total), "observed_total": str(total), "rows": rows}

    fake_pg, fake_ch = FakePostgres({}), FakeClickHouse({})
    monkeypatch.setenv("PIPEVERIFY_ENCRYPTION_KEY", "api-test-key")
    monkeypatch.setattr(web_app, "make_connector",
                        lambda kind, config: fake_pg if kind == "postgresql" else fake_ch)
    app = web_app.create_app(tmp_path)
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "DB API"}).json()
        pg = client.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "postgresql", "name": "source", "host": "localhost", "port": 5432,
            "database": "test", "username": "reader", "password": "sensitive-test-password",
        }).json()
        ch = client.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "clickhouse", "name": "target", "host": "localhost", "port": 8123,
            "database": "default", "username": "default", "password": "",
        }).json()
        assert "password" not in pg and "sensitive-test-password" not in str(pg)
        connections = client.get(f"/api/projects/{project['id']}/db-connections").json()
        assert "sensitive-test-password" not in str(connections)
        table_listing = client.get(f"/api/projects/{project['id']}/db-connections/{pg['id']}/tables").json()
        assert table_listing["tables"] == ["order_items", "orders"]
        response = client.post(f"/api/projects/{project['id']}/database-demo/revenue", json={
            "postgresql_connection_id": pg["id"], "clickhouse_connection_id": ch["id"],
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "verified_and_loaded"
        assert body["verification"]["status"] == "passed"
        assert body["clickhouse"]["read_rows"] == 1
        assert body["clickhouse"]["observed_total"] == "55000.00"


@pytest.mark.skipif(__import__("os").getenv("PIPEVERIFY_DB_TESTS") != "1",
                    reason="Set PIPEVERIFY_DB_TESTS=1 and start infra/db-compose.yaml")
def test_live_postgres_to_clickhouse_pipeline_is_verified_and_idempotent(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from webapi.app import create_app

    monkeypatch.setenv("PIPEVERIFY_ENCRYPTION_KEY", "integration-test-secret")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "Database integration"}).json()
        pg = client.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "postgresql", "name": "test source", "host": "127.0.0.1", "port": 5433,
            "database": "pipeverify", "username": "pipeverify_reader", "password": "pipeverify_readonly",
        }).json()
        ch = client.post(f"/api/projects/{project['id']}/db-connections", json={
            "kind": "clickhouse", "name": "test target", "host": "127.0.0.1", "port": 8124,
            "database": "default", "username": "default", "password": "",
        }).json()
        assert "password" not in pg and "password" not in ch
        assert client.get(f"/api/projects/{project['id']}/db-connections/{pg['id']}/tables").json()["tables"]
        first = client.post(f"/api/projects/{project['id']}/database-demo/revenue", json={
            "postgresql_connection_id": pg["id"], "clickhouse_connection_id": ch["id"],
        })
        assert first.status_code == 200, first.text
        first_data = first.json()
        assert first_data["status"] == "verified_and_loaded"
        assert first_data["verification"]["result"][0]["revenue"] == "55000.0000000000"
        assert first_data["clickhouse"]["read_rows"] == 1
        assert first_data["clickhouse"]["observed_total"] == "55000.0000000000"
        second = client.post(f"/api/projects/{project['id']}/database-demo/revenue", json={
            "postgresql_connection_id": pg["id"], "clickhouse_connection_id": ch["id"],
        }).json()
        assert second["clickhouse"]["generation"] == first_data["clickhouse"]["generation"] + 1
        assert second["clickhouse"]["read_rows"] == 1
        assert second["clickhouse"]["observed_total"] == "55000.0000000000"
