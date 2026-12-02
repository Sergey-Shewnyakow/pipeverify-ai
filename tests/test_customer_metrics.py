"""New metrics execute real SQL; oracles use source rows and repairs retain approval."""
from decimal import Decimal
from pathlib import Path
import json

import pytest
from pydantic import ValidationError

from agents.contract_review import bind_review, decide_review, prepare_review
from agents.models import (ConfirmedRequirements, ContractDecision, ExtractedRequirement,
                           RepairProposal, RequirementsSpec, RuleInterpretation)
from agents.normalization import normalize_requirements
from agents.provider import MeteredProvider
from agents.verifier import apply_repair, RepairRejected, VerificationAgent
from backend.demo import demo_pipeline
from backend.models import (Aggregate, Compare, CustomerMetricRelation, Group,
                           PipelineSpec, Requirement, ResultThreshold)
from backend.spec_validation import recompute_operation_schemas
from backend.verification import read_source
from backend.verification_engine import VerificationEngine
from tests.test_agents import compact_config
from tests.test_role_boundaries import RecordingProvider
from tests.test_web_flow import wait_status

DATA = Path("examples/manual_revenue")


def metric_pipeline(metric="revenue", threshold=None):
    base = demo_pipeline(include_reference_row_count_contract=False)
    relation = next(c.relation for c in base.contracts if c.scope == "cross_stage")
    relation = CustomerMetricRelation(**relation.model_dump(), metric=metric, threshold=threshold)
    requirements = [Requirement(id="paid_only", text="Use only paid orders")]
    if metric != "order_count":
        requirements.append(Requirement(id="line_price", text="Line value is quantity times unit_price"))
    canonical = {"order_count": "Count paid orders per customer_id",
                 "average_order": "Average paid order value per customer_id",
                 "revenue": "Sum revenue by customer"}[metric]
    requirements.append(Requirement(id="customer_total", text=canonical))
    if threshold:
        requirements.append(Requirement(id="threshold_rule", text=
            f"Result threshold: {threshold.operator} {threshold.canonical_value}"))
    ops = list(base.operations)
    if metric == "order_count":
        ops = [op for op in ops if op.id in {"read_orders", "paid_orders", "customer_revenue"}]
        ops[-1] = ops[-1].model_copy(update={"inputs": ["paid_orders"], "aggregates":
                            [Aggregate(function="count", column="order_id", alias="revenue")]})
    if metric == "average_order":
        ops.insert(-1, Group(id="order_totals", inputs=["priced_items"],
            output_schema=base.output_schema, by=["customer_id", "order_id"],
            aggregates=[Aggregate(function="sum", column="line_amount", alias="order_total")]))
        ops[-1] = ops[-1].model_copy(update={"inputs": ["order_totals"], "aggregates":
                            [Aggregate(function="avg", column="order_total", alias="revenue")]})
    target = "customer_revenue"
    if threshold:
        target = "threshold_result"
        ops.append(Compare(id=target, inputs=["customer_revenue"], output_schema=base.output_schema,
                           column="revenue", **threshold.model_dump()))
    spec = base.model_copy(update={"operations": ops, "contracts": [], "requirements": requirements,
        "target": base.target.model_copy(update={"operation_id": target}), "dependencies": []})
    ops = recompute_operation_schemas(spec)
    output = next(op.output_schema for op in ops if op.id == target)
    spec = PipelineSpec.model_validate(spec.model_dump() | {"operations": ops,
                           "target": spec.target.model_copy(update={"output_schema": output})})
    text = ". ".join(r.text for r in requirements) + "."
    requested = RequirementsSpec(request_id="metric_request", original_text=text, sources=spec.sources,
        requirements=[ExtractedRequirement(id=r.id, text=r.text, evidence=r.text) for r in requirements], clarifications=[])
    review = prepare_review(requested)
    assert not review.gaps, review.gaps
    review = decide_review(requested, ContractDecision(revision=review.revision, accept=True))
    bound, error = bind_review(spec, requested, review)
    assert not error, error
    return bound, ConfirmedRequirements(specification=requested, confirmed_by="user")


