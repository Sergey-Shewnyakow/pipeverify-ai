"""Replay ordinary-language requests, conservative gaps and the HTTP revision route."""
import json
from pathlib import Path
import re

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agents.contract_review import bind_review, decide_review, prepare_review
from agents.models import ContractDecision, RequirementsDraft
from agents.provider import DemoMockProvider
from agents.workflow import AgentWorkflow
from backend.demo import demo_pipeline
from backend.models import PipelineSpec
from backend.stock_demo import stock_pipeline
from backend.verification_engine import VerificationEngine
from tests.test_agents import compact_config
from tests.test_role_boundaries import RecordingProvider
from tests.test_run_checkpoints import pending_run
from tests.test_web_flow import wait_status
from webapi.app import create_app


SIMPLE = ("Посчитай выручку каждого клиента только по оплаченным заказам. "
          "Для каждой позиции умножь количество на цену и сложи суммы по клиентам.")
HUMAN = ("Посчитай, сколько каждый клиент потратил на оплаченные заказы. "
         "Цену каждого товара умножь на количество и сложи суммы по клиентам. "
         "Неоплаченные и отменённые заказы не учитывай.")


def draft_for(text, choices):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    return {"requirements": [{"id": f"intent_{i}", "text": sentence, "evidence": f"quote_{i}"}
                             for i, sentence in enumerate(sentences, 1)],
            "interpretations": [{"requirement_id": f"intent_{i}", "rule_ids": rules}
                                for i, rules in enumerate(choices, 1)], "clarifications": []}


def analyze(text=HUMAN, draft=None, sources=None):
    draft = draft or draft_for(text, [["paid_only", "customer_total"],
                                     ["line_value", "customer_total"], ["paid_only"]])
    provider = RecordingProvider({"analyst": [json.dumps(draft, ensure_ascii=False)]})
    result = AgentWorkflow(compact_config(), provider).analyze("ordinary", text, sources or demo_pipeline().sources)
    return result, provider


@pytest.mark.parametrize("text,choices", [
    (SIMPLE, [["paid_only", "customer_total"], ["line_value", "customer_total"]]),
    (HUMAN, [["paid_only", "customer_total"], ["line_value", "customer_total"], ["paid_only"]]),
    ("Total each customer's spending on paid orders. Multiply quantity by price for each item.",
     [["paid_only", "customer_total"], ["line_value"]]),
])
@pytest.mark.parametrize("wrong_join", [False, True])
def test_ordinary_requests_bind_only_after_review_and_use_new_csv(text, choices, wrong_join):
    result, provider = analyze(text, draft_for(text, choices))
    assert result.status == "awaiting_confirmation"
    assert result.provider_stats.requests == 1
    requirements = result.requirements
    review = prepare_review(requirements)
    assert review.parameters.paid_status == "paid" and not review.gaps
    assert review.decision is None
    document = demo_pipeline().model_dump(mode="json")
    document["contracts"] = []
    document["requirements"] = [{"id": r.id, "text": r.text} for r in requirements.requirements]
    for operation in document["operations"]:
        operation["requirement_ids"] = [requirements.requirements[0].id]
        if wrong_join and operation["kind"] == "join":
            operation["right_on"] = "quantity"
    spec = PipelineSpec.model_validate(document)
    unapproved, error = bind_review(spec, requirements, review)
    assert not error and not unapproved.contracts
    approved = decide_review(requirements, ContractDecision(revision=review.revision, accept=True))
    bound, error = bind_review(spec, requirements, approved)
    assert error is None
    report = VerificationEngine().verify(bound, Path("examples/manual_revenue"))
    assert report.status == ("violation" if wrong_join else "passed")
    if not wrong_join:
        assert report.model_dump(mode="json")["result"] == [
            {"customer_id": 10, "revenue": "15800.00"},
            {"customer_id": 20, "revenue": "1751.30"},
            {"customer_id": 40, "revenue": "2850.00"},
        ]
    assert all(r.evidence in text for r in requirements.requirements)
    payload = provider.requests[0].user_payload
    assert payload["candidate_rules"]["line_value"]["multiply"] == ["quantity", "unit_price"]
    assert "Keyboard" not in json.dumps(payload) and "rows" not in payload


