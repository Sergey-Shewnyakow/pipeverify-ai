"""User-guide CSV files must work through the same API flow as the browser."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agents.provider import DemoMockProvider
from webapi.app import create_app


DATA = Path(__file__).resolve().parents[1] / "examples" / "web_upload"


def _wait(client: TestClient, run_id: str, statuses: set[str]) -> dict:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        state = response.json()
        if state["status"] in statuses:
            return state
        time.sleep(0.05)
    raise AssertionError(f"run did not reach {statuses}: {state}")


@pytest.mark.parametrize("scenario,files,task,fault,expected,contract", [
    (
        "revenue", ("orders.csv", "order_items.csv"), DemoMockProvider.DEMO_TEXT,
        "missing_filter",
        [{"customer_id": 1, "revenue": "4000.00"},
         {"customer_id": 2, "revenue": "600.00"}],
        "paid_revenue",
    ),
    (
        "stock", ("products.csv", "stock_movements.csv"), DemoMockProvider.STOCK_TEXT,
        "wrong_sign",
        [{"product_id": 11, "product_name": "Phone", "balance": 19},
         {"product_id": 12, "product_name": "Laptop", "balance": 7},
         {"product_id": 13, "product_name": "Cable", "balance": 5},
         {"product_id": 14, "product_name": "Mouse", "balance": 0}],
        "stock_balance",
    ),
])
def test_uploaded_guide_data_verify_and_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
    files: tuple[str, str], task: str, fault: str,
    expected: list[dict], contract: str,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": f"Guide {scenario}"})
        assert project.status_code == 201
        project_id = project.json()["id"]
        for file in files:
            response = client.put(
                f"/api/projects/{project_id}/sources/{file}",
                content=(DATA / scenario / file).read_bytes(),
                headers={"content-type": "text/csv"},
            )
            assert response.status_code == 201, response.text
            preview = client.get(
                f"/api/projects/{project_id}/sources/{response.json()['id']}/preview"
            )
            assert preview.status_code == 200 and preview.json()["columns"]

        for injected_fault in (None, fault):
            response = client.post(f"/api/projects/{project_id}/runs", json={
                "task_text": task,
                "source_ids": [file[:-4] for file in files],
                "provider_mode": "mock",
                "demo_fault": injected_fault,
                "defer_verification": True,
            })
            assert response.status_code == 202, response.text
            run_id = response.json()["id"]
            assert _wait(client, run_id, {"awaiting_confirmation", "failed"})["status"] == "awaiting_confirmation"
            revision = client.get(f"/api/runs/{run_id}").json()["contract_review"]["revision"]
            assert client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}, json={"revision": revision, "accept": True}).status_code == 202
            assert _wait(client, run_id, {"ready_for_verification", "failed"})["status"] == "ready_for_verification"
            assert client.post(f"/api/runs/{run_id}/verify", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}).status_code == 202
            state = _wait(client, run_id, {"completed", "verification_failed", "failed"})
            if injected_fault is None:
                assert state["status"] == "completed", state
                assert client.get(f"/api/runs/{run_id}/result").json()["rows"] == expected
                continue

            assert state["status"] == "verification_failed", state
            report = client.get(f"/api/runs/{run_id}/report").json()
            assert any(check["contract_id"] == contract and check["status"] == "violation"
                       for check in report["checks"])
            assert client.post(f"/api/runs/{run_id}/repair", headers={"X-Run-Version": str(client.get(f"/api/runs/{run_id}").json()["run_version"])}).status_code == 202
            repaired = _wait(client, run_id, {"completed", "failed", "repair_refused"})
            assert repaired["status"] == "completed", repaired
            assert client.get(f"/api/runs/{run_id}/result").json()["rows"] == expected
            detail = client.get(f"/api/runs/{run_id}/detail").json()
            assert len(detail["versions"]) == 2
            assert detail["attempts"][-1]["report"]["status"] == "passed"
