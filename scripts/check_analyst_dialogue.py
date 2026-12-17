"""Explicit live acceptance of a short answer; all table rows remain local."""
from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from agents.models import ClarificationReply, ContractDecision
from agents.orchestrator import PipelineOrchestrator
from agents.provider import ProviderConfig, provider_from_config
from backend.demo import demo_pipeline
from backend.models import PipelineSpec, QueryRelation
from backend.verification_engine import VerificationEngine
from webapi.agent_traces import AgentTraceWriter, TracedProvider


TASK = "Выведи товары и сколько купили"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("--live is required to call the configured DeepSeek")
    root = Path("runs/analyst_dialogue_acceptance/live")
    writer = AgentTraceWriter(root, "run_" + uuid4().hex)
    config = ProviderConfig.from_env(profile="deepseek")
    cycle = PipelineOrchestrator(config, TracedProvider(provider_from_config(config), writer),
                                 on_call_finished=writer.usage)
    sources = demo_pipeline().sources
    summary = {"trace_directory": str(writer.directory), "task": TASK}

    def save(state, code=1):
        root.mkdir(parents=True, exist_ok=True)
        summary["usage"] = state.provider_stats.model_dump(mode="json")
        (root / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (root / "state.json").write_text(state.model_dump_json(indent=2), encoding="utf-8")
        print(json.dumps({key: value for key, value in summary.items() if key != "usage"}, ensure_ascii=True))
        return code

    first = cycle.run("short_answer_live", TASK, sources, Path("."))
    summary["first_status"] = first.status
    if first.status != "needs_clarification" or len(first.pause.questions) != 1:
        summary["status"] = "expected_status_question"
        return save(first)
    question = first.pause.questions[0]
    summary["question"] = question.question
    if not any(word in question.question.lower() for word in ("статус", "оплачен")):
        summary["status"] = "curator_rejected_question"
        return save(first)
    reply = ClarificationReply(pause_id=first.pause.id, answers={question.id: "только оплаченные"})
    pending = cycle.resume(first, Path("."), action="clarify", reply=reply)
    summary["answer"] = "только оплаченные"
    summary["after_answer_status"] = pending.status
    if pending.status != "awaiting_confirmation" or not pending.requirements.query:
        summary["status"] = "expected_confirmation"
        return save(pending)
    proposed = pending.requirements.query
    if len(proposed.aggregates) != 1 or len(proposed.columns) != 2:
        summary["status"] = "curator_rejected_shape"
        return save(pending)
    aggregate_alias = proposed.aggregates[0].alias
    outputs = [column.alias for column in proposed.columns]
    # Alias spelling may vary. Every business operation is independently fixed here.
    wanted = {"source": "orders", "joins": [{"source": "order_items", "how": "inner",
        "left": {"source": "orders", "column": "order_id"}, "right_column": "order_id"}],
        "filters": [{"column": {"source": "orders", "column": "status"}, "operator": "eq", "value": "paid"}],
        "group_by": [{"source": "order_items", "column": "product"}],
        "aggregates": [{"function": "sum", "column": {"source": "order_items", "column": "quantity"}, "alias": aggregate_alias}],
        "columns": [{"column": {"source": "order_items", "column": "product"}, "alias": outputs[0]},
                    {"column": {"source": None, "column": aggregate_alias}, "alias": outputs[1]}], "distinct": False}
    alternative = wanted | {"source": "order_items", "joins": [{"source": "orders", "how": "inner",
        "left": {"source": "order_items", "column": "order_id"}, "right_column": "order_id"}]}
    if proposed not in [QueryRelation.model_validate(wanted), QueryRelation.model_validate(alternative)]:
        summary["status"] = "curator_rejected_query"
        return save(pending)
    assert pending.requirements.original_text == TASK
    assert pending.requirements.clarification_answers[-1].answer == "только оплаченные"
    assert pending.contract_review.decision is None and not pending.versions
    assert all(call.agent == "analyst" for call in pending.provider_stats.calls)
    ready = cycle.run(pending.request_id, TASK, sources, Path("."), confirm_requirements=True,
        previous_result=pending, stop_after_compile=True,
        contract_decision=ContractDecision(revision=pending.contract_review.revision, accept=True))
    if ready.status != "ready_for_verification":
        summary["status"] = ready.status
        return save(ready)
    data = {"orders": [{"order_id": 1, "customer_id": 10, "status": "paid"},
                        {"order_id": 2, "customer_id": 20, "status": "cancelled"},
                        {"order_id": 3, "customer_id": 10, "status": "paid"}],
        "order_items": [{"order_id": 1, "product": "Keyboard", "quantity": 2, "unit_price": Decimal("10")},
                        {"order_id": 2, "product": "Excluded", "quantity": 9, "unit_price": Decimal("99")},
                        {"order_id": 3, "product": "Keyboard", "quantity": 1, "unit_price": Decimal("15")},
                        {"order_id": 3, "product": "Cable", "quantity": 3, "unit_price": Decimal("5")}]}
    specification = ready.versions[-1].specification
    engine = VerificationEngine()
    report = engine.verify(specification, Path("."), source_rows=data)
    assert report.passed, report.model_dump()
    assert sorted(report.result, key=lambda row: row[outputs[0]]) == [
        {outputs[0]: "Cable", outputs[1]: 3}, {outputs[0]: "Keyboard", outputs[1]: 3}]
    wrong = specification.model_dump(mode="python")
    for operation in wrong["operations"]:
        if operation["kind"] == "aggregate":
            operation["aggregates"][0].update(function="count", column=None)
    fault = engine.verify(PipelineSpec.model_validate(wrong), Path("."), source_rows=data)
    assert fault.status == "violation"
    summary.update(status="passed", rows=report.result, wrong_count=fault.status,
                   original_task_preserved=True, confirmation_required=True)
    return save(ready, 0)


if __name__ == "__main__":
    raise SystemExit(main())
