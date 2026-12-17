"""DeepSeek transport, bounded routing and disclosure checks; no network or billing."""
from __future__ import annotations

import json
import os
import urllib.error
from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agents.developer import PipelineDeveloper
from agents.models import ConfirmedRequirements, ContractDecision, ProviderStats
from agents.orchestrator import PipelineOrchestrator
from agents.provider import (
    CompletionRequest, CompletionResponse, DemoMockProvider, MeteredProvider,
    OpenAICompatibleProvider, ProviderConfig, ProviderError, provider_from_config,
)
from agents.workflow import AgentWorkflow
from backend.demo import demo_pipeline
from tests.test_agents import analyzed, compact_plan_payload
from webapi.agent_traces import AgentTraceWriter, TracedProvider
from webapi.llm_calls import read_calls


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    for key in list(os.environ):
        if key.startswith(("LLM_", "DEEPSEEK_", "PIPEVERIFY_LLM_", "PIPEVERIFY_DEEPSEEK_")) or key == "OPENAI_API_KEY":
            monkeypatch.delenv(key)


def cloud(**updates):
    return ProviderConfig(**({"provider": "deepseek", "api_key": "cloud-test-secret"} | updates))


def hybrid(**updates):
    values = dict(provider="openai_compatible", model="local-model",
                  endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key="local-test-secret",
                  input_cost_per_million_tokens="0", output_cost_per_million_tokens="0",
                  max_cost_usd="0.10", fallback=cloud())
    return ProviderConfig(**(values | updates))


def request(agent="analyst", **payload):
    return CompletionRequest(agent=agent, system_prompt="Return one JSON object.", user_payload=payload)


class Script:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def complete(self, req, config):
        self.calls.append((req, config))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return CompletionResponse(content=answer, model=config.model, prompt_tokens=12, completion_tokens=8)


def document(content='{"ok":true}', **updates):
    return {"model": "deepseek-flash", "choices": [{"message": {"content": content},
            "finish_reason": "stop"}], "usage": {"prompt_tokens": 30, "completion_tokens": 10}} | updates


def stub_http(monkeypatch, response):
    calls = []

    def open_request(req, timeout):
        calls.append((req, timeout))
        if isinstance(response, Exception):
            raise response
        return BytesIO(json.dumps(response).encode())

    monkeypatch.setattr("urllib.request.urlopen", open_request)
    return calls


def test_mock_needs_no_deepseek_key_and_has_no_fallback(monkeypatch):
    config = ProviderConfig.from_env()
    assert config.provider == "mock" and config.fallback is None
    assert config.api_key is None


def test_manual_cloud_ignores_stale_local_model_and_credentials(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "local-stale-model")
    monkeypatch.setenv("LLM_API_KEY", "local-only-key")
    monkeypatch.setenv("LLM_ENDPOINT", "http://127.0.0.1:11434/v1/chat/completions")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "cloud-test-secret")
    config = ProviderConfig.from_env()
    assert config.model == "deepseek-flash" and config.api_key.get_secret_value() == "cloud-test-secret"
    assert config.endpoint == "https://api.deepseek.com/chat/completions"
    assert config.json_mode and config.token_parameter == "max_tokens"
    assert config.thinking == "disabled" and config.max_cost_usd == Decimal("0.10")


def test_fallback_is_opt_in_and_requires_its_own_key(monkeypatch):
    for key, value in {"LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "local-model",
                       "LLM_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions",
                       "LLM_API_KEY": "local-only-key"}.items():
        monkeypatch.setenv(key, value)
    assert ProviderConfig.from_env().fallback is None
    monkeypatch.setenv("LLM_FALLBACK_ENABLED", "true")
    with pytest.raises(ValidationError, match="API key") as issue:
        ProviderConfig.from_env()
    assert "local-only-key" not in str(issue.value)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "cloud-test-secret")
    config = ProviderConfig.from_env()
    assert config.fallback.model == "deepseek-flash"
    assert config.input_cost_per_million_tokens == 0
    assert config.max_cost_usd == Decimal("0.10")