def mutate(spec, node, **updates):
    ops = [op.model_copy(update=updates) if op.id == node else op for op in spec.operations]
    provisional = spec.model_copy(update={"operations": ops, "dependencies": []})
    ops = recompute_operation_schemas(provisional)
    return PipelineSpec.model_validate(provisional.model_dump() | {"operations": ops})


def proposal(check, patch):
    return RepairProposal(based_on_check_id="customer_metric:" + check,
        requirement_ids=[patch["requirement_id"]], explanation="Restore approved operation", patch=patch)


@pytest.mark.parametrize("metric,expected", [
    ("order_count", [(10, "2"), (20, "1"), (40, "1")]),
    ("average_order", [(10, "7900"), (20, "1751.30"), (40, "2850")]),
    ("revenue", [(10, "15800"), (20, "1751.30"), (40, "2850")]),
])
def test_correct_customer_metrics(metric, expected):
    # Revenue uses the new oracle when a threshold is explicitly requested.
    threshold = ResultThreshold(operator="gte", value=0) if metric == "revenue" else None
    spec, _ = metric_pipeline(metric, threshold)
    report = VerificationEngine().verify(spec, DATA)
    assert report.passed, [(c.id, c.detail) for c in report.checks if c.status != "passed"]
    assert sorted((r["customer_id"], Decimal(str(r["revenue"]))) for r in report.result) == [
        (key, Decimal(value)) for key, value in expected]
    assert PipelineSpec.from_json(spec.to_json()) == spec


@pytest.mark.parametrize("operator,value,customers", [
    ("gt", "3000", [10]), ("gte", "2850", [10, 40]), ("gt", "2850", [10]),
    ("lt", "2850", [20]), ("lte", "2850", [20, 40]), ("gt", "100000", []),
    ("gte", "1751.30", [10, 20, 40]), ("lt", "-1", []),
])
def test_threshold_boundaries_and_empty_result(operator, value, customers):
    spec, _ = metric_pipeline(threshold=ResultThreshold(operator=operator, value=value))
    report = VerificationEngine().verify(spec, DATA)
    assert report.passed, report
    assert sorted(row["customer_id"] for row in report.result) == customers
    assert "CAST('" in report.sql


@pytest.mark.parametrize("metric", ["order_count", "average_order"])
def test_orders_without_items_and_multiple_items(metric):
    spec, _ = metric_pipeline(metric)
    sources = {s.id: read_source(s, DATA) for s in spec.sources}
    sources["orders"].append({"order_id": 107, "customer_id": 10, "status": "paid"})
    sources["orders"].append({"order_id": 108, "customer_id": 99, "status": "paid"})
    report = VerificationEngine().verify(spec, DATA, source_rows=sources)
    assert report.passed, report
    observed = {row["customer_id"]: Decimal(str(row["revenue"])) for row in report.result}
    assert observed[10] == (3 if metric == "order_count" else 7900)
    assert (99 in observed) == (metric == "order_count")


@pytest.mark.parametrize("amounts,expected", [
    (["1000000000.01", "1000000000.02"], "1000000000.015"),
    (["0.01", "0", "0"], "0.0033333333"),
    (["-0.01", "0", "0"], "-0.0033333333"),
])
def test_average_uses_exact_decimal_arithmetic(amounts, expected):
    spec, _ = metric_pipeline("average_order")
    sources = {"orders": [{"order_id": i, "customer_id": 10, "status": "paid"}
                          for i in range(len(amounts))],
               "order_items": [{"order_id": i, "product": "precision_probe", "quantity": 1,
                                "unit_price": Decimal(amount)} for i, amount in enumerate(amounts)]}
    report = VerificationEngine().verify(spec, DATA, source_rows=sources)
    assert report.passed, report
    assert Decimal(report.result[0]["revenue"]) == Decimal(expected)
    assert "AVG(" not in report.sql