@pytest.mark.parametrize("extra", [
    "Оставь клиентов с выручкой выше 100000.", "Посчитай за последний месяц.",
    "Примени скидку.", "Посчитай среднюю сумму.", "Keep revenue > 100000.",
])
def test_extra_conditions_cannot_be_hidden_by_a_supported_interpretation(extra):
    text = SIMPLE + " " + extra
    draft = draft_for(text, [["paid_only", "customer_total"], ["line_value"], ["customer_total"]])
    result, _ = analyze(text, draft)
    assert result.status == "needs_clarification" and result.requirements.clarifications
    assert extra in [r.evidence for r in result.requirements.requirements]
    review = prepare_review(result.requirements)
    with pytest.raises(ValueError):
        decide_review(result.requirements, ContractDecision(revision=review.revision, accept=True))


def test_omitted_sentence_returns_to_analyst_instead_of_architecture():
    text = HUMAN + " Оставь только клиентов из Москвы."
    draft = draft_for(HUMAN, [["paid_only", "customer_total"], ["line_value"], ["paid_only"]])
    result, _ = analyze(text, draft)
    assert result.status == "needs_clarification"
    assert any("Москвы" in q.question for q in result.requirements.clarifications)


def test_paid_product_listing_does_not_inherit_revenue_formula_or_grouping():
    text = "Выведи какие товары были куплены у таких заказов статус paid"
    result, _ = analyze(text, draft_for(text, [["paid_only", "order_join"]]))
    assert result.status == "needs_clarification"
    review = prepare_review(result.requirements)
    assert review.oracle is None and review.parameters is None
    assert {rule.kind for rule in review.rules} == {"filter", "join"}
    assert all("quantity" not in gap and "SUM(" not in gap for gap in review.gaps)
    clarification = result.requirements.clarifications[0]
    assert "нет независимой проверки" in clarification.question
    assert "формул" not in clarification.question
    with pytest.raises(ValueError):
        decide_review(result.requirements, ContractDecision(revision=review.revision, accept=True))


def test_revenue_request_still_requires_an_explicit_line_value_formula():
    text = "Посчитай выручку каждого клиента только по оплаченным заказам."
    result, _ = analyze(text, draft_for(text, [["paid_only", "customer_total"]]))
    review = prepare_review(result.requirements)
    assert result.status == "needs_clarification"
    assert review.oracle == "paid_revenue"
    assert any("quantity" in gap and "unit_price" in gap for gap in review.gaps)


def test_wrong_category_and_unresolved_parts_cannot_be_approved():
    text = "Считать только отменённые заказы. Умножь цену на количество и сложи суммы по клиентам."
    result, _ = analyze(text, draft_for(text, [["paid_only"], ["line_value", "customer_total"]]))
    assert result.status == "needs_clarification"
    draft = draft_for(HUMAN, [["paid_only", "customer_total"], ["line_value"], ["paid_only"]])
    draft["interpretations"][0]["unresolved"] = ["Неясная дополнительная категория"]
    result, _ = analyze(HUMAN, draft)
    assert result.status == "needs_clarification"


@pytest.mark.parametrize("condition", ["status = 'settled'", "status = 'cancelled'", "region = 'Moscow'"])
def test_different_literal_cannot_be_replaced_by_paid(condition):
    text = f"Посчитай расходы клиентов, учитывая {condition}. Умножь цену на количество."
    result, _ = analyze(text, draft_for(text, [["paid_only", "customer_total"], ["line_value"]]))
    assert result.status == "needs_clarification"


def test_invalid_interpretation_has_one_bounded_retry_with_field_errors():
    draft = draft_for(SIMPLE, [["paid_only", "customer_total"], ["line_value"]])
    invalid = json.loads(json.dumps(draft))
    invalid["interpretations"][0]["rule_ids"] = ["execute_sql"]
    provider = RecordingProvider({"analyst": [json.dumps(invalid), json.dumps(draft)]})
    result = AgentWorkflow(compact_config(), provider).analyze("retry", SIMPLE, demo_pipeline().sources)
    assert result.status == "awaiting_confirmation" and result.provider_stats.requests == 2
    retry = provider.requests[-1].user_payload
    assert retry["previous_response"] == json.dumps(invalid)
    assert retry["validation_errors"][0]["location"].startswith("interpretations")