@pytest.mark.parametrize("endpoint", ["https://evil.test/chat/completions", "http://api.deepseek.com/chat/completions",
    "https://api.deepseek.com/chat/completions?key=secret", "https://user:secret@api.deepseek.com/chat/completions"])
def test_cloud_key_can_only_go_to_approved_endpoint(endpoint):
    with pytest.raises(ValidationError):
        cloud(endpoint=endpoint)


def test_cloud_http_shape_without_network(monkeypatch):
    calls = stub_http(monkeypatch, document())
    config = cloud(max_cost_usd="0.10")
    result = MeteredProvider(provider_from_config(config), config).complete(request(text="Synthetic task"))
    req, timeout = calls[0]
    body = json.loads(req.data)
    assert req.full_url == "https://api.deepseek.com/chat/completions"
    assert req.headers["Authorization"] == "Bearer cloud-test-secret"
    assert body["thinking"] == {"type": "disabled"}
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 8000 and "max_completion_tokens" not in body
    assert "cloud-test-secret" not in req.data.decode()
    assert result.prompt_tokens == 30 and timeout <= 90


def test_ultraapi_profile_from_environment_for_direct_and_fallback(monkeypatch):
    settings = {
        "LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "local-model",
        "LLM_API_KEY": "local-key", "LLM_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions",
        "LLM_FALLBACK_ENABLED": "true", "DEEPSEEK_API_KEY": "gateway-key",
        "DEEPSEEK_ENDPOINT": "https://ai.ultraapi.workers.dev/v1/chat/completions",
        "DEEPSEEK_MODEL": "deepseek-v4.1-flash",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    configured = ProviderConfig.from_env()
    direct = ProviderConfig.from_env(profile="deepseek")
    assert configured.provider == "openai_compatible"
    assert configured.fallback.endpoint == direct.endpoint == settings["DEEPSEEK_ENDPOINT"]
    assert configured.fallback.model == direct.model == "deepseek-v4.1-flash"
    assert direct.api_key.get_secret_value() == "gateway-key"
    restored = configured.restore_settings(configured.budget_settings())
    assert restored.fallback.endpoint == direct.endpoint
    assert "gateway-key" not in json.dumps(configured.budget_settings())


def test_ultraapi_transport_preserves_privacy_and_identifies_application(monkeypatch):
    calls = stub_http(monkeypatch, document(model="deepseek-v4.1-flash"))
    config = cloud(endpoint="https://ai.ultraapi.workers.dev/v1/chat/completions", model="deepseek-v4.1-flash")
    meter = MeteredProvider(provider_from_config(config), config)
    response = meter.complete(request(text="Synthetic task", previous_response="local-only feedback"))
    req, _ = calls[0]
    body = json.loads(req.data)
    assert req.full_url == config.endpoint
    assert req.get_header("User-agent") == "PipeVerify/0.1"
    assert body["model"] == "deepseek-v4.1-flash"
    assert "local-only feedback" not in req.data.decode()
    assert response.prompt_tokens == 30
    with pytest.raises(ProviderError):
        meter.complete(request(text="Task", rows=[{"private": "private row"}]))
    assert len(calls) == 1


@pytest.mark.parametrize("endpoint", [
    "http://ai.ultraapi.workers.dev/v1/chat/completions",
    "https://ai.ultraapi.workers.dev.evil.test/v1/chat/completions",
    "https://ai.ultraapi.workers.dev/v1/usage",
    "https://ai.ultraapi.workers.dev/v1/chat/completions?key=secret",
])
def test_ultraapi_rejects_unapproved_endpoint_variants(endpoint):
    with pytest.raises(ValidationError):
        cloud(endpoint=endpoint)


def test_resume_cannot_send_gateway_key_to_another_endpoint():
    gateway = hybrid(fallback=cloud(endpoint="https://ai.ultraapi.workers.dev/v1/chat/completions"))
    with pytest.raises(ValueError, match="original"):
        hybrid().restore_settings(gateway.budget_settings())


@pytest.mark.parametrize("content,finish,code", [
    ("   ", "stop", "invalid_provider_response"),
    ("broken", "stop", "invalid_provider_response"),
    ("[]", "stop", "invalid_provider_response"),
    ('{"ok":true}', "length", "incomplete_response"),
    ('{"ok":true}', "content_filter", "incomplete_response"),
    ('{"ok":true}', None, "invalid_provider_response"),
])
def test_invalid_or_incomplete_cloud_answer_is_not_success(monkeypatch, content, finish, code):
    response = document(content)
    response["choices"][0]["finish_reason"] = finish
    stub_http(monkeypatch, response)
    meter = MeteredProvider(OpenAICompatibleProvider(), cloud(max_cost_usd="0.10"))
    with pytest.raises(ProviderError) as issue:
        meter.complete(request(text="Synthetic"))
    assert issue.value.code == code
    assert meter.stats.errors == 1
    assert (meter.stats.prompt_tokens, meter.stats.completion_tokens) == (30, 10)
    assert meter.stats.cost_usd == Decimal("0.000021")


@pytest.mark.parametrize("status,retryable", [(401, False), (402, False), (429, True), (500, True)])
def test_http_errors_are_sanitized(monkeypatch, status, retryable):
    error = urllib.error.HTTPError("https://api.deepseek.com/chat/completions", status,
                                 "cloud-test-secret", {}, BytesIO(b"private body"))
    stub_http(monkeypatch, error)
    with pytest.raises(ProviderError) as issue:
        OpenAICompatibleProvider().complete(request(), cloud())
    assert issue.value.retryable == retryable
    assert "secret" not in str(issue.value) and "private" not in str(issue.value)


@pytest.mark.parametrize("error", [ProviderError("transport_error", "offline", retryable=True),
    ProviderError("incomplete_response", "cut off"), ProviderError("invalid_provider_response", "bad JSON"),
    ProviderError("api_error", "HTTP 429", retryable=True)])
def test_transport_fallback_is_per_role_and_persisted(error):
    provider = Script([error, '{"ok":true}', '{"ok":true}', '{"ok":true}'])
    meter = MeteredProvider(provider, hybrid())
    meter.complete(request(text="Task"))
    saved = ProviderStats.model_validate_json(meter.snapshot().model_dump_json())
    restored = MeteredProvider(provider, hybrid())
    restored.restore(saved)
    restored.complete(request(text="Task"))
    restored.complete(request("developer"))
    assert [cfg.provider for _, cfg in provider.calls] == ["openai_compatible", "deepseek", "deepseek", "openai_compatible"]
    assert restored.stats.requests == 4
    assert restored.stats.calls[1].fallback_reason == error.code
    assert restored.stats.calls[1].provider == "deepseek"
    assert restored.stats.fallback_routes == {"analyst": error.code}


@pytest.mark.parametrize("code", ["configuration", "input_limit", "request_limit", "time_limit", "token_limit",
                                   "cost_limit", "external_payload_rejected", "unexpected_provider_error"])
def test_limits_and_configuration_errors_never_trigger_cloud(code):
    provider = Script([ProviderError(code, "stop")])
    meter = MeteredProvider(provider, hybrid())
    with pytest.raises(ProviderError):
        meter.complete(request())
    assert len(provider.calls) == 1 and not meter.stats.fallback_routes


def test_cloud_failure_does_not_loop_and_reserves_unknown_billable_usage():
    provider = Script([ProviderError("transport_error", "local offline"), ProviderError("transport_error", "cloud timeout")])
    meter = MeteredProvider(provider, hybrid())
    with pytest.raises(ProviderError):
        meter.complete(request(text="Task"))
    assert len(provider.calls) == 2 and meter.stats.requests == 2
    assert meter.stats.calls[-1].usage_estimated
    assert meter.stats.cost_usd > 0


@pytest.mark.parametrize("limits,code", [({"max_requests": 1}, "request_limit"),
    ({"max_total_tokens": 300}, "token_limit"), ({"max_cost_usd": "0.000001"}, "cost_limit")])
def test_fallback_cannot_reset_global_budget(limits, code):
    provider = Script([ProviderError("transport_error", "offline", prompt_tokens=12, completion_tokens=8)])
    meter = MeteredProvider(provider, hybrid(**limits))
    with pytest.raises(ProviderError) as issue:
        meter.complete(request(text="Task"))
    assert issue.value.code == code
    assert len(provider.calls) == 1


def test_checkpoint_settings_never_save_keys_and_restore_profiles_and_limits():
    original = hybrid(max_requests=5)
    settings = original.budget_settings()
    encoded = json.dumps(settings)
    assert "cloud-test-secret" not in encoded and "local-test-secret" not in encoded
    assert "api_key" not in encoded
    current = hybrid(max_requests=100, fallback=cloud(api_key="rotated-secret", max_output_tokens=999))
    restored = current.restore_settings(settings)
    assert restored.max_requests == 5 and restored.fallback.max_output_tokens == 8000
    assert restored.fallback.api_key.get_secret_value() == "rotated-secret"
    assert hybrid().restore_settings({"max_requests": 3}).fallback is None  # old checkpoints stay local
    with pytest.raises(ValueError, match="original"):
        hybrid(fallback=cloud(model="other-model")).restore_settings(settings)


def test_legacy_budget_restore_does_not_enable_a_new_cloud_route():
    config = hybrid().restore_settings({"max_requests": 2})
    assert config.fallback is None


def test_privacy_rejects_rows_and_removes_raw_local_validation_feedback():
    provider = Script(['{"ok":true}'])
    meter = MeteredProvider(provider, cloud())
    with pytest.raises(ProviderError, match="unsupported context"):
        meter.complete(request(text="Task", rows=[{"private": "do not send"}]))
    assert not provider.calls
    meter.complete(request(text="Task", previous_response="private local response",
                           validation_errors=[{"input": "private local rows"}]))
    assert provider.calls[0][0].user_payload == {"text": "Task"}


def test_nested_metadata_cannot_carry_rows():
    provider = Script([])
    with pytest.raises(ProviderError, match="table contents"):
        MeteredProvider(provider, cloud()).complete(request(sources=[{"rows": ["private"]}]))
    assert not provider.calls


def test_architect_retries_locally_then_uses_cloud_with_original_task_context():
    _, pending = analyzed()
    invalid = deepcopy(compact_plan_payload())
    invalid["operations"][0]["kind"] = "python"
    provider = Script([json.dumps(invalid), json.dumps(invalid), json.dumps(compact_plan_payload())])
    workflow = AgentWorkflow(hybrid(), provider)
    result = workflow.design(ConfirmedRequirements(specification=pending.requirements, confirmed_by="user"))
    assert result.status == "ready", result.errors
    assert [cfg.provider for _, cfg in provider.calls] == ["openai_compatible", "openai_compatible", "deepseek"]
    assert set(provider.calls[-1][0].user_payload) == {"confirmed_requirements"}
    assert result.proposal.pipeline.contracts == []


def test_developer_retries_invalid_structure_then_uses_cloud():
    provider = Script(['{}', '{}', '{"feasible":true,"implementation_notes":[],"clarifications":[]}'])
    result = PipelineDeveloper(MeteredProvider(provider, hybrid())).compile(demo_pipeline())
    assert result.status == "compiled"
    assert [cfg.provider for _, cfg in provider.calls] == ["openai_compatible", "openai_compatible", "deepseek"]


def test_analyst_retries_invalid_schema_then_uses_cloud():
    answer = DemoMockProvider().complete(request(text=DemoMockProvider.DEMO_TEXT),
                                        ProviderConfig(provider="mock", model="mock")).content
    provider = Script(['{}', '{}', answer])
    outcome = AgentWorkflow(hybrid(), provider).analyze("task", DemoMockProvider.DEMO_TEXT, demo_pipeline().sources)
    assert outcome.status == "awaiting_confirmation", outcome.errors
    assert [cfg.provider for _, cfg in provider.calls] == ["openai_compatible", "openai_compatible", "deepseek"]


def test_schema_failure_on_cloud_is_bounded():
    provider = Script(['{}', '{}', '{}'])
    with pytest.raises(ValidationError):
        PipelineDeveloper(MeteredProvider(provider, hybrid())).compile(demo_pipeline())
    assert len(provider.calls) == 3


def test_transport_fallback_then_schema_failure_does_not_repeat_cloud():
    provider = Script([ProviderError("transport_error", "offline"), '{}'])
    with pytest.raises(ValidationError):
        PipelineDeveloper(MeteredProvider(provider, hybrid())).compile(demo_pipeline())
    assert len(provider.calls) == 2


def test_nonretryable_authentication_failure_does_not_use_fallback():
    provider = Script([ProviderError("api_error", "HTTP 401", retryable=False)])
    with pytest.raises(ProviderError):
        MeteredProvider(provider, hybrid()).complete(request())
    assert len(provider.calls) == 1


def test_time_budget_cannot_be_reset_on_restore():
    provider = Script([])
    meter = MeteredProvider(provider, hybrid(max_elapsed_seconds=1))
    meter.restore(ProviderStats(requests=1, active_seconds=2))
    with pytest.raises(ProviderError) as issue:
        meter.complete(request())
    assert issue.value.code == "time_limit" and not provider.calls


def test_disabled_fallback_cannot_silently_resume_a_cloud_route():
    config = hybrid().model_copy(update={"fallback": None})
    with pytest.raises(ValueError, match="original"):
        MeteredProvider(Script([]), config).restore(ProviderStats(fallback_routes={"analyst": "transport_error"}))


def test_missing_usage_keeps_conservative_reservation(monkeypatch):
    stub_http(monkeypatch, document(usage={"prompt_tokens": 30}))
    meter = MeteredProvider(OpenAICompatibleProvider(), cloud(max_cost_usd="0.10"))
    with pytest.raises(ProviderError) as issue:
        meter.complete(request(text="Task"))
    assert issue.value.code == "usage_unavailable"
    assert meter.stats.prompt_tokens == 30
    assert meter.stats.completion_tokens == 8000
    assert meter.stats.calls[-1].usage_estimated


def test_configuration_check_has_no_network_or_secret_output(monkeypatch, capsys):
    from agents.check_deepseek import main
    monkeypatch.setenv("DEEPSEEK_API_KEY", "cloud-test-secret")
    calls = stub_http(monkeypatch, document())
    assert main([]) == 0 and not calls
    assert "cloud-test-secret" not in capsys.readouterr().out
    assert main(["--live"]) == 0 and len(calls) == 1
    assert "cloud-test-secret" not in capsys.readouterr().out


def test_launcher_direct_cloud_does_not_require_ollama(monkeypatch):
    from scripts import start_local
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setattr(start_local, "node_executable", lambda: "node-test")
    monkeypatch.setattr(start_local.shutil, "which", lambda _: None)
    original = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: False if str(path).lower().endswith("ollama.exe") else original(path))
    node, ollama = start_local.dependencies()
    assert node == "node-test" and ollama is None


