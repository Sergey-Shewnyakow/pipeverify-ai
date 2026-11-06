"""Persisted, staged API flows that the browser uses for both domains."""

from __future__ import annotations

import time
from threading import Event
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agents.provider import DemoMockProvider
from agents.orchestrator import PipelineOrchestrator
from webapi.app import create_app


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def wait_status(client: TestClient, run_id: str, expected: set[str], timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        state = response.json()
        if state["status"] in expected:
            return state
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {expected}; last state: {state}")


@pytest.mark.parametrize("scenario,text,files,fault,expected", [
    ("revenue", DemoMockProvider.DEMO_TEXT,
     ("orders.csv", "order_items.csv"), "missing_filter",
     [{"customer_id": 1, "revenue": "55000.00"}]),
    ("stock", DemoMockProvider.STOCK_TEXT,
     ("products.csv", "stock_movements.csv"), "wrong_sign",
     [{"product_id": 1, "product_name": "Phone", "balance": 18},
      {"product_id": 2, "product_name": "Laptop", "balance": 5},
      {"product_id": 3, "product_name": "Cable", "balance": 8},
      {"product_id": 4, "product_name": "Mouse", "balance": 0}]),
])
def test_staged_upload_verify_repair_export_and_reload(
    tmp_path: Path, scenario: str, text: str, files: tuple[str, str],
    fault: str, expected: list[dict], monkeypatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    data_dir = EXAMPLES if scenario == "revenue" else EXAMPLES / "stock"
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": scenario}).json()
        project_id = project["id"]
        source_ids = []
        for filename in files:
            uploaded = client.put(
                f"/api/projects/{project_id}/sources/{filename}",
                content=(data_dir / filename).read_bytes(),
                headers={"content-type": "text/csv"},
            )
            assert uploaded.status_code == 201, uploaded.text
            source_ids.append(uploaded.json()["id"])
        preview = client.get(f"/api/projects/{project_id}/sources/{source_ids[0]}/preview")
        assert preview.status_code == 200 and preview.json()["columns"]
        created = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": text, "source_ids": source_ids, "demo_fault": fault,
            "provider_mode": "mock", "defer_verification": True,
        })
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        assert wait_status(client, run_id, {"awaiting_confirmation", "failed"})["status"] == "awaiting_confirmation"
        assert client.post(f"/api/runs/{run_id}/confirm").status_code == 202
        ready = wait_status(client, run_id, {"ready_for_verification", "failed"})
        assert ready["status"] == "ready_for_verification", ready
        assert ready["verification_state"] == "not_tested"
        assert client.get(f"/api/runs/{run_id}/spec").status_code == 200
        assert client.get(f"/api/runs/{run_id}/sql").status_code == 200
        assert client.get(f"/api/runs/{run_id}/report").status_code == 404
        assert client.post(f"/api/runs/{run_id}/verify").status_code == 202
        failed = wait_status(client, run_id, {"verification_failed", "failed"})
        assert failed["status"] == "verification_failed", failed
        assert failed["verification_state"] == "check_failed"
        before = client.get(f"/api/runs/{run_id}/detail").json()
        assert before["attempts"][0]["counterexamples"]
        assert client.post(f"/api/runs/{run_id}/repair").status_code == 202
        done = wait_status(client, run_id, {"completed", "failed", "repair_refused"})
        assert done["status"] == "completed", done
        activity_response = client.get(f"/api/runs/{run_id}/activity")
        assert activity_response.status_code == 200
        activity = activity_response.json()
        assert activity and all(item["occurred_at"] for item in activity)
        assert {item["agent"] for item in activity} >= {
            "analyst", "architect", "developer", "verifier", "orchestrator"}
        assert any(item["event"] == "model_call_started" for item in activity)
        assert any(item["event"] == "model_call_completed" for item in activity)
        assert all("password" not in item and "prompt" not in item and "response" not in item
                   for item in activity)
        trace_dir = tmp_path / "agent_traces" / run_id
        assert {path.name for path in trace_dir.glob("*.md")} >= {
            "analyst.md", "architect.md", "developer.md", "verifier.md",
        }
        assert "Сырой ответ модели" in (trace_dir / "analyst.md").read_text(encoding="utf-8")
        assert "скомпилированный SQL" in (trace_dir / "developer.md").read_text(encoding="utf-8")
        assert "предложения и итог ремонта" in (trace_dir / "verifier.md").read_text(encoding="utf-8")
        assert done["verification_state"] == "verified"
        assert client.get(f"/api/runs/{run_id}/result").json()["rows"] == expected
        detail = client.get(f"/api/runs/{run_id}/detail").json()
        assert len(detail["versions"]) == len(detail["attempts"]) == 2
        assert detail["attempts"][0]["report"]["status"] == "violation"
        assert detail["attempts"][-1]["report"]["status"] == "passed"
        for suffix in ("spec.json", "report.json", "pipeline.sql", "result.csv"):
            response = client.get(f"/api/runs/{run_id}/{suffix}")
            assert response.status_code == 200
            assert "attachment" in response.headers["content-disposition"]
    with TestClient(create_app(tmp_path)) as reopened:
        assert reopened.get(f"/api/runs/{run_id}").json()["status"] == "completed"
        assert reopened.get(f"/api/runs/{run_id}/result").json()["rows"] == expected
        assert reopened.get(f"/api/runs/{run_id}/activity").json() == activity


