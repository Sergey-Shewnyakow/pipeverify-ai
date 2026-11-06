"""Transport contract and model-shaped integration scenarios without external billing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.orchestrator import PipelineOrchestrator
from agents.provider import (
    CompletionRequest, MeteredProvider, OpenAIProvider, ProviderConfig,
    ProviderError, ScriptedMockProvider,
)
from backend.demo import demo_pipeline
from backend.stock_demo import stock_pipeline


def real_config(**updates):
    return ProviderConfig(provider="openai", model="test-model", api_key="test-key", **updates)


def _compact_architecture(pipeline: dict, decisions: list[dict]) -> dict:
    return {
        "operations": [{key: value for key, value in operation.items()
                        if key != "output_schema"}
                       for operation in pipeline["operations"]],
        "target_operation_id": pipeline["target"]["operation_id"],
        "decisions": decisions,
    }


def test_official_sdk_request_and_usage_without_network():
    captured = {}

    class Responses:
        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(status="completed", output_text='{"ok":true}',
                                   model="test-model", usage=SimpleNamespace(
                                       input_tokens=21, output_tokens=5))

    provider = OpenAIProvider(SimpleNamespace(responses=Responses()))
    metered = MeteredProvider(provider, real_config(temperature=0.2,
                                                    max_output_tokens=75))
    result = metered.complete(CompletionRequest(
        agent="analyst", system_prompt="Return JSON", user_payload={"text": "synthetic"}))
    assert result.content == '{"ok":true}'
    assert (result.prompt_tokens, result.completion_tokens) == (21, 5)
    assert captured["text"] == {"format": {"type": "json_object"}}
    assert captured["store"] is False
    assert captured["temperature"] == 0.2
    assert captured["max_output_tokens"] == 75
    assert "test-key" not in str(captured)


def test_official_sdk_incomplete_response_is_not_success():
    class Responses:
        def create(self, **kwargs):
            return SimpleNamespace(status="incomplete", output_text='{"ok":true}')

    provider = OpenAIProvider(SimpleNamespace(responses=Responses()))
    with pytest.raises(ProviderError) as issue:
        provider.complete(CompletionRequest(agent="analyst", system_prompt="JSON",
                                            user_payload={}), real_config())
    assert issue.value.code == "incomplete_response"


def test_official_sdk_api_error_is_sanitized():
    import httpx
    from openai import APIStatusError

    class Responses:
        def create(self, **kwargs):
            response = httpx.Response(429, request=httpx.Request(
                "POST", "https://api.openai.com/v1/responses"))
            raise APIStatusError("secret-body", response=response, body={"secret": "never log"})

    provider = OpenAIProvider(SimpleNamespace(responses=Responses()))
    with pytest.raises(ProviderError) as issue:
        provider.complete(CompletionRequest(agent="analyst", system_prompt="JSON",
                                            user_payload={}), real_config())
    assert issue.value.code == "api_error" and issue.value.retryable
    assert "secret" not in str(issue.value)


def test_provider_limits_and_malformed_response_are_distinct():
    scripted = ScriptedMockProvider({"analyst": ['{"requirements":', "{}"]})
    measured = MeteredProvider(scripted, ProviderConfig(provider="mock", model="mock",
                                                         max_requests=1))
    measured.complete(CompletionRequest(agent="analyst", system_prompt="JSON", user_payload={}))
    with pytest.raises(ProviderError, match="request limit") as issue:
        measured.complete(CompletionRequest(agent="analyst", system_prompt="JSON",
                                            user_payload={}))
    assert issue.value.code == "request_limit"
    with pytest.raises(ProviderError, match="cost budget") as cost:
        MeteredProvider(scripted, real_config(
            max_cost_usd="0.000001", input_cost_per_million_tokens="10",
            output_cost_per_million_tokens="10",
        )).complete(CompletionRequest(agent="analyst", system_prompt="JSON",
                                     user_payload={}))
    assert cost.value.code == "cost_limit"


def _scenario_response(fixture, *, text, evidence):
    requirements = fixture.requirements
    analyst = {"requirements": [
        {"id": item.id, "text": item.text, "evidence": evidence[item.id]}
        for item in requirements], "clarifications": []}
    pipeline = fixture.model_dump(mode="json")
    pipeline["contracts"] = []
    architecture = _compact_architecture(pipeline, [
        {"decision": "Compile the confirmed pipeline", "rationale": "Explicit user rules",
         "requirement_ids": [item.id for item in requirements]}])
    provider = ScriptedMockProvider({
        "analyst": [json.dumps(analyst, ensure_ascii=False)],
        "architect": [json.dumps(architecture, ensure_ascii=False)],
        "developer": [json.dumps({"feasible": True, "implementation_notes": [],
                                  "clarifications": []})],
    })
    data_dir = Path("examples/stock") if fixture.id.startswith("stock_") else Path("examples")
    first = PipelineOrchestrator(real_config(), provider).run(
        "test_request", text, fixture.sources, data_dir,
        confirm_requirements=False)
    assert first.status == "awaiting_confirmation"
    assert first.provider_stats.requests == 1
    second = PipelineOrchestrator(real_config(), provider).run(
        "test_request", text, fixture.sources, data_dir,
        confirm_requirements=True, previous_result=first)
    assert second.status == "completed", [
        (check.id, check.status, check.detail)
        for attempt in second.attempts if attempt.report for check in attempt.report.checks
        if check.status != "passed"]
    assert second.attempts[-1].report.passed
    assert second.attempts[-1].developer.sql
    assert {call.agent for call in second.provider_stats.calls} == {
        "analyst", "architect", "developer"}
    return second


@pytest.mark.parametrize("text,evidence", [
    (
        "Использовать только оплаченные заказы. Стоимость позиции quantity * unit_price. "
        "Суммировать выручку по каждому клиенту.",
        {"paid_only": "только оплаченные заказы",
         "line_price": "quantity * unit_price",
         "customer_total": "по каждому клиенту"},
    ),
    (
        "Для оплаченных заказов определите доход клиента: каждую позицию оцените "
        "quantity * unit_price, затем сложите по customer_id.",
        {"paid_only": "оплаченных заказов",
         "line_price": "quantity * unit_price",
         "customer_total": "сложите по customer_id"},
    ),
])
def test_revenue_and_paraphrased_request_use_model_answers(text, evidence):
    result = _scenario_response(demo_pipeline(), text=text, evidence=evidence)
    assert result.attempts[-1].report.result == [{"customer_id": 1, "revenue": 55000}]


def test_stock_request_uses_model_answers_and_trusted_oracle():
    text = ("Для каждого товара оставьте одну строку, включая товары без движений. "
            "Допустимы только receipt и shipment. Остаток равен сумме quantity "
            "поступлений минус сумма quantity отгрузок.")
    result = _scenario_response(stock_pipeline(), text=text, evidence={
        "movement_types": "только receipt и shipment",
        "stock_formula": "поступлений минус сумма quantity отгрузок",
        "product_grain": "Для каждого товара оставьте одну строку, включая товары без движений",
    })
    assert {row["product_id"]: row["balance"] for row in result.attempts[-1].report.result} == {
        1: 18, 2: 5, 3: 8, 4: 0}


def test_new_supported_condition_builds_spec_without_claiming_unverified_success():
    text = ("Рассчитайте стоимость позиций только отменённых заказов по клиенту: "
            "quantity * unit_price, затем суммируйте по customer_id.")
    document = demo_pipeline().model_dump(mode="json")
    document["contracts"] = []
    for requirement in document["requirements"]:
        if requirement["id"] == "paid_only":
            requirement.update(id="cancelled_only", text="Use only cancelled orders")
    for operation in document["operations"]:
        operation["requirement_ids"] = [
            "cancelled_only" if item == "paid_only" else item
            for item in operation["requirement_ids"]]
        if operation["kind"] == "filter":
            operation["equals"] = "cancelled"
    analyst = {"requirements": [
        {"id": "cancelled_only", "text": "Use only cancelled orders",
         "evidence": "только отменённых заказов"},
        {"id": "line_price", "text": "Line price equals quantity times unit_price",
         "evidence": "quantity * unit_price"},
        {"id": "customer_total", "text": "Sum revenue by customer",
         "evidence": "по customer_id"},
    ], "clarifications": []}
    architecture = _compact_architecture(document, [
        {"decision": "Filter cancelled orders", "rationale": "Confirmed inclusion rule",
         "requirement_ids": ["cancelled_only"]}])
    provider = ScriptedMockProvider({
        "analyst": [json.dumps(analyst, ensure_ascii=False)],
        "architect": [json.dumps(architecture, ensure_ascii=False)],
        "developer": ['{"feasible":true,"implementation_notes":[],"clarifications":[]}'],
    })
    first = PipelineOrchestrator(real_config(), provider).run(
        "cancelled", text, demo_pipeline().sources, Path("examples"))
    assert first.status == "awaiting_confirmation"
    result = PipelineOrchestrator(real_config(), provider).run(
        "cancelled", text, demo_pipeline().sources, Path("examples"),
        confirm_requirements=True, previous_result=first)
    assert result.architecture.pipeline.operations[2].equals == "cancelled"
    assert result.attempts[-1].report.result == [{"customer_id": 2, "revenue": 5000}]
    assert result.status == "verification_incomplete"


def test_invalid_model_json_and_api_failure_have_separate_kinds():
    from agents.workflow import AgentWorkflow
    text = "Рассчитать выручку"
    metadata = demo_pipeline().sources
    invalid = AgentWorkflow(real_config(), ScriptedMockProvider({"analyst": ["oops"]})).analyze(
        "invalid", text, metadata)
    assert invalid.status == "failed" and invalid.errors[0].code == "invalid_json"
    outage = AgentWorkflow(real_config(), ScriptedMockProvider({
        "analyst": [ProviderError("api_error", "service unavailable")]})).analyze(
            "outage", text, metadata)
    assert outage.status == "failed" and outage.errors[0].code == "api_error"
    bad_cycle = PipelineOrchestrator(real_config(), ScriptedMockProvider({
        "analyst": ["not json"]})).run(
            "bad_cycle", text, metadata, Path("examples"))
    assert bad_cycle.status == "failed" and bad_cycle.failure_kind == "response_error"
    api_cycle = PipelineOrchestrator(real_config(), ScriptedMockProvider({
        "analyst": [ProviderError("api_error", "service unavailable")]})).run(
            "api_cycle", text, metadata, Path("examples"))
    assert api_cycle.status == "failed" and api_cycle.failure_kind == "model_error"


def test_developer_refuses_malformed_assessment_without_running_verifier():
    from agents.developer import PipelineDeveloper
    from pydantic import ValidationError

    provider = MeteredProvider(ScriptedMockProvider({"developer": [
        '{"feasible":true,"implementation_notes":[],"clarifications":[],"sql":"DROP TABLE x"}',
    ]}), real_config())
    with pytest.raises(ValidationError):
        PipelineDeveloper(provider).compile(demo_pipeline())
    assert provider.stats.requests == 1


def test_api_advertises_configured_openai_mode(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from webapi.app import create_app

    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    with TestClient(create_app(tmp_path)) as client:
        response = client.get("/api/capabilities")
    assert response.status_code == 200
    assert response.json()["provider"] == "openai"
    assert response.json()["llm_available"] is True
    assert "test-secret" not in response.text
