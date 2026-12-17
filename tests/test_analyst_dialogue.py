"""Short analyst answers preserve the task, evidence and confirmation boundary."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agents.contract_review import prepare_review
from agents.models import AnalystAnswer, ClarificationReply, RequirementsSpec
from agents.normalization import normalize_requirements
from agents.orchestrator import PipelineOrchestrator, validate_reply
from agents.provider import CompletionResponse, ProviderConfig
from agents.privacy import external_request
from backend.demo import demo_pipeline
from tests.test_generic_queries import paid_query, ref
from tests.test_web_flow import wait_status
from webapi.app import create_app


TASK = "Выведи товары и сколько купили"
QUESTION = "Учитывать только оплаченные заказы или все статусы?"


class DialogueProvider:
    def __init__(self, *, ask_again=False):
        self.calls = []
        self.ask_again = ask_again

    def complete(self, request, config):
        self.calls.append(deepcopy(request))
        if request.agent == "analyst":
            answers = request.user_payload.get("clarification_answers", [])
            query = paid_query().model_dump(mode="json")
            query.update(group_by=[ref("product", "order_items")], aggregates=[
                {"function": "sum", "column": ref("quantity", "order_items"), "alias": "purchased_units"}],
                columns=[{"column": ref("product", "order_items"), "alias": "product"},
                         {"column": ref("purchased_units"), "alias": "purchased_units"}])
            requirements = [{"id": "units", "text": "Сложить купленные единицы отдельно для каждого товара.", "evidence": "quote_1"}]
            questions = []
            if not answers or (self.ask_again and len(answers) == 1):
                query["filters"] = []
                questions = [{"id": "status" if not answers else "status_again", "question": QUESTION,
                              "reason": "Нужно уточнить статусы."}]
            for index in range(len(answers)):
                requirements.append({"id": f"answer_{index + 1}", "text": answers[index]["answer"], "evidence": f"answer_{index + 1}"})
            value = {"requirements": requirements, "clarifications": questions, "query": query}
        elif request.agent == "architect":
            value = request.user_payload["draft_plan"]
        elif request.agent == "developer":
            value = {"feasible": True, "implementation_notes": [], "clarifications": []}
        else:
            raise AssertionError(request.agent)
        return CompletionResponse(json.dumps(value), config.model, 12, 8)


def runner(provider):
    return PipelineOrchestrator(ProviderConfig(provider="openai_compatible", model="test",
        endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key="local-test"), provider)


def test_short_answer_keeps_task_and_returns_to_confirmation_with_quoted_evidence():
    model = DialogueProvider()
    cycle = runner(model)
    first = cycle.run("dialogue", TASK, demo_pipeline().sources, Path("."))
    assert first.status == "needs_clarification"
    assert first.pause.expected_answer == "question_answers"
    # Saved pauses from the earlier UI also accept short answers.
    first.pause.expected_answer = "revised_task"
    reply = ClarificationReply(pause_id=first.pause.id, answers={"status": "только оплаченные"})
    second = cycle.resume(first, Path("."), action="clarify", reply=reply)
    assert second.status == "awaiting_confirmation", second.errors
    assert second.requirements.original_text == TASK
    assert second.requirements.clarification_answers == [AnalystAnswer(
        question_id="status", question=QUESTION, answer="только оплаченные")]
    assert second.requirements.requirements[-1].evidence == "только оплаченные"
    assert second.requirements.query.filters[0].value == "paid"
    assert second.requirements.query.aggregates[0].function == "sum"
    assert second.contract_review.revision != first.contract_review.revision
    assert second.contract_review.decision is None and not second.versions and second.confirmed_by is None
    assert [call.agent for call in model.calls] == ["analyst", "analyst"]
    assert model.calls[-1].user_payload["text"] == TASK
    assert model.calls[-1].user_payload["evidence_options"]["answer_1"] == "только оплаченные"
    assert second.exchanges[-1].reply == reply and second.prior_branches[0].requirements == first.requirements
    with pytest.raises(ValueError):
        validate_reply(second, reply)
    # A model's own question cannot become evidence for a business requirement.
    bad = second.requirements.model_dump(mode="json")
    bad["requirements"][-1]["evidence"] = QUESTION
    with pytest.raises(ValidationError, match="not quoted"):
        RequirementsSpec.model_validate(bad)
    # Typed dialogue is allowed externally; no rows are attached.
    assert external_request(model.calls[-1]).user_payload["clarification_answers"][0]["answer"] == "только оплаченные"


def test_multiple_rounds_preserve_all_answers_and_reject_obsolete_or_incomplete_reply():
    model = DialogueProvider(ask_again=True)
    cycle = runner(model)
    first = cycle.run("dialogue", TASK, demo_pipeline().sources, Path("."))
    for answers in ({}, {"unknown": "paid"}, {"status": " "}):
        with pytest.raises(ValueError):
            validate_reply(first, ClarificationReply(pause_id=first.pause.id, answers=answers))
    second = cycle.resume(first, Path("."), action="clarify", reply=ClarificationReply(
        pause_id=first.pause.id, answers={"status": "не уверен"}))
    assert second.status == "needs_clarification" and second.pause.id != first.pause.id
    with pytest.raises(ValueError):
        validate_reply(second, ClarificationReply(pause_id=first.pause.id, answers={"status": "paid"}))
    third = cycle.resume(second, Path("."), action="clarify", reply=ClarificationReply(
        pause_id=second.pause.id, answers={"status_again": "только оплаченные"}))
    assert third.status == "awaiting_confirmation" and len(third.exchanges) == 2
    assert [item.answer for item in third.requirements.clarification_answers] == ["не уверен", "только оплаченные"]
    assert len(third.prior_branches) == 2 and not third.versions
    # Rewriting the whole task starts a separate dialogue with no inherited answers.
    rewritten = cycle.resume(second, Path("."), action="clarify", reply=ClarificationReply(
        pause_id=second.pause.id, revised_task=TASK + "."))
    assert rewritten.requirements.original_text == TASK + "." and not rewritten.requirements.clarification_answers


def test_question_without_query_does_not_add_legacy_revenue_clarifications():
    model = DialogueProvider()
    state = runner(model).run("dialogue", TASK, demo_pipeline().sources, Path("."))
    draft = state.requirements.model_copy(update={"query": None})
    assert normalize_requirements(draft, []) == draft
    assert len(draft.clarifications) == 1


@pytest.mark.parametrize("mode", ["qwen", "deepseek", "hybrid"])
def test_http_short_answer_survives_restart_and_runs_only_after_new_confirmation(tmp_path, monkeypatch, mode):
    from importlib import import_module
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    for key, value in {"LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "test-qwen",
        "LLM_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions", "LLM_API_KEY": "local-test",
        "LLM_MAX_TOTAL_TOKENS": "200000", "DEEPSEEK_API_KEY": "cloud-test",
        "DEEPSEEK_MODEL": "deepseek-v4.1-flash", "DEEPSEEK_ENDPOINT": "https://ai.ultraapi.workers.dev/v1/chat/completions"}.items():
        monkeypatch.setenv(key, value)
    model = DialogueProvider()
    monkeypatch.setattr(import_module("webapi.app"), "provider_from_config", lambda _: model)
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": "Short dialogue"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        start = client.post(f"/api/projects/{project}/runs", json={"task_text": TASK,
            "source_ids": ["orders", "order_items"], "provider_mode": "real", "llm_mode": mode,
            "defer_verification": True})
        run_id = start.json()["id"]
        paused = wait_status(client, run_id, {"needs_clarification", "failed"})
        assert paused["status"] == "needs_clarification"
        path = f"/api/runs/{run_id}"
        reply = {"pause_id": paused["pause"]["id"], "answers": {"status": "только оплаченные"}}
    with TestClient(create_app(tmp_path)) as client:
        headers = {"X-Run-Version": str(paused["run_version"])}
        assert client.post(path + "/clarify", headers=headers, json=reply | {"pause_id": "stale"}).status_code == 409
        assert client.post(path + "/clarify", headers=headers, json=reply).status_code == 202
        assert client.post(path + "/clarify", headers=headers, json=reply).status_code == 409
        pending = wait_status(client, run_id, {"awaiting_confirmation", "failed"})
        assert pending["status"] == "awaiting_confirmation", pending
        assert pending["task_text"] == TASK and pending["requirements"]["original_text"] == TASK
        assert not pending["contract_review"]["decision"]
        assert client.get(path + "/sql").status_code == 404
        assert all(call.agent == "analyst" for call in model.calls)
        assert client.post(path + "/confirm", headers={"X-Run-Version": str(pending["run_version"])},
            json={"revision": paused["contract_review"]["revision"], "accept": True}).status_code == 409
    with TestClient(create_app(tmp_path)) as client:
        persisted = client.get(path).json()
        assert persisted["requirements"]["clarification_answers"][0]["answer"] == "только оплаченные"
        assert client.post(path + "/confirm", headers={"X-Run-Version": str(persisted["run_version"])},
            json={"revision": persisted["contract_review"]["revision"], "accept": True}).status_code == 202
        ready = wait_status(client, run_id, {"ready_for_verification", "failed", "verification_incomplete"})
        assert ready["status"] == "ready_for_verification", ready
        client.post(path + "/verify", headers={"X-Run-Version": str(ready["run_version"])})
        done = wait_status(client, run_id, {"completed", "failed", "verification_failed"})
        assert done["status"] == "completed", done
        detail = client.get(path + "/detail").json()
        assert detail["exchanges"][0]["reply"]["answers"] == reply["answers"]
        assert detail["attempts"][-1]["report"]["status"] == "passed"