@pytest.mark.parametrize("fault", ["formula", "aggregate", "threshold", "missing_threshold"])
def test_diagnose_and_repair_preserving_contract(fault):
    spec, confirmed = metric_pipeline(threshold=ResultThreshold(operator="gt", value=3000))
    if fault == "formula":
        spec = mutate(spec, "priced_items", multiply=("unit_price", "unit_price"))
        repair = proposal("line_amount", dict(kind="set_multiply", calculation_id="priced_items",
                         columns=["quantity", "unit_price"], requirement_id="line_price"))
    elif fault == "aggregate":
        spec = mutate(spec, "customer_revenue", aggregates=[Aggregate(function="avg", column="line_amount", alias="revenue")])
        repair = proposal("aggregate_flow", dict(kind="set_aggregate", group_id="customer_revenue",
                          function="sum", column="line_amount", requirement_id="customer_total"))
    elif fault == "threshold":
        spec = mutate(spec, "threshold_result", operator="lt")
        repair = proposal("result_threshold", dict(kind="set_result_threshold", comparison_id="threshold_result",
                         threshold={"operator": "gt", "value": 3000}, requirement_id="threshold_rule"))
    else:
        # Leave the approved target ID in place; remove only its comparison semantics.
        group = next(op for op in spec.operations if op.id == "customer_revenue")
        ops = [op for op in spec.operations if op.id not in {"customer_revenue", "threshold_result"}]
        ops.append(group.model_copy(update={"id": "threshold_result"}))
        spec = PipelineSpec.model_validate(spec.model_dump() | {"operations": ops, "dependencies": []})
        repair = proposal("result_threshold", dict(kind="insert_result_threshold", requirement_id="threshold_rule"))
    report = VerificationEngine().verify(spec, DATA)
    assert report.status == "violation"
    old_contracts = [c.model_dump(mode="json") for c in spec.contracts]
    fixed = apply_repair(spec, confirmed, report, repair, 1)
    assert fixed.target == spec.target and fixed.requirements == spec.requirements and fixed.sources == spec.sources
    assert [c.model_dump(mode="json") for c in fixed.contracts] == old_contracts
    assert VerificationEngine().verify(fixed, DATA).passed
    provider = RecordingProvider({"verifier": [repair.model_dump_json()]})
    agent = VerificationAgent(MeteredProvider(provider, compact_config()))
    suggested = agent.propose(confirmed, spec, report)
    assert suggested == repair
    payload = json.dumps(provider.requests[0].user_payload)
    assert "Keyboard" not in payload and "15800" not in payload and "expected" not in payload


def test_wrong_average_grain_and_duplicate_orders_are_detected():
    spec, _ = metric_pipeline("average_order")
    wrong = mutate(spec, "customer_revenue", inputs=["priced_items"],
                   aggregates=[Aggregate(function="avg", column="line_amount", alias="revenue")])
    report = VerificationEngine().verify(wrong, DATA)
    assert report.status == "violation"
    assert next(c for c in report.checks if c.id.endswith(":order_grain")).status == "violation"
    sources = {s.id: read_source(s, DATA) for s in spec.sources}
    sources["orders"].append(sources["orders"][0])
    report = VerificationEngine().verify(spec, DATA, source_rows=sources)
    assert report.status == "violation"
    assert next(c for c in report.checks if c.id == "customer_metric").status == "not_executed"


@pytest.mark.parametrize("value", ["NaN", "Infinity", "1; DROP TABLE orders", "1e100", "0.00000000001"])
def test_unsafe_or_unrepresentable_threshold_rejected(value):
    with pytest.raises(ValidationError):
        ResultThreshold(operator="gt", value=value)


def test_unknown_operator_and_text_comparison_rejected():
    spec, _ = metric_pipeline(threshold=ResultThreshold(operator="gt", value=3000))
    raw = spec.model_dump(mode="json")
    raw["operations"][-1]["operator"] = "execute"
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(raw)
    raw = spec.model_dump(mode="json")
    paid = next(op for op in raw["operations"] if op["id"] == "paid_orders")
    paid.update(kind="compare", operator="gt", value=0)
    del paid["equals"]
    with pytest.raises(ValidationError, match="numeric column"):
        PipelineSpec.model_validate(raw)


