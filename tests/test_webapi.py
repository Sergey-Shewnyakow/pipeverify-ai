"""Local API tests exercise actual CSV ingestion and the existing DuckDB verifier."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agents.provider import DemoMockProvider
from backend.demo import demo_pipeline
from backend.models import PipelineSpec
from webapi.app import create_app


@pytest.fixture(autouse=True)
def isolated_mock_configuration(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    for key in list(os.environ):
        if key.startswith(("LLM_", "QWEN_", "DEEPSEEK_", "PIPEVERIFY_LLM_", "PIPEVERIFY_DEEPSEEK_")) or key == "OPENAI_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("LLM_PROVIDER", "mock")


def test_stock_demo_api_exposes_actual_report_and_contract_provenance(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/demos/stock")
        assert response.status_code == 200
        body = response.json()
        assert body["mode"] == "deterministic_fixture"
        assert body["report"]["status"] == "passed"
        assert [row["balance"] for row in body["report"]["result"]] == [18, 5, 8, 0]
        spec = PipelineSpec.model_validate(body["specification"])
        stock_contract = next(item for item in spec.contracts if item.id == "stock_balance")
        assert stock_contract.provenance.origin == "user"
        assert stock_contract.provenance.status == "confirmed"
        assert stock_contract.provenance.evidence
        assert stock_contract.requirement_ids == ["movement_types", "stock_formula", "product_grain"]
        check = next(item for item in body["report"]["checks"] if item["id"] == "stock_balance")
        assert check["contract_id"] == stock_contract.id
        assert set(check["requirement_ids"]) == set(stock_contract.requirement_ids)


def _wait(client: TestClient, run_id: str, desired: set[str], timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/api/runs/{run_id}").json()
        if data["status"] in desired:
            return data
        time.sleep(0.05)
    raise AssertionError(f"run did not reach {desired}; last status {data['status']}")


def test_project_demo_sources_and_full_browser_run(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        capability = client.get("/api/capabilities").json()
        assert capability["demo_available"] and not capability["llm_available"]
        project = client.post("/api/projects", json={"name": "Revenue lab"}).json()
        project_id = project["id"]
        assert client.get("/api/dashboard").json()["project_count"] == 1
        sources = client.post(f"/api/projects/{project_id}/demo-sources").json()
        assert [item["id"] for item in sources] == ["orders", "order_items"]
        assert all(item["is_demo"] for item in sources)
        preview = client.get(f"/api/projects/{project_id}/sources/orders/preview").json()
        assert preview["total_rows"] == 3
        assert preview["columns"][0]["type"] == "integer"
        created = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT,
            "source_ids": ["orders", "order_items"],
            "demo_fault": "missing_filter",
        })
        assert created.status_code == 202
        run_id = created.json()["id"]
        assert run_id.startswith("run_")
        pending = _wait(client, run_id, {"awaiting_confirmation", "failed"})
        assert pending["status"] == "awaiting_confirmation", (pending["error"], pending["errors"])
        assert len(pending["requirements"]["requirements"]) == 3
        assert client.get(f"/api/runs/{run_id}/spec").status_code == 404
        revision = client.get(f"/api/runs/{run_id}").json()["contract_review"]["revision"]
        assert client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}, json={"revision": revision, "accept": True}).status_code == 202
        done = _wait(client, run_id, {"completed", "failed", "repair_refused"})
        assert done["status"] == "completed", done["error"]
        assert done["attempt_count"] == 2
        assert done["version_count"] == 2
        detail = client.get(f"/api/runs/{run_id}/detail").json()
        assert [attempt["status"] for attempt in detail["attempts"]] == ["violation", "passed"]
        assert any(event["agent"] == "verifier" for event in done["trace"])
        spec = client.get(f"/api/runs/{run_id}/spec").json()
        assert spec["format_version"] == "1.0"
        assert any(operation["kind"] == "filter" for operation in spec["operations"])
        report = client.get(f"/api/runs/{run_id}/report").json()
        assert report["status"] == "passed"
        assert client.get(f"/api/runs/{run_id}/result").json()["rows"] == [
            {"customer_id": 1, "revenue": "55000.00"}]
        assert "SUM(" in client.get(f"/api/runs/{run_id}/sql").json()["sql"]
        assert client.get(f"/api/runs/{run_id}/artifact").headers["content-type"].startswith(
            "application/json")
        assert client.get(f"/api/projects/{project_id}/runs").json()[0]["id"] == run_id


def test_declined_contract_is_persisted_and_cannot_verify(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": "Review"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        created = client.post(f"/api/projects/{project}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT, "source_ids": ["orders", "order_items"],
            "provider_mode": "mock", "defer_verification": False,
        })
        run_id = created.json()["id"]
        state = _wait(client, run_id, {"awaiting_confirmation"})
        decision = {"revision": state["contract_review"]["revision"], "accept": False}
        assert client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}, json=decision).status_code == 202
        done = _wait(client, run_id, {"verification_incomplete", "failed", "completed"})
        assert done["status"] == "verification_incomplete"
        assert not client.get(f"/api/runs/{run_id}/spec").json()["contracts"]
    with TestClient(create_app(tmp_path)) as client:
        review = client.get(f"/api/runs/{run_id}").json()["contract_review"]
        assert review["decision"] == decision and review["decided_at"]


def test_upload_preview_validation_and_mock_availability(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "CSV project"}).json()["id"]
        sample = b"item_id,amount,note\n1,12.50,ok\n2,,hold\n"
        uploaded = client.put(f"/api/projects/{project_id}/sources/inventory.csv",
                              content=sample, headers={"content-type": "text/csv"})
        assert uploaded.status_code == 201
        assert uploaded.json()["row_count"] == 2
        preview = client.get(f"/api/projects/{project_id}/sources/inventory/preview").json()
        assert [column["type"] for column in preview["columns"]] == [
            "integer", "decimal", "text"]
        assert preview["rows"][1]["amount"] is None
        assert client.put(f"/api/projects/{project_id}/sources/inventory.csv",
                          content=sample).status_code == 409
        assert client.put(f"/api/projects/{project_id}/sources/bad.csv",
                          content=b"item_id,item_id\n1,2\n").status_code == 422
        run = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": "Aggregate warehouse inventory",
            "source_ids": ["inventory"],
        })
        assert run.status_code == 422
        assert "Mock mode" in run.json()["detail"]
        assert client.get("/api/projects/does-not-exist").status_code == 404


def test_uploaded_demo_schema_uses_real_rows_and_is_not_labelled_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "Own rows"}).json()["id"]
        for source in demo_pipeline().sources:
            content = (Path(__file__).resolve().parents[1]
                       / "examples" / source.file).read_bytes()
            uploaded = client.put(f"/api/projects/{project_id}/sources/{source.file}",
                                  content=content)
            assert uploaded.status_code == 201
            assert not uploaded.json()["is_demo"]
        run = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT,
            "source_ids": ["orders", "order_items"],
        })
        assert run.status_code == 202
        assert run.json()["mode"] == "mock_uploaded"
        state = _wait(client, run.json()["id"], {"awaiting_confirmation", "failed"})
        assert state["status"] == "awaiting_confirmation", (state["error"], state["errors"])


def test_uploaded_csv_result_is_not_prefilled_demo_value(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "Changed prices"}).json()["id"]
        for source in demo_pipeline().sources:
            content = (Path(__file__).resolve().parents[1] / "examples" / source.file).read_bytes()
            if source.file == "order_items.csv":
                content = content.replace(b"50000", b"60000")
            response = client.put(f"/api/projects/{project_id}/sources/{source.file}",
                                  content=content)
            assert response.status_code == 201
        started = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT,
            "source_ids": ["orders", "order_items"],
        })
        assert started.status_code == 202
        run_id = started.json()["id"]
        assert _wait(client, run_id, {"awaiting_confirmation", "failed"})["status"] == "awaiting_confirmation"
        revision = client.get(f"/api/runs/{run_id}").json()["contract_review"]["revision"]
        assert client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}, json={"revision": revision, "accept": True}).status_code == 202
        done = _wait(client, run_id, {"completed", "failed", "verification_incomplete"})
        assert done["status"] == "completed", done
        result = client.get(f"/api/runs/{run_id}/result").json()
        assert result["rows"] == [{"customer_id": 1, "revenue": "65000.00"}]
        report = client.get(f"/api/runs/{run_id}/report").json()
        assert next(check for check in report["checks"] if check["id"] == "paid_revenue")["status"] == "passed"