def test_clarification_continues_same_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "Clarification"}).json()["id"]
        client.post(f"/api/projects/{project_id}/demo-sources")
        run = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": DemoMockProvider.AMBIGUOUS_TEXT,
            "source_ids": ["orders", "order_items"],
            "provider_mode": "mock", "defer_verification": True,
        })
        assert run.status_code == 202
        run_id = run.json()["id"]
        unclear = wait_status(client, run_id, {"needs_clarification", "failed"})
        assert unclear["status"] == "needs_clarification"
        assert unclear["requirements"]["clarifications"]
        answer = client.post(f"/api/runs/{run_id}/clarify", json={
            "task_text": DemoMockProvider.DEMO_TEXT})
        assert answer.status_code == 202
        clarified = wait_status(client, run_id, {"awaiting_confirmation", "failed"})
        assert clarified["status"] == "awaiting_confirmation", clarified
        assert clarified["id"] == run_id


def test_cancelled_work_cannot_publish_late_success(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    entered, release = Event(), Event()
    original = PipelineOrchestrator.run

    def delayed(self, *args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PipelineOrchestrator, "run", delayed)
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "Cancel test"}).json()["id"]
        client.post(f"/api/projects/{project_id}/demo-sources")
        created = client.post(f"/api/projects/{project_id}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT,
            "source_ids": ["orders", "order_items"], "provider_mode": "mock",
        })
        run_id = created.json()["id"]
        assert entered.wait(5)
        cancelled = client.post(f"/api/runs/{run_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        release.set()
        time.sleep(0.25)
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "cancelled"
        assert client.get(f"/api/runs/{run_id}/detail").status_code == 404


def test_real_mode_requires_configuration_and_mock_remains_available(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project_id = client.post("/api/projects", json={"name": "Provider modes"}).json()["id"]
        client.post(f"/api/projects/{project_id}/demo-sources")
        payload = {"task_text": DemoMockProvider.DEMO_TEXT,
                   "source_ids": ["orders", "order_items"],
                   "defer_verification": True}
        unavailable = client.post(f"/api/projects/{project_id}/runs", json={
            **payload, "provider_mode": "real"})
        assert unavailable.status_code == 503
        assert "not configured" in unavailable.json()["detail"]
        mock = client.post(f"/api/projects/{project_id}/runs", json={
            **payload, "provider_mode": "mock"})
        assert mock.status_code == 202