def test_unapproved_or_changed_contract_never_passes():
    spec, _ = metric_pipeline("order_count")
    document = spec.model_dump(mode="json")
    provenance = document["contracts"][0]["provenance"]
    provenance.update(status="proposed", confirmed_by=None, approval=None)
    report = VerificationEngine().verify(document, DATA)
    assert report.status == "not_executed"
    document = spec.model_dump(mode="json")
    document["contracts"][0]["relation"]["paid_status"] = "pending"
    report = VerificationEngine().verify(document, DATA)
    assert report.status == "not_executed"


@pytest.mark.parametrize("phrase,operator,value", [
    ("выше 3000", "gt", "3000"), ("не меньше 2850", "gte", "2850"),
    ("меньше 3000,50", "lt", "3000.50"), ("<= 3000", "lte", "3000"),
])
def test_typed_threshold_normalization(phrase, operator, value):
    texts = ["Посчитай выручку клиентов по оплаченным заказам.",
             "Умножь количество на цену для каждой позиции.", f"Оставь клиентов с суммой {phrase}."]
    requested = RequirementsSpec(request_id="natural", original_text=" ".join(texts),
        sources=demo_pipeline().sources,
        requirements=[ExtractedRequirement(id=f"r{i}", text=t, evidence=t) for i, t in enumerate(texts)], clarifications=[])
    selections = [RuleInterpretation(requirement_id="r0", rule_ids=["paid_only", "customer_total"]),
                  RuleInterpretation(requirement_id="r1", rule_ids=["line_value"]),
                  RuleInterpretation(requirement_id="r2", rule_ids=["metric_threshold"],
                                     threshold=ResultThreshold(operator=operator, value=value))]
    normalized = normalize_requirements(requested, selections)
    assert not normalized.clarifications, normalized.clarifications
    review = prepare_review(normalized)
    assert not review.gaps and review.parameters.threshold == selections[-1].threshold


def test_invented_threshold_and_conflicting_metric_are_blocked():
    text = "Посчитай средний чек по оплаченным заказам."
    requested = RequirementsSpec(request_id="bad", original_text=text, sources=demo_pipeline().sources,
        requirements=[ExtractedRequirement(id="r", text=text, evidence=text)], clarifications=[])
    normalized = normalize_requirements(requested, [RuleInterpretation(requirement_id="r",
        rule_ids=["paid_only", "customer_average_order", "metric_threshold"],
        threshold=ResultThreshold(operator="gt", value=3000))])
    assert normalized.clarifications
    spec, confirmed = metric_pipeline("order_count")
    extra = ExtractedRequirement(id="conflict", text="Average paid order value per customer_id", evidence=text)
    conflicting = confirmed.specification.model_copy(update={"requirements": confirmed.specification.requirements + [extra]})
    assert prepare_review(conflicting).gaps


@pytest.mark.parametrize("metric", ["order_count", "average_order"])
def test_normal_language_count_and_average(metric):
    text = ("Посчитай количество оплаченных заказов каждого клиента." if metric == "order_count" else
            "Посчитай средний чек по оплаченным заказам каждого клиента. "
            "Для каждой позиции умножь количество на цену.")
    sentences = text.split(". ")
    requested = RequirementsSpec(request_id="natural", original_text=text, sources=demo_pipeline().sources,
        requirements=[ExtractedRequirement(id=f"r{i}", text=t, evidence=t) for i, t in enumerate(sentences)], clarifications=[])
    choices = [RuleInterpretation(requirement_id="r0", rule_ids=["paid_only",
                "customer_order_count" if metric == "order_count" else "customer_average_order"])]
    if metric == "average_order":
        choices.append(RuleInterpretation(requirement_id="r1", rule_ids=["line_value"]))
    normalized = normalize_requirements(requested, choices)
    assert not normalized.clarifications, normalized.clarifications
    assert prepare_review(normalized).parameters.metric == metric


