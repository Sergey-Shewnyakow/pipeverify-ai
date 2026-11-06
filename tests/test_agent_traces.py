"""Local trace files contain the actual model exchange and measured metadata."""

from pathlib import Path
import time

import pytest
from fastapi.testclient import TestClient

from agents.provider import (CompletionRequest, DemoMockProvider, ProviderConfig,
                             ProviderError, ScriptedMockProvider)
from webapi.agent_traces import AgentTraceWriter, TracedProvider
from webapi.app import create_app
from webapi.storage import Store


def test_agent_file_records_event_request_response_and_tokens(tmp_path: Path) -> None:
    store = Store(tmp_path)
    project = store.create_project("Agent trace")
    run = store.create_run(project["id"], "Example task", ["orders"], "llm", None, 3)
    writer = AgentTraceWriter(tmp_path, run["id"])
    config = ProviderConfig(model="scripted-model")
    provider = TracedProvider(ScriptedMockProvider({"analyst": ['{"requirements": []}']}), writer)
    store.append_activity(run["id"], "analyst", "model_call_started", "Analysis started",
                          model="scripted-model")
    response = provider.complete(CompletionRequest(
        agent="analyst", system_prompt="Extract requirements",
        user_payload={"text": "Example task", "sources": [{"id": "orders"}]},
    ), config)
    store.append_activity(run["id"], "analyst", "model_call_completed",
                          "Analysis completed", model=response.model,
                          input_tokens=response.prompt_tokens,
                          output_tokens=response.completion_tokens)

    trace = writer.path("analyst").read_text(encoding="utf-8")
    assert "Analysis started" in trace
    assert "Extract requirements" in trace
    assert '"text": "Example task"' in trace
    assert '{"requirements": []}' in trace
    assert "Входные токены: 0" in trace
    assert "Выходные токены: 0" in trace
    assert "scripted-model" in trace
    assert "— запрос модели" in trace and "— ответ модели" in trace


def test_agent_file_records_provider_error_without_secret(tmp_path: Path) -> None:
    writer = AgentTraceWriter(tmp_path, "run_" + "a" * 32)
    provider = TracedProvider(ScriptedMockProvider({
        "verifier": [ProviderError("transport_error", "private endpoint detail")],
    }), writer)
    config = ProviderConfig(model="scripted-model", api_key="private-token")
    with pytest.raises(ProviderError, match="private endpoint detail"):
        provider.complete(CompletionRequest(agent="verifier", system_prompt="Diagnose",
                                            user_payload={"check_ids": ["paid_revenue:paid_filter"]}),
                          config)
    trace = writer.path("verifier").read_text(encoding="utf-8")
    assert "transport_error" in trace
    assert "private-token" not in trace
    assert "private endpoint detail" not in trace


def test_mock_trace_does_not_claim_real_model(tmp_path: Path) -> None:
    writer = AgentTraceWriter(tmp_path, "run_" + "b" * 32)
    provider = TracedProvider(DemoMockProvider(), writer)
    config = ProviderConfig(model="mock-v1")
    provider.complete(CompletionRequest(agent="analyst", system_prompt="Analyze",
                                        user_payload={"text": DemoMockProvider.DEMO_TEXT}),
                      config)
    assert "Провайдер: mock" in writer.path("analyst").read_text(encoding="utf-8")


def test_web_analysis_writes_agent_file_without_exposing_prompt_in_api(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    examples = Path(__file__).resolve().parents[1] / "examples"
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": "Trace example"}).json()
        sources = []
        for filename in ("orders.csv", "order_items.csv"):
            response = client.put(
                f"/api/projects/{project['id']}/sources/{filename}",
                content=(examples / filename).read_bytes(),
                headers={"content-type": "text/csv"},
            )
            assert response.status_code == 201
            sources.append(response.json()["id"])
        created = client.post(f"/api/projects/{project['id']}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT, "source_ids": sources,
            "provider_mode": "mock", "defer_verification": True,
        })
        assert created.status_code == 202
        run_id = created.json()["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = client.get(f"/api/runs/{run_id}").json()
            if state["status"] != "running" and state["status"] != "queued":
                break
            time.sleep(0.05)
        assert state["status"] == "awaiting_confirmation", state
        trace = (tmp_path / "agent_traces" / run_id / "analyst.md").read_text(encoding="utf-8")
        assert DemoMockProvider.DEMO_TEXT in trace
        assert "Сырой ответ модели" in trace
        assert "извлечённые требования" in trace
        assert "system_prompt" not in client.get(f"/api/runs/{run_id}/activity").text
