"""Per-run selection, isolation, saved routing and legacy run compatibility."""
import importlib
import json
import os

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agents.provider import CompletionResponse, DemoMockProvider, ProviderConfig, ProviderError
from backend.demo import demo_pipeline
from tests.test_agents import compact_plan_payload
from tests.test_web_flow import wait_status
from webapi.app import create_app
from webapi.storage import Store


@pytest.fixture(autouse=True)
def configured_models(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    for key in list(os.environ):
        if key.startswith(("LLM_", "DEEPSEEK_", "QWEN_", "PIPEVERIFY_LLM_", "PIPEVERIFY_DEEPSEEK_")) or key == "OPENAI_API_KEY":
            monkeypatch.delenv(key)
    for key, value in {
        "LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "pipeverify-qwen3:4b",
        "LLM_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions", "LLM_API_KEY": "local-test-key",
        "LLM_FALLBACK_ENABLED": "true", "LLM_MAX_TOTAL_TOKENS": "200000",
        "DEEPSEEK_API_KEY": "cloud-test-key", "DEEPSEEK_MODEL": "deepseek-v4.1-flash",
        "DEEPSEEK_ENDPOINT": "https://ai.ultraapi.workers.dev/v1/chat/completions",
    }.items():
        monkeypatch.setenv(key, value)


def test_qwen_works_without_cloud_key_and_never_uses_cloud(monkeypatch):
    from agents.provider import CompletionRequest, MeteredProvider
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    config = ProviderConfig.from_env(profile="qwen")
    assert config.provider == "openai_compatible" and config.fallback is None
    calls = []

    class FailedLocal:
        def complete(self, request, config):
            calls.append(config.provider)
            raise ProviderError("transport_error", "offline", retryable=True)

    with pytest.raises(ProviderError):
        MeteredProvider(FailedLocal(), config).complete(CompletionRequest("analyst", "JSON", {}))
    assert calls == ["openai_compatible"]
    with pytest.raises(ValidationError):
        ProviderConfig.from_env(profile="hybrid")


def test_deepseek_works_without_local_configuration(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.delenv("LLM_MODEL")
    monkeypatch.delenv("LLM_ENDPOINT")
    monkeypatch.delenv("LLM_API_KEY")
    config = ProviderConfig.from_env(profile="deepseek")
    assert config.provider == "deepseek" and config.fallback is None
    assert config.model == "deepseek-v4.1-flash"


def test_named_qwen_profile_works_when_default_provider_is_deepseek(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("QWEN_MODEL", "pipeverify-qwen3:4b")
    assert ProviderConfig.from_env(profile="qwen").model == "pipeverify-qwen3:4b"
    monkeypatch.setenv("QWEN_ENDPOINT", "https://remote.test/v1/chat/completions")
    with pytest.raises(ValueError, match="local endpoint"):
        ProviderConfig.from_env(profile="qwen")


@pytest.mark.parametrize("mode", ["qwen", "deepseek", "hybrid"])
@pytest.mark.parametrize("fault", [False, True])
def test_selected_mode_survives_reload_and_verifies_correct_and_faulty_pipeline(tmp_path, monkeypatch, mode, fault):
    api_module = importlib.import_module("webapi.app")
    calls = []
    plan = compact_plan_payload()
    if fault:
        spec = demo_pipeline(include_paid_filter=False)
        plan["operations"] = [{key: value for key, value in operation.model_dump(mode="json").items()
                               if key != "output_schema"} for operation in spec.operations]
    repair = {"based_on_check_id": "paid_revenue:paid_filter", "requirement_ids": ["paid_only"],
              "explanation": "Restore the confirmed paid filter before the join.",
              "patch": {"kind": "insert_filter", "join_id": "joined_items", "column": "status",
                        "equals": "paid", "requirement_id": "paid_only"}}

    class Responses:
        def complete(self, request, config):
            calls.append((request.agent, config.provider))
            if mode == "hybrid" and request.agent == "architect" and config.provider != "deepseek":
                raise ProviderError("transport_error", "synthetic outage", retryable=True)
            if request.agent == "analyst":
                content = DemoMockProvider().complete(request, ProviderConfig(provider="mock", model="mock")).content
            else:
                content = json.dumps({"architect": plan,
                                      "developer": {"feasible": True, "implementation_notes": [], "clarifications": []},
                                      "verifier": repair}[request.agent])
            return CompletionResponse(content, config.model, 12, 8)

    monkeypatch.setattr(api_module, "provider_from_config", lambda _: Responses())
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": "LLM selection"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        response = client.post(f"/api/projects/{project}/runs", json={
            "task_text": DemoMockProvider.DEMO_TEXT, "source_ids": ["orders", "order_items"],
            "provider_mode": "real", "llm_mode": mode, "defer_verification": True})
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        pending = wait_status(client, run_id, {"awaiting_confirmation", "failed"})
        assert pending["status"] == "awaiting_confirmation" and pending["llm_mode"] == mode
        assert [role for role, _ in calls] == ["analyst"]
        record = client.app.state.store.get_run(run_id)
        saved = json.loads(record["limits_json"])
        assert "cloud-test-key" not in record["limits_json"] and "local-test-key" not in record["limits_json"]
        assert bool(saved["fallback"]) == (mode == "hybrid")
    # Changing the default policy must not change the explicitly selected run mode.
    monkeypatch.setenv("LLM_FALLBACK_ENABLED", "false")
    with TestClient(create_app(tmp_path)) as client:
        current = client.get(f"/api/runs/{run_id}").json()
        assert current["llm_mode"] == mode
        response = client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(current["run_version"])},
                               json={"revision": current["contract_review"]["revision"], "accept": True})
        assert response.status_code == 202, response.text
        ready = wait_status(client, run_id, {"ready_for_verification", "failed"})
        assert ready["status"] == "ready_for_verification", ready
        client.post(f"/api/runs/{run_id}/verify", headers={"X-Run-Version": str(ready["run_version"])})
        checked = wait_status(client, run_id, {"completed", "verification_failed", "failed"})
        if fault:
            assert checked["status"] == "verification_failed", checked
            client.post(f"/api/runs/{run_id}/repair", headers={"X-Run-Version": str(checked["run_version"])})
            checked = wait_status(client, run_id, {"completed", "failed", "repair_refused"})
        assert checked["status"] == "completed", checked
        if mode == "qwen":
            assert all(provider == "openai_compatible" for _, provider in calls)
        elif mode == "deepseek":
            assert all(provider == "deepseek" for _, provider in calls)
        else:
            assert ("architect", "openai_compatible") in calls and ("architect", "deepseek") in calls
        assert checked["llm_mode"] == mode