@pytest.mark.parametrize("metric", ["order_count", "average_order"])
def test_count_and_average_aggregate_repair(metric):
    spec, confirmed = metric_pipeline(metric)
    column = "order_id" if metric == "order_count" else "order_total"
    wrong = mutate(spec, "customer_revenue", aggregates=[Aggregate(function="sum", column=column, alias="revenue")])
    report = VerificationEngine().verify(wrong, DATA)
    assert report.status == "violation"
    repair = proposal("aggregate_flow", dict(kind="set_aggregate", group_id="customer_revenue",
                        function="count" if metric == "order_count" else "avg", column=column,
                        requirement_id="customer_total"))
    fixed = apply_repair(wrong, confirmed, report, repair, 1)
    assert VerificationEngine().verify(fixed, DATA).passed


def test_legacy_revenue_aggregate_repair():
    spec, confirmed = metric_pipeline("revenue")
    wrong = mutate(spec, "customer_revenue", aggregates=[Aggregate(function="avg", column="line_amount", alias="revenue")])
    report = VerificationEngine().verify(wrong, DATA)
    repair = RepairProposal(based_on_check_id="paid_revenue:aggregate_flow", requirement_ids=["customer_total"],
        explanation="Restore the approved revenue sum", patch=dict(kind="set_aggregate", group_id="customer_revenue",
        function="sum", column="line_amount", requirement_id="customer_total"))
    fixed = apply_repair(wrong, confirmed, report, repair, 1)
    assert VerificationEngine().verify(fixed, DATA).passed


def test_count_missing_paid_filter_repair():
    spec, confirmed = metric_pipeline("order_count")
    wrong = mutate(spec, "customer_revenue", inputs=["read_orders"])
    report = VerificationEngine().verify(wrong, DATA)
    repair = proposal("paid_filter", dict(kind="insert_filter", join_id="customer_revenue",
                        column="status", equals="paid", requirement_id="paid_only"))
    fixed = apply_repair(wrong, confirmed, report, repair, 1)
    assert VerificationEngine().verify(fixed, DATA).passed


def test_wrong_order_grain_binds_then_repairs_from_independent_diagnosis():
    spec, confirmed = metric_pipeline("average_order")
    wrong = mutate(spec, "order_totals", by=["customer_id"])
    requested = confirmed.specification
    reviewed = prepare_review(requested)
    reviewed = decide_review(requested, ContractDecision(revision=reviewed.revision, accept=True))
    wrong, error = bind_review(wrong.model_copy(update={"contracts": []}), requested, reviewed)
    assert not error
    report = VerificationEngine().verify(wrong, DATA)
    assert report.status == "violation"
    repair = proposal("order_grain", dict(kind="set_order_grain", group_id="order_totals",
                                          requirement_id="customer_total", column="order_id"))
    fixed = apply_repair(wrong, confirmed, report, repair, 1)
    assert fixed.contracts == wrong.contracts and fixed.target == wrong.target
    assert VerificationEngine().verify(fixed, DATA).passed
    forged = repair.model_copy(update={"based_on_check_id": "customer_metric:aggregate_flow"})
    with pytest.raises(RepairRejected):
        apply_repair(wrong, confirmed, report, forged, 1)
    forged = repair.model_copy(update={"patch": repair.patch.model_copy(update={"column": "quantity"})})
    with pytest.raises(RepairRejected):
        apply_repair(wrong, confirmed, report, forged, 1)


def test_threshold_repair_cannot_weaken_approved_value():
    spec, confirmed = metric_pipeline(threshold=ResultThreshold(operator="gt", value=3000))
    wrong = mutate(spec, "threshold_result", operator="lt")
    report = VerificationEngine().verify(wrong, DATA)
    repair = proposal("result_threshold", dict(kind="set_result_threshold", comparison_id="threshold_result",
                        threshold={"operator": "gt", "value": 0}, requirement_id="threshold_rule"))
    with pytest.raises(RepairRejected, match="diagnosed result predicate"):
        apply_repair(wrong, confirmed, report, repair, 1)


