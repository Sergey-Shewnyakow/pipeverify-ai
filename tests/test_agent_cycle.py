"""End-to-end orchestration tests use fixed synthetic CSV data and deterministic oracles."""

from __future__ import annotations

import json
from pathlib import Path

from agents.orchestrator import PipelineOrchestrator, _attach_trusted_oracle
from agents.repair_cycle import BoundedRepairCycle
from agents.models import ConfirmedRequirements, ExtractedRequirement, RequirementsSpec
from agents.provider import (
    CompletionRequest, CompletionResponse, DemoMockProvider, MeteredProvider,
    ProviderConfig, ProviderError, ScriptedMockProvider,
)
from backend.demo import demo_pipeline
from backend.models import Join, PipelineSpec


def test_confirmed_revenue_wording_binds_only_the_curated_oracle() -> None:
    document = demo_pipeline().model_dump(mode="python")
    aliases = {"paid_only": "paid_order_status_condition",
               "line_price": "item_price_calculation",
               "customer_total": "calculate_revenue_per_customer"}
    document["requirements"] = [
        {"id": "calculate_revenue_per_customer",
         "text": "Рассчитать сумму выручки по каждому клиенту только по оплаченным заказам."},
        {"id": "paid_order_status_condition",
         "text": "Оплаченный заказ имеет status = 'paid'."},
        {"id": "item_price_calculation",
         "text": "Стоимость позиции равна quantity * unit_price."},
        {"id": "join_orders_order_items",
         "text": "Связать orders и order_items по orders.order_id = order_items.order_id."},
    ]
    for operation in document["operations"]:
        operation["requirement_ids"] = [aliases[item]
                                         for item in operation["requirement_ids"]]
    document["contracts"] = []
    spec = PipelineSpec.model_validate(document)
    attached = _attach_trusted_oracle(spec)
    assert {item.id for item in attached.contracts} == {
        "paid_revenue", "cancelled_order_invariance"}
    assert all(item.provenance.confirmed for item in attached.contracts)
    document["requirements"][0]["text"] = "Unconfirmed different rule"
    assert _attach_trusted_oracle(PipelineSpec.model_validate(document)).contracts == []


def config() -> ProviderConfig:
    return ProviderConfig(provider="mock", model="test-fixture")


def _architecture_response(*, omit_filter: bool = False,
                           wrong_join: bool = False) -> str:
    pipeline = demo_pipeline(include_paid_filter=not omit_filter).model_dump(mode="json")
    pipeline["requirements"] = [
        {"id": "paid_only", "text": "Использовать только оплаченные заказы"},
        {"id": "line_price", "text": "Стоимость позиции равна quantity * unit_price"},
        {"id": "customer_total", "text": "Суммировать выручку по каждому клиенту"},
    ]
    pipeline["contracts"] = []  # Confirmed benchmark contract is attached by trusted code.
    if wrong_join:
        join = next(item for item in pipeline["operations"] if item["id"] == "joined_items")
        join["right_on"] = "quantity"  # Valid integer key type, functionally incorrect.
    return json.dumps({
        "pipeline": pipeline,
        "decisions": [{"decision": "Join order and item rows before aggregation",
                       "rationale": "Required sources and requested grain are explicit",
                       "requirement_ids": ["paid_only", "line_price", "customer_total"]}],
    }, ensure_ascii=False)


def _responses(*, omit_filter: bool = False, wrong_join: bool = False,
               verifier_responses=None):
    demo = DemoMockProvider()
    analysis = demo.complete(
        CompletionRequest(
            agent="analyst", system_prompt="fixture", user_payload={
                "text": DemoMockProvider.DEMO_TEXT,
                "sources": [source.model_dump(mode="json") for source in demo_pipeline().sources],
            }), config()).content
    if verifier_responses is None:
        if omit_filter:
            verifier_responses = [json.dumps({
                "based_on_check_id": "paid_revenue:paid_filter",
                "requirement_ids": ["paid_only"],
                "explanation": "Insert the confirmed paid status filter before the join.",
                "patch": {"kind": "insert_filter", "join_id": "joined_items",
                          "column": "status", "equals": "paid",
                          "requirement_id": "paid_only"},
            })]
        else:
            verifier_responses = [json.dumps({
                "based_on_check_id": "paid_revenue:join_keys",
                "requirement_ids": ["paid_only"],
                "explanation": "Restore the confirmed order key on both join sides.",
                "patch": {"kind": "set_join_key", "join_id": "joined_items",
                          "column": "order_id", "requirement_id": "paid_only"},
            })]
    return ScriptedMockProvider({
        "analyst": [analysis],
        "architect": [_architecture_response(omit_filter=omit_filter,
                                               wrong_join=wrong_join)],
        "verifier": verifier_responses if verifier_responses is not None else [],
    })


def _run(provider, *, max_repairs: int = 3, text: str | None = None,
         confirm: bool = True):
    return PipelineOrchestrator(config(), provider, max_repair_attempts=max_repairs).run(
        "cycle_demo", text or DemoMockProvider.DEMO_TEXT,
        demo_pipeline().sources, Path("examples"),
        confirm_requirements=confirm,
    )


