"""End-to-end orchestration tests use fixed synthetic CSV data and deterministic oracles."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from agents.orchestrator import PipelineOrchestrator
from agents.contract_review import bind_review, decide_review, prepare_review
from agents.models import ClarificationReply, ContractDecision, OrchestrationResult
from agents.repair_cycle import BoundedRepairCycle
from agents.models import ConfirmedRequirements, ExtractedRequirement, RequirementsSpec
from agents.provider import (
    CompletionRequest, CompletionResponse, DemoMockProvider, MeteredProvider,
    ProviderConfig, ProviderError, ScriptedMockProvider,
)
from backend.demo import demo_pipeline
from backend.models import Join, PipelineSpec
from backend.stock_demo import stock_pipeline
from backend.verification_engine import VerificationEngine


def review_requirements(spec):
    return RequirementsSpec(request_id="review", original_text=" ".join(r.text for r in spec.requirements),
                            sources=spec.sources, clarifications=[], requirements=[
                                ExtractedRequirement(id=r.id, text=r.text, evidence=r.text) for r in spec.requirements])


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
    reqs = review_requirements(spec)
    pending = prepare_review(reqs)
    decision = ContractDecision(revision=pending.revision, accept=True)
    attached, error = bind_review(spec, reqs, decide_review(reqs, decision))
    assert error is None
    assert {item.id for item in attached.contracts} == {
        "paid_revenue", "cancelled_order_invariance"}
    assert all(item.provenance.confirmed for item in attached.contracts)
    document["requirements"][0]["text"] = "Unconfirmed different rule"
    assert prepare_review(review_requirements(PipelineSpec.model_validate(document))).gaps


def test_demo_oracle_is_not_attached_to_a_different_business_task() -> None:
    document = demo_pipeline().model_dump(mode="json")
    document["contracts"] = []
    document["requirements"].append({"id": "min_revenue", "text": "Keep revenue above 100000"})
    assert prepare_review(review_requirements(PipelineSpec.model_validate(document))).gaps


@pytest.mark.parametrize(("fixture", "directory", "wording"), [
    (demo_pipeline, Path("examples"), [
        "Учитывать только оплаченные заказы",
        "Compute the item amount as quantity multiplied by unit_price.",
        "Сложить выручку по каждому клиенту",
    ]),
    (stock_pipeline, Path("examples/stock"), [
        "Учитывать только движения receipt и shipment",
        "Balance = SUM(quantity for receipt) - SUM(quantity for shipment)",
        "Вывести остаток каждого товара, включая товары без движений",
    ]),
])
def test_reviewed_paraphrases_use_the_same_independent_checks(fixture, directory, wording):
    doc = fixture().model_dump(mode="json")
    doc["contracts"] = []
    previous = None
    for texts in ([r["text"] for r in doc["requirements"]], wording):
        for r, text in zip(doc["requirements"], texts, strict=True):
            r["text"] = text
        spec = PipelineSpec.model_validate(doc)
        req = review_requirements(spec)
        proposal = prepare_review(req)
        assert not proposal.gaps
        assert not bind_review(spec, req, proposal)[0].contracts
        if previous:
            with pytest.raises(ValueError):
                decide_review(req, previous)
        previous = ContractDecision(revision=proposal.revision, accept=True)
        approved = decide_review(req, previous)
        bound, error = bind_review(spec, req, approved)
        assert error is None
        assert all(c.provenance.confirmed_by == "user" and proposal.revision in c.provenance.evidence
                   for c in bound.contracts)
        report = VerificationEngine().verify(bound, directory)
        assert report.passed
        ids = [c.id for c in report.checks]
        if texts == wording:
            assert ids == baseline
        else:
            baseline = ids


@pytest.mark.parametrize("edit", ["wording", "tolerance"])
def test_exported_approval_expires_after_edit(edit):
    spec = demo_pipeline()
    req = review_requirements(spec)
    review = decide_review(req, ContractDecision(revision=prepare_review(req).revision, accept=True))
    bound, error = bind_review(spec, req, review)
    assert error is None
    doc = json.loads(bound.to_json())
    if edit == "wording":
        doc["requirements"][0]["text"] = "Учитывать только оплаченные заказы"
    else:
        doc["contracts"][0]["tolerance"] = "0.05"
    report = VerificationEngine().verify(PipelineSpec.model_validate(doc), Path("examples"))
    assert not report.passed
    check = next(c for c in report.checks if c.id == "paid_revenue")
    assert check.status == "not_executed" and "confirm a new revision" in check.detail


def test_changed_status_and_unknown_formula_cannot_reuse_approval():
    spec = demo_pipeline()
    initial = review_requirements(spec)
    revision = prepare_review(initial).revision
    for index, change in [(0, "Use only cancelled orders"), (1, "Use the median price with a discount")]:
        doc = spec.model_dump(mode="json")
        doc["requirements"][index]["text"] = change
        req = review_requirements(PipelineSpec.model_validate(doc))
        proposal = prepare_review(req)
        assert proposal.revision != revision
        assert any(change in gap for gap in proposal.gaps)
        with pytest.raises(ValueError):
            decide_review(req, ContractDecision(revision=revision, accept=True))
        with pytest.raises(ValueError):
            decide_review(req, ContractDecision(revision=proposal.revision, accept=True))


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
    runner = PipelineOrchestrator(config(), provider, max_repair_attempts=max_repairs)
    args = ("cycle_demo", text or DemoMockProvider.DEMO_TEXT, demo_pipeline().sources, Path("examples"))
    pending = runner.run(*args)
    if not confirm or pending.status != "awaiting_confirmation":
        return pending
    return runner.run(*args, confirm_requirements=True, previous_result=pending,
                      contract_decision=ContractDecision(revision=pending.contract_review.revision, accept=True))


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

def _repair_question():
    return json.dumps({
        "based_on_check_id": "paid_revenue:paid_filter", "requirement_ids": ["paid_only"],
        "explanation": "Confirm the implementation target",
        "clarifications": [{"id": "join_target", "question": "Which join?", "reason": "Select the diagnosed join"}],
    })


class RecordingEngine(VerificationEngine):
    def __init__(self):
        self.verified = []

    def verify(self, spec, *args):
        self.verified.append(spec)
        return super().verify(spec, *args)


def test_repair_answer_resumes_saved_report_and_matches_automatic_route():
    auto = _run(_responses(omit_filter=True))
    provider = _responses(omit_filter=True)
    provider.responses["verifier"].insert(0, _repair_question())
    engine = RecordingEngine()
    runner = PipelineOrchestrator(config(), provider, verification_engine=engine)
    args = ("cycle_demo", DemoMockProvider.DEMO_TEXT, demo_pipeline().sources, Path("examples"))
    pending = runner.run(*args)
    decision = ContractDecision(revision=pending.contract_review.revision, accept=True)
    compiled = runner.run(*args, confirm_requirements=True, previous_result=pending,
                          contract_decision=decision, stop_after_compile=True)
    failed = runner.resume(compiled, args[-1], action="verify")
    paused = runner.resume(failed, args[-1], action="repair")
    pause = paused.pause
    assert (pause.role, pause.return_stage, pause.specification_version) == ("verifier", "repair", 0)
    assert pause.requirements_revision == decision.revision
    assert failed.attempts[0].report == paused.attempts[0].report
    assert len(engine.verified) == 1
    for bad in (ClarificationReply(pause_id="stale", answers={"join_target": "joined_items"}),
                ClarificationReply(pause_id=pause.id, answers={"other": "joined_items"})):
        with pytest.raises(ValueError):
            runner.resume(paused, args[-1], action="clarify", reply=bad)
    reply = ClarificationReply(pause_id=pause.id, answers={"join_target": "joined_items"})
    done = runner.resume(OrchestrationResult.model_validate_json(paused.model_dump_json()),
                         args[-1], action="clarify", reply=reply, staged=True)
    assert done.status == "completed" and len(engine.verified) == 2
    # Compare the complete exported reports, including DuckDB decimals serialized in JSON.
    assert [a.report.model_dump(mode="json") for a in done.attempts] == [
        a.report.model_dump(mode="json") for a in auto.attempts]
    assert done.versions == auto.versions and done.contract_review == compiled.contract_review
    assert [c.agent for c in done.provider_stats.calls] == ["analyst", "architect", "verifier", "verifier"]
    assert done.exchanges[-1].reply == reply and done.pause is None


def test_changed_business_rule_archives_old_violation_and_requires_confirmation():
    provider = _responses(omit_filter=True)
    provider.responses["verifier"].insert(0, _repair_question())
    paused = _run(provider)
    text = "Use only cancelled orders"
    provider.responses["analyst"] = [json.dumps({"requirements": [
        {"id": "cancelled_only", "text": text, "evidence": text}], "clarifications": []})]
    runner = PipelineOrchestrator(config(), provider)
    new = runner.resume(paused, Path("examples"), action="clarify",
                        reply=ClarificationReply(pause_id=paused.pause.id, revised_task=text))
    assert new.request_id == paused.request_id and new.status == "awaiting_confirmation"
    assert new.prior_branches == [paused] and new.prior_branches[0].attempts[0].report.status == "violation"
    assert not new.versions and not new.attempts and new.contract_review.decision is None
    assert new.contract_review.revision != paused.contract_review.revision
    assert [c.agent for c in new.provider_stats.calls[len(paused.provider_stats.calls):]] == ["analyst"]
    with pytest.raises(ValueError):
        runner.run(new.request_id, text, new.requirements.sources, Path("examples"),
                   previous_result=new, confirm_requirements=True, contract_decision=paused.contract_review.decision)


def test_developer_gets_all_answers_for_same_specification_and_no_reanalysis():
    spec = demo_pipeline()
    confirmed = ConfirmedRequirements(specification=review_requirements(spec), confirmed_by="user")
    questions = [{"id": "stage", "question": "Which stage?", "reason": "Select stage"},
                 {"id": "alias", "question": "Which alias?", "reason": "Confirm alias"}]
    class Provider(ScriptedMockProvider):
        def complete(self, request, config):
            if "clarification_answers" in request.user_payload:
                assert request.agent == "developer"
                assert [q["answer"] for q in request.user_payload["clarification_answers"]] == ["priced_items", "line_amount"]
            return super().complete(request, config)
    provider = Provider({"developer": [json.dumps({"feasible": False, "clarifications": questions}),
                                        json.dumps({"feasible": True})]})
    config_real = ProviderConfig(provider="openai_compatible", model="scripted",
                                 endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key="local-test")
    runner = PipelineOrchestrator(config_real, provider)
    paused = runner.run_confirmed(spec, confirmed, Path("examples"))
    assert paused.pause.role == "developer" and paused.pause.return_stage == "compile"
    assert not paused.attempts[0].report
    ready = runner.resume(paused, Path("examples"), action="clarify", staged=True, reply=ClarificationReply(
        pause_id=paused.pause.id, answers={"stage": "priced_items", "alias": "line_amount"}))
    assert ready.status == "ready_for_verification" and ready.versions == paused.versions
    done = runner.resume(ready, Path("examples"), action="verify")
    assert done.status == "completed" and len(done.attempts) == 1
    assert [c.agent for c in done.provider_stats.calls] == ["developer", "developer"]