def test_unrequested_threshold_detected_and_removed_even_when_rows_match():
    spec, confirmed = metric_pipeline("average_order")
    original = next(op for op in spec.operations if op.id == spec.result)
    upstream = original.model_copy(update={"id": "pre_filter_average"})
    comparison = Compare(id=original.id, inputs=[upstream.id], output_schema=original.output_schema,
                         column="revenue", operator="gt", value=0)
    wrong = PipelineSpec.model_validate(spec.model_dump() | {
        "operations": [op for op in spec.operations if op.id != original.id] + [upstream, comparison],
        "dependencies": []})
    report = VerificationEngine().verify(wrong, DATA)
    assert next(c for c in report.checks if c.id == "customer_metric").status == "passed"
    assert report.status == "violation"
    repair = proposal("result_threshold", dict(kind="remove_result_threshold", comparison_id=original.id,
                                               requirement_id="customer_total"))
    fixed = apply_repair(wrong, confirmed, report, repair, 1)
    assert fixed.target == wrong.target and fixed.contracts == wrong.contracts
    assert VerificationEngine().verify(fixed, DATA).passed
    provider = RecordingProvider({"verifier": [repair.model_dump_json()]})
    suggested = VerificationAgent(MeteredProvider(provider, compact_config())).propose(confirmed, wrong, report)
    assert suggested == repair


def test_approved_threshold_cannot_be_removed():
    spec, confirmed = metric_pipeline(threshold=ResultThreshold(operator="gt", value=3000))
    wrong = mutate(spec, "threshold_result", operator="lt")
    report = VerificationEngine().verify(wrong, DATA)
    repair = proposal("result_threshold", dict(kind="remove_result_threshold", comparison_id="threshold_result",
                                               requirement_id="threshold_rule"))
    with pytest.raises(RepairRejected, match="unrequested terminal threshold"):
        apply_repair(wrong, confirmed, report, repair, 1)


def test_large_threshold_preserves_all_digits():
    value = "1234567890123456789012345678.123456789"
    threshold = ResultThreshold(operator="gt", value=value)
    assert threshold.canonical_value == value
    spec, _ = metric_pipeline(threshold=threshold)
    report = VerificationEngine().verify(spec, DATA)
    assert report.passed and not report.result
    assert value in report.sql


@pytest.mark.parametrize("values,expected", [
    (["1", "2"], "1.5"), (["2", None], "2"), ([None, None], None),
    (["1.0000000000", "1.0000000001"], "1.0000000001"),
    (["-1.0000000000", "-1.0000000001"], "-1.0000000001"),
])
def test_compiled_average_nulls_and_half_rounding(values, expected):
    import duckdb
    from backend.compiler import compile_pipeline
    raw = {
        "format_version": "1.0", "id": "average_precision",
        "sources": [{"id": "measurements", "file": "measurements.csv", "input_schema": {"columns": [
            {"name": "customer_id", "type": "integer"}, {"name": "value", "type": "decimal", "nullable": True}]}}],
        "requirements": [{"id": "average_value", "text": "Compute a numeric average"}],
        "operations": [], "contracts": [],
    }
    source_schema = raw["sources"][0]["input_schema"]
    output_schema = {"columns": [{"name": "customer_id", "type": "integer"},
                                {"name": "mean_value", "type": "decimal", "nullable": True}], "grain": ["customer_id"]}
    raw["operations"] = [{"kind": "read", "id": "read_values", "inputs": ["measurements"],
                          "output_schema": source_schema},
                         {"kind": "aggregate", "id": "averaged", "inputs": ["read_values"],
                          "by": ["customer_id"], "aggregates": [{"function": "avg", "column": "value", "alias": "mean_value"}],
                          "output_schema": output_schema}]
    raw["target"] = {"id": "average_output", "operation_id": "averaged", "output_schema": output_schema}
    spec = PipelineSpec.model_validate(raw)
    with duckdb.connect(":memory:") as database:
        database.execute('CREATE TABLE measurements(customer_id BIGINT, value DECIMAL(38,10))')
        database.executemany('INSERT INTO measurements VALUES (?, ?)', [(1, value) for value in values])
        result = database.execute(compile_pipeline(spec)).fetchall()
    assert result == [(1, Decimal(expected) if expected is not None else None)]


