"""Regressions from the live local-model acceptance, without network calls."""
from pathlib import Path
import json
import pytest

from fastapi.testclient import TestClient

from agents.contract_review import bind_review, decide_review, prepare_review
from agents.models import ContractDecision
from backend.demo import demo_pipeline
from backend.stock_demo import stock_pipeline
from backend.models import PipelineSpec
from backend.models import Derive, Filter, Group, Join, Read
from backend.verification_engine import VerificationEngine
from backend.spec_validation import recompute_operation_schemas
from agents.orchestrator import evidence_fingerprint
from tests.test_agent_cycle import review_requirements
from tests.test_run_checkpoints import confirm, pending_run
from tests.test_web_flow import wait_status
from tests.test_agents import analyzed, compact_config, compact_plan_payload
from agents.models import ConfirmedRequirements
from agents.provider import DemoMockProvider, ScriptedMockProvider
from agents.workflow import AgentWorkflow
from tests.test_role_boundaries import RecordingProvider
from webapi.app import create_app


@pytest.mark.parametrize("texts", [
    [
        "Суммировать стоимость позиций по customer_id для каждого клиента, используя только оплаченные заказы.",
        "Оплаченный заказ должен иметь status = 'paid'.",
        "Стоимость позиции в заказе рассчитывается как quantity * unit_price.",
        "Нужно связать таблицы orders и order_items по ключу order_id.",
        "Вывести результат в виде customer_id и суммы выручки (revenue).",
    ],
    [
        "Calculate the total revenue per customer by summing the value of order items from paid orders only.",
        "A paid order is defined by status = 'paid'.",
        "The value of each order item is calculated as quantity multiplied by unit_price.",
        "Join the orders and order_items tables on order_id.",
        "Sum the item values by customer_id and return customer_id and total revenue.",
    ],
])
def test_live_revenue_wording_preserves_complete_evidence(texts):
    document = demo_pipeline().model_dump(mode="json")
    document["contracts"] = []
    document["requirements"] = [{"id": f"req_{i}", "text": text} for i, text in enumerate(texts, 1)]
    aliases = {"paid_only": "req_2", "line_price": "req_3", "customer_total": "req_1"}
    for operation in document["operations"]:
        operation["requirement_ids"] = [aliases[key] for key in operation["requirement_ids"]]
    spec = PipelineSpec.model_validate(document)
    requirements = review_requirements(spec)
    pending = prepare_review(requirements)
    assert not pending.gaps
    approved = decide_review(requirements, ContractDecision(revision=pending.revision, accept=True))
    bound, error = bind_review(spec, requirements, approved)
    assert error is None
    report = VerificationEngine().verify(bound, Path("examples"))
    assert report.passed
    coverage = next(check for check in report.checks if check.id == "verification_coverage")
    assert all(value["status"] == "passed" for value in coverage.observed.values())
    for index in range(len(texts)):
        edited = spec.model_dump(mode="json")
        edited["requirements"][index]["text"] += " Оставить только выручку выше 100000."
        review = prepare_review(review_requirements(PipelineSpec.model_validate(edited)))
        assert any(f"req_{index + 1} —" in gap for gap in review.gaps)


