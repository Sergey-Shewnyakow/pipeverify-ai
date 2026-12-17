"""Explicit live acceptance on synthetic data; external models receive schemas only."""
from __future__ import annotations

import argparse
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from agents.contract_review import bind_review, decide_review, prepare_review
from agents.developer import PipelineDeveloper
from agents.models import ConfirmedRequirements, ContractDecision
from agents.provider import ProviderConfig, provider_from_config
from agents.verifier import VerificationAgent, apply_repair
from agents.workflow import AgentWorkflow
from backend.demo import demo_pipeline
from backend.models import Filter, PipelineSpec, QueryRelation
from backend.verification_engine import VerificationEngine
from webapi.agent_traces import AgentTraceWriter, TracedProvider


TASK = ("Выведи названия товаров product из заказов со статусом paid. "
        "Свяжи orders и order_items по order_id. Выведи каждую подходящую позицию, сохрани повторы товаров.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Live generic-query acceptance with synthetic in-memory rows")
    parser.add_argument("--live", action="store_true", help="call the configured DeepSeek API")
    parser.add_argument("--scenario", choices=["products", "status_counts", "purchased_units"], default="products")
    args = parser.parse_args(argv)
    if not args.live:
        parser.error("--live is required to authorize the synthetic API calls")
    config = ProviderConfig.from_env(profile="deepseek")
    root = Path("runs/generic_query_acceptance")
    if args.scenario != "products":
        root = root / args.scenario
    run_id = "run_" + uuid4().hex
    writer = AgentTraceWriter(root, run_id)
    workflow = AgentWorkflow(config, TracedProvider(provider_from_config(config), writer),
                             on_call_finished=writer.usage)
    sources = demo_pipeline().sources
    task = TASK if args.scenario == "products" else (
        "Посчитай количество заказов по каждому статусу orders.status. "
        "Считай строки orders, выведи status и orders_count. Повторы результата не удаляй.")
    if args.scenario == "purchased_units":
        task = "Выведи товары и сколько купили. Учитывай только оплаченные заказы."
    analysis = workflow.analyze("generic_live", task, sources)
    summary = {"status": analysis.status, "errors": [e.model_dump(mode="json") for e in analysis.errors],
               "trace_directory": str(writer.directory), "task": task}
    root.mkdir(parents=True, exist_ok=True)

    def save():
        summary["usage"] = workflow.measured.snapshot().model_dump(mode="json")
        (root / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(json.dumps({key: value for key, value in summary.items() if key != "usage"}, ensure_ascii=True))

    if analysis.status != "awaiting_confirmation":
        if analysis.requirements:
            summary["clarifications"] = [q.model_dump() for q in analysis.requirements.clarifications]
        save()
        return 1
    requirements = analysis.requirements
    expected = QueryRelation.model_validate({"source": "orders", "joins": [{"source": "order_items",
        "how": "inner", "left": {"source": "orders", "column": "order_id"}, "right_column": "order_id"}],
        "filters": [{"column": {"source": "orders", "column": "status"}, "operator": "eq", "value": "paid"}],
        "columns": [{"column": {"source": "order_items", "column": "product"}, "alias": "product"}], "distinct": False})
    if args.scenario == "status_counts":
        expected = QueryRelation.model_validate({"source": "orders", "distinct": False,
            "group_by": [{"source": "orders", "column": "status"}],
            "aggregates": [{"function": "count", "column": None, "alias": "orders_count"}],
            "columns": [{"column": {"source": "orders", "column": "status"}, "alias": "status"},
                        {"column": {"source": None, "column": "orders_count"}, "alias": "orders_count"}]})
    if args.scenario == "purchased_units":
        proposed = requirements.query
        # Output spelling may vary; all sources, measures and predicates must still match exactly.
        alias = proposed.aggregates[0].alias if proposed and len(proposed.aggregates) == 1 else "purchased_units"
        outputs = proposed.columns if proposed and len(proposed.columns) == 2 else expected.columns
        expected = QueryRelation.model_validate(expected.model_dump(mode="json") | {
            "group_by": [{"source": "order_items", "column": "product"}],
            "aggregates": [{"function": "sum", "column": {"source": "order_items", "column": "quantity"}, "alias": alias}],
            "columns": [
                {"column": {"source": "order_items", "column": "product"}, "alias": outputs[0].alias},
                {"column": {"source": None, "column": alias}, "alias": outputs[-1].alias}]})
    # Independent curated expectation authorizes only this known synthetic task.
    if requirements.query != expected:
        summary.update(status="curator_rejected", proposed_query=requirements.query.model_dump(mode="json") if requirements.query else None)
        save()
        return 1
    review = prepare_review(requirements)
    approved = decide_review(requirements, ContractDecision(revision=review.revision, accept=True))
    confirmed = ConfirmedRequirements(specification=requirements, confirmed_by="benchmark_curator")
    design = workflow.design(confirmed, previous=analysis, review=approved)
    if design.status != "ready":
        summary.update(status=design.status, errors=[e.model_dump(mode="json") for e in design.errors])
        save()
        return 1
    specification, error = bind_review(design.proposal.pipeline, requirements, approved)
    if error:
        summary.update(status="binding_failed", error=error)
        save()
        return 1
    developer = PipelineDeveloper(workflow.measured)
    compiled = developer.compile(specification)
    if compiled.status != "compiled":
        summary.update(status=compiled.status)
        save()
        return 1
    data = {"orders": [{"order_id": 1, "customer_id": 10, "status": "paid"},
                       {"order_id": 2, "customer_id": 20, "status": "cancelled"},
                       {"order_id": 3, "customer_id": 10, "status": "paid"}],
            "order_items": [{"order_id": 1, "product": "Keyboard", "quantity": 2, "unit_price": Decimal("10")},
                            {"order_id": 2, "product": "Excluded", "quantity": 9, "unit_price": Decimal("99")},
                            {"order_id": 3, "product": "Keyboard", "quantity": 1, "unit_price": Decimal("15")},
                            {"order_id": 3, "product": "Cable", "quantity": 3, "unit_price": Decimal("5")}]}
    engine = VerificationEngine()
    report = engine.verify(specification, Path("."), source_rows=data)
    summary.update(status=report.status, rows=report.result,
                   roles_called=sorted({call.agent for call in workflow.measured.stats.calls}))
    if not report.passed:
        summary["checks"] = [c.model_dump(mode="json") for c in report.checks if c.status != "passed"]
        save()
        return 1
    if args.scenario == "purchased_units":
        product, units = [column.alias for column in expected.columns]
        if sorted(report.result, key=lambda row: row[product]) != [
                {product: "Cable", units: 3}, {product: "Keyboard", units: 3}]:
            summary["status"] = "curated_result_mismatch"
            save()
            return 1
        summary["interpretation"] = [rule.description for rule in review.rules]
    if args.scenario == "status_counts":
        if sorted(report.result, key=lambda row: row["status"]) != [
                {"status": "cancelled", "orders_count": 1}, {"status": "paid", "orders_count": 2}]:
            summary["status"] = "curated_result_mismatch"
        save()
        return 0 if summary["status"] == "passed" else 1
    filters = [op for op in specification.operations if isinstance(op, Filter) and op.equals == "paid"]
    if len(filters) != 1:
        summary.update(status="unexpected_architecture")
        save()
        return 1
    wrong_ops = [op.model_copy(update={"equals": "cancelled"}) if op.id == filters[0].id else op
                 for op in specification.operations]
    wrong = PipelineSpec.model_validate(specification.model_dump(mode="python") | {"operations": wrong_ops})
    failed = engine.verify(wrong, Path("."), source_rows=data)
    summary["wrong_status_filter"] = failed.status
    if failed.status != "violation":
        save()
        return 1
    proposal = VerificationAgent(workflow.measured).propose(confirmed, wrong, failed)
    repaired = apply_repair(wrong, confirmed, failed, proposal, 1)
    repaired_report = engine.verify(repaired, Path("."), source_rows=data)
    summary.update(repaired=repaired_report.status, repair_kind=proposal.patch.kind,
                   roles_called=sorted({call.agent for call in workflow.measured.stats.calls}))
    summary["status"] = "passed" if repaired_report.passed else repaired_report.status
    (root / "pipeline.json").write_text(specification.to_json(), encoding="utf-8")
    save()
    return 0 if repaired_report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