def test_recorded_qwen_plan_replays_and_unrequested_threshold_is_repaired():
    from agents.workflow import AgentWorkflow
    fixture = json.loads(Path("tests/fixtures/customer_average_qwen_plan.json").read_text(encoding="utf8"))
    requested = RequirementsSpec.model_validate(fixture["requirements"])
    confirmed = ConfirmedRequirements(specification=requested, confirmed_by="user")
    review = prepare_review(requested)
    review = decide_review(requested, ContractDecision(revision=review.revision, accept=True))
    provider = RecordingProvider({"architect": [json.dumps(fixture["plan"], ensure_ascii=False)]})
    result = AgentWorkflow(compact_config(), provider).design(confirmed, review=review)
    assert result.status == "ready", result.errors
    assert len(provider.requests) == 1
    bound, error = bind_review(result.proposal.pipeline, requested, review)
    assert not error
    report = VerificationEngine().verify(bound, DATA)
    assert report.status == "violation"
    assert next(c for c in report.checks if c.id == "customer_metric").status == "passed"
    repair = proposal("result_threshold", dict(kind="remove_result_threshold", comparison_id=bound.result,
                        requirement_id="req_1_customer_average_order"))
    fixed = apply_repair(bound, confirmed, report, repair, 1)
    assert VerificationEngine().verify(fixed, DATA).passed


@pytest.mark.parametrize("metric,fault", [("order_count", "aggregate"), ("average_order", "aggregate"),
    ("revenue", "threshold"), ("average_order", "order_grain"), ("average_order", "legacy_binding")])