def test_user_clarification_is_not_a_reason_to_use_cloud():
    answer = DemoMockProvider().complete(request(text=DemoMockProvider.AMBIGUOUS_TEXT),
                                        ProviderConfig(provider="mock", model="mock")).content
    provider = Script([answer])
    outcome = AgentWorkflow(hybrid(), provider).analyze("ambiguous", DemoMockProvider.AMBIGUOUS_TEXT, demo_pipeline().sources)
    assert outcome.status == "needs_clarification"
    assert len(provider.calls) == 1 and not outcome.provider_stats.fallback_routes


def test_trace_records_actual_profiles_reason_and_no_keys(tmp_path):
    run_id = "run_" + "a" * 32
    writer = AgentTraceWriter(tmp_path, run_id)
    provider = Script([ProviderError("transport_error", "offline"), '{"ok":true}'])
    meter = MeteredProvider(TracedProvider(provider, writer), hybrid())
    meter.complete(request(text="Synthetic task"))
    calls = read_calls(tmp_path, run_id, active=False)
    assert [call["provider"] for call in calls] == ["openai_compatible", "deepseek"]
    assert calls[-1]["fallback_reason"] == "transport_error"
    all_files = "\n".join(p.read_text(encoding="utf8") for p in writer.directory.rglob("*") if p.is_file())
    assert "cloud-test-secret" not in all_files and "local-test-secret" not in all_files


