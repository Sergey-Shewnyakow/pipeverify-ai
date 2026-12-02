"""The monitoring API exposes paired messages, not raw trace files or credentials."""
import json
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from agents.provider import CompletionRequest, CompletionResponse, ProviderConfig, ProviderError
from webapi.agent_traces import AgentTraceWriter, TracedProvider
from webapi.app import create_app
from webapi.llm_calls import read_calls


def configured_app(tmp_path):
    app = create_app(tmp_path)
    project = app.state.store.create_project("LLM monitoring")
    run = app.state.store.create_run(project["id"], "Compute revenue", ["orders"], "llm", None, 3)
    app.state.store.update_run(run["id"], status="running", phase="analyst")
    return app, run


def test_request_visible_before_reply_and_survives_reload(tmp_path):
    app, run = configured_app(tmp_path)
    entered, finish = Event(), Event()
    class BlockingProvider:
        def complete(self, request, config):
            entered.set()
            assert finish.wait(10)
            return CompletionResponse(content='{"answer":"ready"}', model="local-model", prompt_tokens=42, completion_tokens=7)
    provider = TracedProvider(BlockingProvider(), AgentTraceWriter(tmp_path, run["id"]))
    thread = Thread(target=lambda: provider.complete(
        CompletionRequest(agent="analyst", system_prompt="Extract explicit rules", user_payload={"text": "Compute revenue"}),
        ProviderConfig(provider="mock", model="local-model")))
    with TestClient(app) as client:
        thread.start()
        try:
            assert entered.wait(5)
            response = client.get(f"/api/runs/{run['id']}/llm-calls")
            assert response.status_code == 200
            pending = response.json()
            assert len(pending) == 1 and pending[0]["status"] == "pending"
            assert pending[0]["user_payload"] == {"text": "Compute revenue"}
            assert pending[0]["response"] is None
        finally:
            finish.set()
            thread.join(timeout=10)
        completed = client.get(f"/api/runs/{run['id']}/llm-calls").json()
        assert len(completed) == 1 and completed[0]["id"] == pending[0]["id"]
        assert completed[0]["status"] == "completed" and completed[0]["response"] == '{"answer":"ready"}'
        assert completed[0]["input_tokens"] == 42 and completed[0]["output_tokens"] == 7
    with TestClient(create_app(tmp_path)) as client:
        assert client.get(f"/api/runs/{run['id']}/llm-calls").json() == completed
        assert client.get('/api/runs/run_' + '0' * 32 + '/llm-calls').status_code == 404


def test_transport_errors_and_interrupted_requests(tmp_path):
    app, run = configured_app(tmp_path)
    writer = AgentTraceWriter(tmp_path, run["id"])
    config = ProviderConfig(provider="mock", model="local-model")
    class FailedProvider:
        def complete(self, *_):
            raise ProviderError("model_timeout", "A transport failed")
    with pytest.raises(ProviderError):
        TracedProvider(FailedProvider(), writer).complete(
            CompletionRequest(agent="architect", system_prompt="Build DAG", user_payload={}), config)
    pending = writer.request(CompletionRequest(agent="verifier", system_prompt="Diagnose", user_payload={}), config)
    app.state.store.update_run(run["id"], status="cancelled")
    with TestClient(app) as client:
        calls = client.get(f"/api/runs/{run['id']}/llm-calls").json()
    assert next(c for c in calls if c["id"] == pending)["status"] == "interrupted"
    error = next(c for c in calls if c["agent"] == "architect")
    assert error["status"] == "failed" and error["error_code"] == "model_timeout"


def test_credentials_redacted_and_models_still_receive_original_input(tmp_path):
    _, run = configured_app(tmp_path)
    writer = AgentTraceWriter(tmp_path, run["id"])
    secret = "private-config-credential-123"
    config = ProviderConfig(provider="openai_compatible", model="local-model", api_key=secret,
                            endpoint="http://127.0.0.1:11434/v1/chat/completions")
    payload = {"text": "Do a task", "nested": {"password": "hidden-database-pass", "token": "hidden-access"}}
    class EchoProvider:
        def complete(self, request, config):
            assert request.user_payload == payload
            return CompletionResponse(content=f'{{"api_key":"{secret}","message":"ok"}}', model="local-model")
    TracedProvider(EchoProvider(), writer).complete(
        CompletionRequest(agent="developer", system_prompt=f"Instruction {secret}", user_payload=payload), config)
    calls = read_calls(tmp_path, run["id"], active=False)
    serialized = json.dumps(calls, ensure_ascii=False)
    assert all(value not in serialized for value in (secret, "hidden-database-pass", "hidden-access"))
    assert "[скрыто]" in serialized
    assert payload["nested"]["password"] == "hidden-database-pass"


def test_legacy_markdown_history_pending_empty_reply_and_corrupt_file(tmp_path):
    _, run = configured_app(tmp_path)
    writer = AgentTraceWriter(tmp_path, run["id"])
    config = ProviderConfig(provider="mock", model="legacy-model")
    first = writer.request(CompletionRequest(agent="analyst", system_prompt="old instruction", user_payload={"text": "old question"}), config)
    writer.response("analyst", first, CompletionResponse(content="", model="legacy-model"), 12)
    second = writer.request(CompletionRequest(agent="analyst", system_prompt="retry", user_payload={"text": "next"}), config)
    # A legacy run has only Markdown; keep both calls in that representation.
    for path in (writer.directory / "calls").glob("*.json"):
        path.unlink()
    (writer.directory / "calls" / "0123456789ab.json").write_text('{"incomplete":', encoding="utf8")
    (writer.directory / "calls" / "0123456789ac.json").write_text('{"id":"0123456789ac","agent":"analyst"}', encoding="utf8")
    calls = read_calls(tmp_path, run["id"], active=True)
    assert len(calls) == 2 and all(c["legacy"] for c in calls)
    assert next(c for c in calls if c["id"] == first)["response"] == ""
    assert next(c for c in calls if c["id"] == first)["status"] == "completed"
    assert next(c for c in calls if c["id"] == second)["status"] == "pending"
    with pytest.raises(ValueError):
        read_calls(tmp_path, "../../secrets", active=False)
    with pytest.raises(ValueError):
        writer.response("analyst", "../../secrets", CompletionResponse(content="bad", model="bad"), 1)