def test_wrong_domain_and_unknown_rule_are_not_executable():
    result, _ = analyze(SIMPLE, draft_for(SIMPLE, [["stock_balance"], ["line_value", "customer_total"]]))
    assert result.status == "needs_clarification"
    draft = draft_for(SIMPLE, [["execute_python"], ["line_value"]])
    with pytest.raises(ValidationError):
        RequirementsDraft.model_validate(draft)


def test_new_wording_invalidates_old_confirmation():
    first, _ = analyze()
    second, _ = analyze(SIMPLE, draft_for(SIMPLE, [["paid_only", "customer_total"], ["line_value"]]))
    old, new = prepare_review(first.requirements), prepare_review(second.requirements)
    assert old.revision != new.revision
    with pytest.raises(ValueError):
        decide_review(second.requirements, ContractDecision(revision=old.revision, accept=True))


def test_formula_citation_is_repaired_only_with_a_unique_explicit_supporting_sentence():
    draft = draft_for(HUMAN, [["paid_only", "line_value", "customer_total"], ["line_value"], ["paid_only"]])
    result, _ = analyze(HUMAN, draft)
    assert result.status == "awaiting_confirmation"
    formulas = [r for r in result.requirements.requirements if "quantity * unit_price" in r.text]
    assert formulas and all("умножь" in r.evidence for r in formulas)
    text = "Посчитай расходы каждого клиента по оплаченным заказам."
    result, _ = analyze(text, draft_for(text, [["paid_only", "line_value", "customer_total"]]))
    assert result.status == "needs_clarification"


def test_stock_ordinary_language_uses_separate_supported_rules():
    text = "Учитывай приходы и отгрузки. Вычти отгрузки из поступлений. Покажи все товары, даже без движений."
    result, _ = analyze(text, draft_for(text, [["movement_categories"], ["stock_balance"], ["all_products"]]),
                        stock_pipeline().sources)
    assert result.status == "awaiting_confirmation"
    review = prepare_review(result.requirements)
    assert review.oracle == "stock_balance" and not review.gaps


def test_incomplete_legacy_run_can_revise_with_history_and_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        _, pending = pending_run(client)
        path = f"/api/runs/{pending['id']}"
        response = client.post(path + "/confirm", headers={"X-Run-Version": str(pending["run_version"])},
                               json={"revision": pending["contract_review"]["revision"], "accept": False})
        assert response.status_code == 202
        ready = wait_status(client, pending["id"], {"ready_for_verification"})
        assert client.post(path + "/verify", headers={"X-Run-Version": str(ready["run_version"])}).status_code == 202
        incomplete = wait_status(client, pending["id"], {"verification_incomplete"})
        saved = client.get(path + "/detail").json()
        saved["contract_review"]["gaps"] = ["Не распознано условие исходного запроса"]
        saved["pause"] = None
        app.state.store.update_run(pending["id"], result_json=json.dumps(saved))
        state = client.get(path).json()
        assert state["pause"]["role"] == "analyst"
        assert state["pause"]["expected_answer"] == "revised_task"
        reply = {"pause_id": state["pause"]["id"], "revised_task": DemoMockProvider.DEMO_TEXT}
        accepted = client.post(path + "/clarify", headers={"X-Run-Version": str(state["run_version"])}, json=reply)
        assert accepted.status_code == 202
        clarified = wait_status(client, pending["id"], {"awaiting_confirmation", "failed"})
        assert clarified["status"] == "awaiting_confirmation" and clarified["id"] == pending["id"]
        result = client.get(path + "/detail").json()
        assert result["contract_review"]["decision"] is None and not result["versions"]
        assert result["prior_branches"][0]["attempts"][0]["report"]["status"] == "not_executed"
        assert client.post(path + "/clarify", headers={"X-Run-Version": str(state["run_version"])}, json=reply).status_code == 409