def test_api_confirm_verify_repair_export_reload_for_new_metrics(metric, fault, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from importlib import import_module
    web = import_module("webapi.app")
    threshold = ResultThreshold(operator="gt", value=3000) if metric == "revenue" else None
    spec, _ = metric_pipeline(metric, threshold)
    first = {"order_count": "Посчитай количество оплаченных заказов каждого клиента.",
             "average_order": "Посчитай средний чек по оплаченным заказам каждого клиента.",
             "revenue": "Посчитай выручку каждого клиента по оплаченным заказам."}[metric]
    texts = [first]
    rules = [["paid_only", {"order_count": "customer_order_count",
              "average_order": "customer_average_order", "revenue": "customer_total"}[metric]]]
    if metric != "order_count":
        texts.append("Для каждой позиции умножь количество на цену.")
        rules.append(["line_value"])
    if threshold:
        texts.append("Оставь клиентов с выручкой выше 3000.")
        rules.append(["metric_threshold"])
    draft = {"requirements": [{"id": f"r{i}", "text": text, "evidence": f"quote_{i+1}"}
                               for i, text in enumerate(texts)],
             "interpretations": [{"requirement_id": f"r{i}", "rule_ids": selected,
                                  **({"threshold": threshold.model_dump(mode="json")}
                                     if "metric_threshold" in selected else {})}
                                 for i, selected in enumerate(rules)], "clarifications": []}
    ops = [{key: value for key, value in op.model_dump(mode="json").items() if key != "output_schema"}
           for op in spec.operations]
    for op in ops:
        op["requirement_ids"] = ["r0"]
        if threshold and op["kind"] == "compare":
            op["operator"] = "lt"
        if fault in {"order_grain", "legacy_binding"} and op["id"] == "order_totals":
            op["by"] = ["customer_id"]
        if fault == "aggregate" and op["id"] == "customer_revenue":
            op["aggregates"][0]["function"] = "sum"
    plan = {"operations": ops, "target_operation_id": spec.result,
            "decisions": [{"decision": "Compute a customer metric", "rationale": "Confirmed request",
                           "requirement_ids": ["r0"]}]}
    repair = (proposal("result_threshold", dict(kind="set_result_threshold", comparison_id="threshold_result",
               threshold=threshold.model_dump(mode="json"), requirement_id="r2")) if threshold else
              proposal("aggregate_flow", dict(kind="set_aggregate", group_id="customer_revenue",
               function="count" if metric == "order_count" else "avg",
               column="order_id" if metric == "order_count" else "order_total",
               requirement_id="r0_customer_order_count" if metric == "order_count" else "r0_customer_average_order")))
    if fault in {"order_grain", "legacy_binding"}:
        repair = proposal("order_grain", dict(kind="set_order_grain", group_id="order_totals",
                           requirement_id="r0_customer_average_order"))
    provider = RecordingProvider({"analyst": [json.dumps(draft, ensure_ascii=False)],
        "architect": [json.dumps(plan)], "developer": [json.dumps({"feasible": True})] * 2,
        "verifier": [repair.model_dump_json()]})
    for name, value in {"LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "local-fixture",
                        "LLM_ENDPOINT": compact_config().endpoint, "LLM_API_KEY": "test-placeholder",
                        "LLM_MAX_ELAPSED_SECONDS": "600"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(web, "provider_from_config", lambda _: provider)
    orchestration = import_module("agents.orchestrator")
    current_binding = orchestration.bind_review
    if fault == "legacy_binding":
        monkeypatch.setattr(orchestration, "bind_review", lambda spec, *_: (spec, "Legacy alias binding failed"))
    with TestClient(web.create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": metric}).json()["id"]
        for filename in ("orders.csv", "order_items.csv"):
            response = client.put(f"/api/projects/{project}/sources/{filename}", content=(DATA / filename).read_bytes(),
                                  headers={"content-type": "text/csv"})
            assert response.status_code == 201
        created = client.post(f"/api/projects/{project}/runs", json={"task_text": " ".join(texts),
            "source_ids": ["orders", "order_items"], "provider_mode": "real", "defer_verification": True})
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        path = f"/api/runs/{run_id}"
        pending = wait_status(client, run_id, {"awaiting_confirmation", "failed", "needs_clarification"})
        assert pending["status"] == "awaiting_confirmation", pending
        assert not pending["contract_review"]["gaps"]
        assert [r.agent for r in provider.requests] == ["analyst"]
        assert client.post(path + "/confirm", headers={"X-Run-Version": str(pending["run_version"])},
            json={"revision": pending["contract_review"]["revision"], "accept": True}).status_code == 202
        ready = wait_status(client, run_id, {"ready_for_verification", "failed"})
        assert ready["status"] == "ready_for_verification", ready
        assert client.post(path + "/verify", headers={"X-Run-Version": str(ready["run_version"])}).status_code == 202
        failed = wait_status(client, run_id, {"verification_failed", "failed", "verification_incomplete"})
        if fault == "legacy_binding":
            assert failed["status"] == "verification_incomplete", failed
            monkeypatch.setattr(orchestration, "bind_review", current_binding)
            assert client.post(path + "/verify", headers={"X-Run-Version": str(failed["run_version"])}).status_code == 202
            failed = wait_status(client, run_id, {"verification_failed", "failed", "verification_incomplete"})
        assert failed["status"] == "verification_failed", failed
        assert client.post(path + "/repair", headers={"X-Run-Version": str(failed["run_version"])}).status_code == 202
        done = wait_status(client, run_id, {"completed", "failed", "repair_refused", "needs_clarification"})
        assert done["status"] == "completed", done
        detail = client.get(path + "/detail").json()
        assert [attempt["report"]["status"] for attempt in detail["attempts"]] == ["violation", "passed"]
        if fault == "legacy_binding":
            assert detail["attempts"][0]["earlier_reports"][0]["report"]["status"] == "not_executed"
        for suffix in ("spec.json", "report.json", "pipeline.sql", "result.csv"):
            assert client.get(path + "/" + suffix).status_code == 200
        for request in provider.requests:
            assert "Keyboard" not in json.dumps(request.user_payload, ensure_ascii=False)
    with TestClient(web.create_app(tmp_path)) as client:
        assert client.get(path).json()["status"] == "completed"