def test_full_cycle_repairs_missing_paid_filter_and_persists_each_version():
    result = _run(_responses(omit_filter=True), max_repairs=2)
    assert result.status == "completed"
    assert len(result.versions) == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].report.status == "violation"
    assert result.attempts[0].repair.patch.kind == "insert_filter"
    assert result.attempts[1].report.passed
    repaired = result.versions[-1].specification
    join = next(item for item in repaired.operations if isinstance(item, Join))
    assert repaired.operations[-1].kind == "filter" or any(
        item.kind == "filter" and item.column == "status" and item.equals == "paid"
        for item in repaired.operations)
    assert join.inputs[0] == "repair_paid_filter_1"
    assert result.versions[0].specification.contracts == repaired.contracts
    assert result.attempts[1].developer.sql
    assert result.attempts[1].report.result == [{"customer_id": 1, "revenue": 55000}]


def test_existing_compiled_run_calls_only_verifier_model_on_repair() -> None:
    spec = demo_pipeline(include_paid_filter=False)
    text = " ".join(item.text for item in spec.requirements)
    confirmed = ConfirmedRequirements(specification=RequirementsSpec(
        request_id="diagnostic_replay", original_text=text, sources=spec.sources,
        requirements=[ExtractedRequirement(id=item.id, text=item.text, evidence=item.text)
                      for item in spec.requirements], clarifications=[],
    ), confirmed_by="user")
    proposal = json.dumps({
        "based_on_check_id": "paid_revenue:paid_filter",
        "requirement_ids": ["paid_only"],
        "explanation": "The paid filter is missing before the join.",
        "patch": {"kind": "insert_filter", "join_id": "joined_items",
                  "column": "status", "equals": "paid", "requirement_id": "paid_only"},
    })
    real_config = ProviderConfig(
        provider="openai_compatible", model="scripted-real",
        endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key="local-test",
    )
    result = BoundedRepairCycle(
        ScriptedMockProvider({"verifier": [proposal]}), real_config,
        max_repair_attempts=1, assess_initial_with_model=False,
    ).run(spec, confirmed, Path("examples"))
    assert result.status == "completed"
    assert result.provider_stats.requests == 1
    assert [call.agent for call in result.provider_stats.calls] == ["verifier"]
    assert result.attempts[0].report.status == "violation"
    assert result.attempts[-1].report.passed


def test_full_cycle_repairs_wrong_join_key():
    result = _run(_responses(wrong_join=True), max_repairs=2)
    assert result.status == "completed"
    assert result.attempts[0].report is not None
    assert any(check.id == "paid_revenue:join_keys" and check.status == "violation"
               for check in result.attempts[0].report.checks)
    join = next(item for item in result.versions[-1].specification.operations
                if isinstance(item, Join))
    assert (join.left_on, join.right_on) == ("order_id", "order_id")
    assert result.attempts[-1].report.passed


def test_ambiguous_requirements_pause_before_architecture_or_development():
    result = _run(DemoMockProvider(), text=DemoMockProvider.AMBIGUOUS_TEXT)
    assert result.status == "needs_clarification"
    assert result.requirements.clarifications
    assert not result.versions and not result.attempts
    assert result.provider_stats.requests == 1


def test_repair_limit_stops_after_configured_number_of_repairs():
    result = _run(_responses(omit_filter=True, wrong_join=True), max_repairs=1)
    assert result.status == "repair_limit_exceeded"
    assert len(result.versions) == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].repair.patch.kind == "insert_filter"
    assert any(check.status == "violation" for check in result.attempts[-1].report.checks)


def test_verifier_provider_error_is_recorded_and_does_not_claim_success():
    provider = _responses(omit_filter=True)
    provider.responses["verifier"] = [ProviderError("api_error", "endpoint unavailable")]
    result = _run(provider)
    assert result.status == "failed"
    assert result.attempts[0].report.status == "violation"
    assert result.errors[0].code == "api_error"
    assert result.provider_stats.errors == 1
    assert any(metric.agent == "verifier" and metric.errors == 1 for metric in result.metrics)


def test_verifier_refuses_proposal_based_on_unconfirmed_requirement():
    response = json.dumps({
        "based_on_check_id": "paid_revenue:paid_filter",
        "requirement_ids": ["invented_rule"],
        "explanation": "unsupported change",
        "patch": {"kind": "insert_filter", "join_id": "joined_items",
                  "column": "status", "equals": "paid", "requirement_id": "invented_rule"},
        "clarifications": [],
    })
    result = _run(_responses(omit_filter=True, verifier_responses=[response]))
    assert result.status == "repair_refused"
    assert result.errors[0].code == "repair_rejected"
    assert len(result.versions) == 1


def test_provider_cost_is_estimated_from_reported_tokens_and_configured_rates():
    class UsageProvider:
        def complete(self, request, config):
            return CompletionResponse(content="{}", model=config.model,
                                      prompt_tokens=200, completion_tokens=100)

    measured = MeteredProvider(UsageProvider(), ProviderConfig(
        provider="mock", model="meter-test", input_cost_per_million_tokens="1",
        output_cost_per_million_tokens="2"))
    measured.complete(CompletionRequest(agent="verifier", system_prompt="", user_payload={}))
    assert str(measured.stats.cost_usd) == "0.0004"
    assert str(measured.stats.calls[0].cost_usd) == "0.0004"
