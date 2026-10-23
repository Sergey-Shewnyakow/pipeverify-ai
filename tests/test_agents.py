"""No-key tests for both model-backed roles, validation, and the provider boundary."""

from __future__ import annotations

import json
from copy import deepcopy
from io import BytesIO

import pytest
from pydantic import ValidationError

from agents.models import ConfirmedRequirements
from agents.provider import (
    CompletionRequest, DemoMockProvider, MeteredProvider, OpenAICompatibleProvider, ProviderConfig,
    ProviderError, ScriptedMockProvider,
)
from agents.workflow import AgentWorkflow
from backend.compiler import compile_pipeline
from backend.demo import demo_pipeline


def config() -> ProviderConfig:
    return ProviderConfig(provider="mock", model="fixture-model", max_output_tokens=2048,
                          temperature=0)


def analyzed():
    workflow = AgentWorkflow(config(), DemoMockProvider())
    analysis = workflow.analyze("demo", DemoMockProvider.DEMO_TEXT, demo_pipeline().sources)
    assert analysis.status == "awaiting_confirmation"
    return workflow, analysis


def proposal_payload(analysis) -> dict:
    pipeline = demo_pipeline().model_dump(mode="json")
    pipeline["requirements"] = [{"id": item.id, "text": item.text}
                                for item in analysis.requirements.requirements]
    pipeline["contracts"] = []
    return {"pipeline": pipeline,
            "decisions": [{"decision": "Filter before joining",
                           "rationale": "Explicit paid-only requirement",
                           "requirement_ids": ["paid_only"]}]}


def test_mock_analyst_confirmation_architect_and_trace() -> None:
    workflow, analysis = analyzed()
    assert len(analysis.requirements.requirements) == 3
    assert not analysis.requirements.clarifications
    assert analysis.provider_stats.requests == 1
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "ready"
    assert result.proposal.pipeline.format_version == "1.0"
    assert result.proposal.pipeline.target.operation_id == "customer_revenue"
    assert not result.proposal.pipeline.contracts
    assert 'SUM("line_amount")' in compile_pipeline(result.proposal.pipeline)
    assert result.provider_stats.requests == 2
    assert result.provider_stats.errors == 0
    assert result.provider_stats.prompt_tokens == 0
    assert [event.agent for event in result.trace if event.event == "completed"] == [
        "analyst", "architect"]


def test_ambiguous_requirements_pause_before_architect() -> None:
    response = json.dumps({"requirements": [], "clarifications": [
        {"id": "status_rule", "question": "Which order statuses count as revenue?",
         "reason": "The request does not specify a status filter"},
        {"id": "value_rule", "question": "How is an item value calculated?",
         "reason": "The price formula is missing"},
    ]})
    workflow = AgentWorkflow(config(), ScriptedMockProvider({"analyst": [response]}))
    analysis = workflow.analyze("ambiguous", "Рассчитайте выручку", demo_pipeline().sources)
    assert analysis.status == "needs_clarification"
    assert len(analysis.requirements.clarifications) == 2
    assert analysis.provider_stats.requests == 1
    with pytest.raises(ValidationError, match="unresolved clarifications"):
        ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    demonstration = AgentWorkflow(config(), DemoMockProvider()).analyze(
        "ambiguous_demo", DemoMockProvider.AMBIGUOUS_TEXT, demo_pipeline().sources)
    assert demonstration.status == "needs_clarification"
    assert len(demonstration.requirements.clarifications) == 2


def test_invalid_analyst_json_and_api_error_are_structured() -> None:
    bad_json = AgentWorkflow(config(), ScriptedMockProvider({"analyst": ["not JSON"]}))
    report = bad_json.analyze("bad_json", "Рассчитайте выручку", demo_pipeline().sources)
    assert report.status == "failed"
    assert report.errors[0].code == "invalid_json"
    assert report.provider_stats.requests == 1
    assert report.provider_stats.errors == 0
    api_error = AgentWorkflow(config(), ScriptedMockProvider({
        "analyst": [ProviderError("api_error", "model endpoint returned HTTP 503")],
    }))
    report = api_error.analyze("api_error", "Рассчитайте выручку", demo_pipeline().sources)
    assert report.status == "failed"
    assert report.errors[0].code == "api_error"
    assert report.provider_stats.errors == 1
    assert report.provider_stats.calls[0].error_code == "api_error"


def test_unquoted_business_rule_cannot_be_confirmed() -> None:
    invented = json.dumps({"requirements": [
        {"id": "invented", "text": "Use only paid orders", "evidence": "paid orders"},
    ], "clarifications": []})
    workflow = AgentWorkflow(config(), ScriptedMockProvider({"analyst": [invented]}))
    result = workflow.analyze("invented", "Рассчитайте выручку", demo_pipeline().sources)
    assert result.status == "failed"
    assert result.errors[0].code == "invalid_requirements"
    assert result.requirements is None


def test_invalid_operation_is_reported_then_repaired() -> None:
    _, analysis = analyzed()
    valid = proposal_payload(analysis)
    invalid = deepcopy(valid)
    invalid["pipeline"]["operations"][2]["kind"] = "python"
    scripted = ScriptedMockProvider({"architect": [json.dumps(invalid), json.dumps(valid)]})
    workflow = AgentWorkflow(config(), scripted)
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "ready"
    assert result.provider_stats.requests == 2
    assert result.errors[0].code == "invalid_pipeline_spec"
    assert any(item["type"] == "union_tag_invalid" for item in result.errors[0].details)
    assert any(item.event == "validation_error" for item in result.trace)
    assert result.proposal.pipeline.operations[2].kind == "filter"