def test_unconfirmed_review_refreshes_after_catalog_change(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        _, pending = pending_run(client)
        path = f"/api/runs/{pending['id']}"
        saved = client.get(path + "/detail").json()
        saved["contract_review"].update(revision="0" * 64, gaps=["Previous catalog lacked this wording"])
        app.state.store.update_run(pending["id"], result_json=json.dumps(saved))
        refreshed = client.get(path).json()
        assert refreshed["contract_review"] == pending["contract_review"]
        assert client.post(path + "/confirm", headers={"X-Run-Version": str(refreshed["run_version"])},
                           json={"revision": "0" * 64, "accept": True}).status_code == 409
        assert confirm(client, refreshed).status_code == 202
        assert wait_status(client, pending["id"], {"ready_for_verification"})["status"] == "ready_for_verification"


def test_source_reference_resolves_only_to_an_unambiguous_existing_read():
    _, pending = analyzed()
    confirmed = ConfirmedRequirements(specification=pending.requirements, confirmed_by="user")
    plan = compact_plan_payload()
    next(op for op in plan["operations"] if op["id"] == "paid_orders")["inputs"] = ["orders"]
    provider = ScriptedMockProvider({"architect": [json.dumps(plan)]})
    result = AgentWorkflow(compact_config(), provider).design(confirmed)
    assert result.status == "ready"
    filtered = next(op for op in result.proposal.pipeline.operations if op.id == "paid_orders")
    assert filtered.inputs == ["read_orders"]
    plan["operations"].append({"id": "second_orders_read", "kind": "read", "inputs": ["orders"]})
    ambiguous = AgentWorkflow(compact_config(), ScriptedMockProvider({"architect": [json.dumps(plan)]}),
                              max_repair_attempts=0).design(confirmed)
    assert ambiguous.status == "failed"
    assert ambiguous.errors[0].details[0]["location"].endswith("inputs")


@pytest.mark.parametrize("fault", [None, "wrong_join", "wrong_formula"])
def test_item_calculation_before_join_uses_aggregation_population(fault):
    spec = demo_pipeline()
    operations = []
    for operation in spec.operations:
        updates = {}
        if operation.id == "priced_items":
            updates["inputs"] = ["read_items"]
            if fault == "wrong_formula":
                updates["multiply"] = ("unit_price", "unit_price")
        elif operation.id == "joined_items":
            updates["inputs"] = ["paid_orders", "priced_items"]
            if fault == "wrong_join":
                updates["right_on"] = "quantity"
        elif operation.id == "customer_revenue":
            updates["inputs"] = ["joined_items"]
        operations.append(operation.model_copy(update=updates))
    provisional = spec.model_copy(update={"operations": operations, "dependencies": []})
    candidate = PipelineSpec.model_validate(provisional.model_dump(mode="python") | {
        "operations": recompute_operation_schemas(provisional)})
    report = VerificationEngine().verify(candidate, Path("examples"))
    if fault is None:
        assert report.passed
        assert report.result == [{"customer_id": 1, "revenue": 55000}]
    else:
        check_id = "paid_revenue:join_keys" if fault == "wrong_join" else "paid_revenue:line_amount"
        assert report.status == "violation"
        assert next(check for check in report.checks if check.id == check_id).status == "violation"


def test_report_fingerprint_includes_verifier_revision(monkeypatch):
    spec = demo_pipeline()
    previous = evidence_fingerprint(spec, Path("examples"))
    monkeypatch.setattr(VerificationEngine, "revision", "changed-oracle")
    assert evidence_fingerprint(spec, Path("examples")) != previous


def test_live_stock_wording_preserves_the_subtraction_and_full_product_set():
    document = stock_pipeline().model_dump(mode="json")
    document["contracts"] = []
    texts = ["Only receipt and shipment are valid movement types.",
             "Balance is calculated as receipt quantity minus shipment quantity.",
             "A balance record must be returned for every product, including those with no movements."]
    for requirement, text in zip(document["requirements"], texts, strict=True):
        requirement["text"] = text
    spec = PipelineSpec.model_validate(document)
    requirements = review_requirements(spec)
    review = prepare_review(requirements)
    assert not review.gaps
    approved = decide_review(requirements, ContractDecision(revision=review.revision, accept=True))
    bound, error = bind_review(spec, requirements, approved)
    assert error is None
    assert VerificationEngine().verify(bound, Path("examples/stock")).passed
    document["requirements"][1]["text"] = texts[1].replace("minus", "plus")
    assert prepare_review(review_requirements(PipelineSpec.model_validate(document))).gaps


@pytest.mark.parametrize("fixture,accept,has_examples", [
    (stock_pipeline, True, True), (stock_pipeline, False, False), (demo_pipeline, True, False),
])
def test_category_syntax_examples_require_an_approved_stock_contract(fixture, accept, has_examples):
    requirements = review_requirements(fixture())
    pending = prepare_review(requirements)
    review = decide_review(requirements, ContractDecision(revision=pending.revision, accept=accept))
    provider = RecordingProvider({"architect": ["{}"]})
    workflow = AgentWorkflow(compact_config(), provider, max_repair_attempts=0)
    workflow.design(ConfirmedRequirements(specification=requirements, confirmed_by="user"), review=review)
    request = provider.requests[0]
    assert ("sum_incoming" in request.system_prompt) is has_examples
    assert ("approved_contract" in request.user_payload) is accept


@pytest.mark.parametrize("fault", [None, "reverse", "unfiltered"])
def test_stock_aliases_follow_filtered_lineage_through_product_joins(fault):
    reference = stock_pipeline()
    reads = [op for op in reference.operations if isinstance(op, Read)]
    product_read = next(op for op in reads if op.inputs == ["products"])
    movement_read = next(op for op in reads if op.inputs == ["stock_movements"])
    filters = {op.id: op for op in reference.operations if isinstance(op, Filter)}
    groups = {filters[op.inputs[0]].equals: op for op in reference.operations if isinstance(op, Group)}
    product_schema = next(source.input_schema for source in reference.sources if source.id == "products")
    joins = {category: Join(id=f"products_{category}", inputs=[product_read.id,
                movement_read.id if category == "receipt" and fault == "unfiltered" else groups[category].inputs[0]],
                output_schema=product_schema, how="left", left_on="product_id", right_on="product_id")
             for category in ("receipt", "shipment")}
    aliases = {"receipt": "receipt_total", "shipment": "shipment_total"}
    operations = []
    calculation = next(op for op in reference.operations if isinstance(op, Derive))
    for operation in reference.operations:
        if isinstance(operation, Group):
            category = filters[operation.inputs[0]].equals
            operation = operation.model_copy(update={
                "inputs": [joins[category].id],
                "aggregates": [aggregate.model_copy(update={"alias": aliases[category]})
                               for aggregate in operation.aggregates],
            })
        elif operation.id == calculation.id:
            operands = (aliases["receipt"], aliases["shipment"])
            operation = operation.model_copy(update={"subtract": tuple(reversed(operands))
                                                     if fault == "reverse" else operands})
        operations.append(operation)
    operations.extend(joins.values())
    provisional = reference.model_copy(update={"operations": operations, "contracts": [], "dependencies": [],
        "target": reference.target.model_copy(update={"operation_id": calculation.id})})
    inferred = recompute_operation_schemas(provisional)
    output_schema = next(op.output_schema for op in inferred if op.id == calculation.id)
    candidate = PipelineSpec.model_validate(provisional.model_dump(mode="python") | {
        "operations": inferred, "target": provisional.target.model_copy(update={"output_schema": output_schema})})
    requirements = review_requirements(candidate)
    pending = prepare_review(requirements)
    approved = decide_review(requirements, ContractDecision(revision=pending.revision, accept=True))
    bound, error = bind_review(candidate, requirements, approved)
    if fault == "unfiltered":
        assert error is not None and not bound.contracts
        return
    assert error is None
    report = VerificationEngine().verify(bound, Path("examples/stock"))
    assert report.passed is (fault is None)
    if fault == "reverse":
        assert next(check for check in report.checks if check.id == "stock_balance:sign").status == "violation"


def test_original_demo_wording_is_covered_when_the_analyst_preserves_quotes():
    document = demo_pipeline().model_dump(mode="json")
    document["contracts"] = []
    paid_and_total, price = DemoMockProvider.DEMO_TEXT.split(". ")
    wording = {"paid_only": paid_and_total, "line_price": price, "customer_total": paid_and_total}
    for requirement in document["requirements"]:
        requirement["text"] = wording[requirement["id"]]
    spec = PipelineSpec.model_validate(document)
    requirements = review_requirements(spec)
    review = prepare_review(requirements)
    assert not review.gaps
    approved = decide_review(requirements, ContractDecision(revision=review.revision, accept=True))
    bound, error = bind_review(spec, requirements, approved)
    assert error is None and VerificationEngine().verify(bound, Path("examples")).passed