def test_capabilities_modes_are_independent_and_mock_rejects_llm_choice(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    with TestClient(create_app(tmp_path)) as client:
        caps = client.get("/api/capabilities").json()
        assert caps["llm_modes"] == {"qwen": True, "deepseek": False, "hybrid": False}
        project = client.post("/api/projects", json={"name": "Mode validation"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        base = {"task_text": DemoMockProvider.DEMO_TEXT, "source_ids": ["orders", "order_items"]}
        assert client.post(f"/api/projects/{project}/runs", json={**base, "provider_mode": "mock", "llm_mode": "deepseek"}).status_code == 422
        assert client.post(f"/api/projects/{project}/runs", json={**base, "provider_mode": "real", "llm_mode": "deepseek"}).status_code == 503
        assert client.post(f"/api/projects/{project}/runs", json={**base, "llm_mode": "invalid"}).status_code == 422


def test_legacy_run_without_selection_remains_readable(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("Legacy")
    run = store.create_run(project["id"], "Task", ["orders"], "llm", None, 3)
    with store.connection() as connection:
        connection.execute("ALTER TABLE runs DROP COLUMN llm_mode")
    reloaded = Store(tmp_path).get_run(run["id"])
    assert reloaded["llm_mode"] is None and reloaded["limits_json"] is None