def test_invalid_operation_without_repair_stays_failed() -> None:
    _, analysis = analyzed()
    invalid = proposal_payload(analysis)
    invalid["pipeline"]["operations"][2]["kind"] = "python"
    workflow = AgentWorkflow(config(), ScriptedMockProvider({
        "architect": [json.dumps(invalid)],
    }), max_repair_attempts=0)
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "failed"
    assert result.proposal is None
    assert result.errors[0].code == "invalid_pipeline_spec"


def test_validation_history_survives_retry_api_error() -> None:
    _, analysis = analyzed()
    invalid = proposal_payload(analysis)
    invalid["pipeline"]["operations"][2]["kind"] = "python"
    workflow = AgentWorkflow(config(), ScriptedMockProvider({
        "architect": [json.dumps(invalid), ProviderError("api_error", "HTTP 503")],
    }))
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "failed"
    assert [issue.code for issue in result.errors] == ["invalid_pipeline_spec", "api_error"]
    assert result.provider_stats.requests == 2
    assert result.provider_stats.errors == 1


def test_agent_cannot_confirm_own_contracts_or_change_sources() -> None:
    _, analysis = analyzed()
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    malicious = proposal_payload(analysis)
    malicious["pipeline"]["contracts"] = demo_pipeline().model_dump(mode="json")["contracts"]
    workflow = AgentWorkflow(config(), ScriptedMockProvider({
        "architect": [json.dumps(malicious)],
    }), max_repair_attempts=0)
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "failed"
    assert result.errors[0].code == "invalid_pipeline_spec"
    changed = proposal_payload(analysis)
    changed["pipeline"]["sources"][0]["file"] = "other.csv"
    workflow = AgentWorkflow(config(), ScriptedMockProvider({
        "architect": [json.dumps(changed)],
    }), max_repair_attempts=0)
    result = workflow.design(confirmed, previous=analysis)
    assert result.status == "failed"
    assert "sources differ" in result.errors[0].message


def test_metadata_rows_rejected_without_provider_call() -> None:
    workflow = AgentWorkflow(config(), DemoMockProvider())
    metadata = [item.model_dump(mode="json") for item in demo_pipeline().sources]
    metadata[0]["rows"] = [{"order_id": 101}]
    result = workflow.analyze("unsafe", DemoMockProvider.DEMO_TEXT, metadata)
    assert result.status == "failed"
    assert result.errors[0].code == "invalid_metadata"
    assert result.provider_stats.requests == 0


def test_real_provider_contract_without_network(monkeypatch) -> None:
    captured = {}

    class Response(BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["authorization"] = request.headers["Authorization"]
        captured["body"] = json.loads(request.data)
        captured["timeout"] = timeout
        return Response(json.dumps({
            "model": "configured-model", "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        }).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    real = ProviderConfig(provider="openai_compatible", model="configured-model",
                          endpoint="https://example.test/v1/chat/completions",
                          api_key="test-secret", temperature=0.3,
                          max_output_tokens=123, timeout_seconds=7)
    measured = MeteredProvider(OpenAICompatibleProvider(), real)
    response = measured.complete(CompletionRequest(
        agent="analyst", system_prompt="Return JSON",
        user_payload={"text": "synthetic task", "sources": []},
    ))
    assert response.content == "{}"
    assert (response.prompt_tokens, response.completion_tokens) == (12, 4)
    assert captured["body"]["model"] == "configured-model"
    assert captured["body"]["max_completion_tokens"] == 123
    assert captured["body"]["temperature"] == 0.3
    assert captured["timeout"] == 7
    assert captured["authorization"] == "Bearer test-secret"
    assert "test-secret" not in repr(real)
    assert measured.stats.requests == 1
    assert measured.stats.errors == 0
    assert (measured.stats.prompt_tokens, measured.stats.completion_tokens) == (12, 4)
    assert measured.stats.duration_ms >= 0


def test_provider_configuration_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("PIPEVERIFY_LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("PIPEVERIFY_LLM_MODEL", "chosen-model")
    monkeypatch.setenv("PIPEVERIFY_LLM_API_KEY", "local-secret")
    monkeypatch.setenv("PIPEVERIFY_LLM_ENDPOINT", "https://example.test/v1/chat/completions")
    monkeypatch.setenv("PIPEVERIFY_LLM_TEMPERATURE", "0.4")
    monkeypatch.setenv("PIPEVERIFY_LLM_MAX_OUTPUT_TOKENS", "321")
    monkeypatch.setenv("PIPEVERIFY_LLM_TOKEN_PARAMETER", "max_tokens")
    loaded = ProviderConfig.from_env()
    assert loaded.model == "chosen-model"
    assert loaded.temperature == 0.4
    assert loaded.max_output_tokens == 321
    assert loaded.token_parameter == "max_tokens"
    assert "local-secret" not in repr(loaded)
    with pytest.raises(ValidationError, match="HTTPS or local HTTP"):
        ProviderConfig(provider="openai_compatible", model="chosen-model",
                       endpoint="http://remote.example/v1/chat/completions",
                       api_key="local-secret")