def test_capabilities_recognizes_manual_deepseek_without_a_request(tmp_path, monkeypatch):
    from webapi.app import create_app
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "cloud-test-secret")
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/capabilities")
    assert response.json()["llm_available"] and response.json()["provider"] == "deepseek"
    assert "cloud-test-secret" not in response.text


@pytest.mark.parametrize("fault", [False, True])
@pytest.mark.parametrize("mode", ["hybrid", "cloud"])
@pytest.mark.parametrize("gateway", [False, True])
def test_full_cycle_requires_confirmation_and_verifies_correct_and_faulty_plans(fault, mode, gateway):
    fixture = demo_pipeline(include_paid_filter=not fault)
    demo = DemoMockProvider()
    analysis = demo.complete(request(text=DemoMockProvider.DEMO_TEXT), ProviderConfig(provider="mock", model="mock")).content
    plan = compact_plan_payload()
    plan["operations"] = [{key: value for key, value in op.model_dump(mode="json").items() if key != "output_schema"}
                          for op in fixture.operations]
    repair = json.dumps({"based_on_check_id": "paid_revenue:paid_filter", "requirement_ids": ["paid_only"],
        "explanation": "Restore the confirmed paid filter before the join.",
        "patch": {"kind": "insert_filter", "join_id": "joined_items", "column": "status", "equals": "paid",
                  "requirement_id": "paid_only"}})
    answers = [analysis]
    if mode == "hybrid":
        answers += [ProviderError("transport_error", "local offline")]
    answers += [json.dumps(plan), '{"feasible":true,"implementation_notes":[],"clarifications":[]}']
    if fault:
        if mode == "hybrid":
            answers += [ProviderError("transport_error", "local offline")]
        answers += [repair, '{"feasible":true,"implementation_notes":[],"clarifications":[]}']
    provider = Script(answers)
    config = (hybrid if mode == "hybrid" else cloud)(max_elapsed_seconds=1200, max_total_tokens=200000,
                                                    max_cost_usd="0.10")
    if gateway:
        profile = config.fallback if mode == "hybrid" else config
        profile = profile.model_copy(update={"endpoint": "https://ai.ultraapi.workers.dev/v1/chat/completions",
                                             "model": "deepseek-v4.1-flash"})
        config = config.model_copy(update={"fallback": profile}) if mode == "hybrid" else profile
    pending = PipelineOrchestrator(config, provider).run("synthetic", DemoMockProvider.DEMO_TEXT,
        fixture.sources, Path("examples"), confirm_requirements=False)
    assert pending.status == "awaiting_confirmation" and len(provider.calls) == 1
    done = PipelineOrchestrator(config, provider).run("synthetic", DemoMockProvider.DEMO_TEXT,
        fixture.sources, Path("examples"), confirm_requirements=True, previous_result=pending,
        contract_decision=ContractDecision(revision=pending.contract_review.revision, accept=True))
    assert done.status == "completed", done.errors
    assert done.attempts[-1].report.passed
    if fault:
        assert [a.report.status for a in done.attempts] == ["violation", "passed"]
    assert all("observed" not in json.dumps(req.user_payload) for req, cfg in provider.calls if cfg.provider == "deepseek")
