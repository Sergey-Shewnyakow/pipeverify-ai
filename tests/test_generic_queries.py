"""General selections and aggregates with in-memory independent expectations."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agents.contract_review import bind_review, decide_review, prepare_review
from agents.models import (ConfirmedRequirements, ContractDecision, ExtractedRequirement,
                           RebuildQueryRepair, RepairProposal, RequirementsSpec)
from agents.normalization import normalize_requirements
from agents.roles import PipelineArchitect
from agents.verifier import apply_repair
from agents.workflow import AgentWorkflow
from agents.provider import ProviderConfig, ScriptedMockProvider
from backend.demo import demo_pipeline
from backend.models import (Column, Distinct, Filter, Join, PipelineSpec, QueryRelation,
                            Requirement, Schema, Source)
from backend.query_planning import build_query_pipeline
from backend.query_semantics import evaluate_query, validate_query
from backend.spec_validation import recompute_operation_schemas
from backend.verification_engine import VerificationEngine


TEXT = "Выведи какие товары были куплены у таких заказов статус paid. Сохрани каждую позицию и повторы товаров."


def ref(column, source=None):
    return {"source": source, "column": column}


def paid_query(distinct=False):
    return QueryRelation.model_validate({"source": "orders",
        "joins": [{"source": "order_items", "how": "inner", "left": ref("order_id", "orders"), "right_column": "order_id"}],
        "filters": [{"column": ref("status", "orders"), "operator": "eq", "value": "paid"}],
        "columns": [{"column": ref("product", "order_items"), "alias": "product"}], "distinct": distinct})


def rows():
    return {"orders": [
        {"order_id": 1, "customer_id": 10, "status": "paid"},
        {"order_id": 2, "customer_id": 20, "status": "cancelled"},
        {"order_id": 3, "customer_id": 10, "status": "paid"},
        {"order_id": 4, "customer_id": 30, "status": "paid"}],
        "order_items": [
            {"order_id": 1, "product": "Keyboard", "quantity": 2, "unit_price": Decimal("10.00")},
            {"order_id": 2, "product": "Excluded", "quantity": 9, "unit_price": Decimal("99.00")},
            {"order_id": 3, "product": "Keyboard", "quantity": 1, "unit_price": Decimal("15.00")},
            {"order_id": 3, "product": "Cable", "quantity": 3, "unit_price": Decimal("5.00")}]}


def reviewed(query=None, sources=None, text=TEXT):
    return RequirementsSpec(request_id="generic", original_text=text,
        sources=sources or demo_pipeline().sources,
        requirements=[ExtractedRequirement(id="requested_result", text=text, evidence=text)],
        clarifications=[], query=query or paid_query())


def bound(query=None, sources=None, text=TEXT):
    req = reviewed(query, sources, text)
    spec = build_query_pipeline(req.query, req.sources, [Requirement(id=r.id, text=r.text) for r in req.requirements])
    review = prepare_review(req)
    assert review.oracle == "query_result" and not review.gaps
    assert bind_review(spec, req, review)[0].contracts == []
    approved = decide_review(req, ContractDecision(revision=review.revision, accept=True))
    spec, error = bind_review(spec, req, approved)
    assert error is None
    return req, spec


def verify(spec, data=None):
    return VerificationEngine().verify(spec, Path("."), source_rows=rows() if data is None else data)


@pytest.mark.parametrize("distinct", [False, True])
def test_paid_products_keep_correct_multiplicity(distinct):
    _, spec = bound(paid_query(distinct))
    report = verify(spec)
    assert report.passed, report.model_dump()
    products = [item["product"] for item in report.result]
    assert sorted(products) == sorted(["Keyboard", "Cable"] if distinct else ["Keyboard", "Keyboard", "Cable"])
    assert any(op.kind == "distinct" for op in spec.operations) == distinct
    assert next(c for c in report.checks if c.id == "verification_coverage").status == "passed"


@pytest.mark.parametrize("fault", ["missing_filter", "wrong_join", "wrong_value", "wrong_distinct"])
def test_intentionally_faulty_dags_fail_independent_query_check(fault):
    _, spec = bound()
    changed = []
    for operation in spec.operations:
        if isinstance(operation, Filter):
            if fault == "missing_filter":
                continue
            elif fault == "wrong_value":
                operation = operation.model_copy(update={"equals": "cancelled"})
        if isinstance(operation, Join) and fault == "wrong_join":
            left = next(op for op in spec.operations if op.id == operation.inputs[0])
            operation = operation.model_copy(update={"left_on": left.output_schema.columns[1].name})
        changed.append(operation)
    if fault == "missing_filter":
        removed = next(op for op in spec.operations if isinstance(op, Filter))
        changed = [op.model_copy(update={"inputs": [removed.inputs[0] if node == removed.id else node for node in op.inputs]})
                   for op in changed]
    if fault == "wrong_distinct":
        last = changed[-1]
        changed[-1] = last.model_copy(update={"id": "before_wrong_distinct"})
        changed.append(Distinct(id=last.id, inputs=["before_wrong_distinct"], output_schema=last.output_schema))
    provisional = spec.model_copy(update={"operations": changed, "dependencies": []})
    operations = recompute_operation_schemas(provisional)
    target_schema = next(op.output_schema for op in operations if op.id == spec.result)
    # Grain change requires a fresh approval digest because the saved target is part of the approval.
    candidate = PipelineSpec.model_validate(provisional.model_dump(mode="python") |
        {"operations": operations, "target": spec.target.model_copy(update={"output_schema": target_schema})})
    if candidate.target != spec.target:
        from backend.requirement_coverage import contract_scope_digest
        candidate.contracts[0].provenance.approval.scope_digest = contract_scope_digest(candidate, candidate.contracts[0])
    report = verify(candidate)
    assert report.status == "violation", report.model_dump()
    assert next(c for c in report.checks if c.id == "query_result").status == "violation"


def test_empty_result_is_valid_when_no_orders_are_paid():
    _, spec = bound()
    data = rows()
    for row in data["orders"]:
        row["status"] = "pending"
    report = verify(spec, data)
    assert report.passed and report.result == []


def test_generic_grouping_calculation_and_having():
    query = paid_query().model_dump(mode="python")
    query.update(calculations=[{"alias": "amount", "operator": "multiply",
                  "left": ref("quantity", "order_items"), "right": ref("unit_price", "order_items")}],
        group_by=[ref("product", "order_items")], aggregates=[
            {"function": "sum", "column": ref("amount"), "alias": "total"},
            {"function": "count", "column": None, "alias": "positions"},
            {"function": "avg", "column": ref("quantity", "order_items"), "alias": "average_quantity"}],
        having=[{"column": ref("total"), "operator": "gte", "value": 20}],
        columns=[{"column": ref("product", "order_items"), "alias": "product"},
                 {"column": ref("total"), "alias": "total"}, {"column": ref("positions"), "alias": "positions"},
                 {"column": ref("average_quantity"), "alias": "average_quantity"}])
    _, spec = bound(QueryRelation.model_validate(query))
    report = verify(spec)
    assert report.passed, report.model_dump()
    assert report.result == [{"product": "Keyboard", "total": Decimal("35.00"),
                              "positions": 2, "average_quantity": Decimal("1.50")}]


def test_plain_language_units_are_summed_and_counting_positions_is_a_fault():
    text = "Выведи товары и сколько купили. Учитывай только оплаченные заказы."
    query = paid_query().model_dump(mode="json")
    query.update(group_by=[ref("product", "order_items")], aggregates=[
        {"function": "sum", "column": ref("quantity", "order_items"), "alias": "purchased_units"}],
        columns=[{"column": ref("product", "order_items"), "alias": "product"},
                 {"column": ref("purchased_units"), "alias": "purchased_units"}])
    req, spec = bound(QueryRelation.model_validate(query), text=text)
    review = prepare_review(req)
    description = next(rule.description for rule in review.rules if rule.kind == "group")
    assert "Сложить" in description and "количество единиц" in description and "товар" in description
    assert "SUM" not in description and "order_items" not in description
    report = verify(spec)
    assert report.passed and sorted(report.result, key=lambda row: row["product"]) == [
        {"product": "Cable", "purchased_units": 3}, {"product": "Keyboard", "purchased_units": 3}]
    changed = spec.model_dump(mode="python")
    for operation in changed["operations"]:
        if operation["kind"] == "aggregate":
            operation["aggregates"][0].update(function="count", column=None)
    faulty = PipelineSpec.model_validate(changed)
    failed = verify(faulty)
    assert failed.status == "violation"
    assert next(check for check in failed.checks if check.id == "query_result").status == "violation"


@pytest.mark.parametrize("function,column,fragment", [
    ("count", None, "Посчитать строки"), ("count", ref("quantity", "order_items"), "Посчитать непустые"),
    ("avg", ref("quantity", "order_items"), "среднее значение"),
])
def test_plain_review_distinguishes_units_rows_and_average(function, column, fragment):
    query = paid_query().model_dump(mode="json")
    query.update(aggregates=[{"function": function, "column": column, "alias": "measure"}],
        columns=[{"column": ref("measure"), "alias": "measure"}])
    review = prepare_review(reviewed(QueryRelation.model_validate(query)))
    description = next(rule.description for rule in review.rules if rule.kind == "group")
    assert fragment in description and "Один общий итог" in description


def test_plain_review_preserves_arbitrary_field_names_and_unrestricted_scope():
    query = paid_query().model_dump(mode="json")
    query["filters"] = []
    req = reviewed(QueryRelation.model_validate(query))
    review = prepare_review(req)
    assert "фильтры строк не заданы" in review.applicability
    changed = req.model_copy(update={"query": req.query.model_copy(update={"distinct": True})})
    assert prepare_review(changed).revision != review.revision
    from agents.models import ReviewRule
    assert "description" not in ReviewRule(kind="select", expression="old", requirement_ids=[]).model_dump()


@pytest.mark.parametrize("empty", [False, True])
def test_global_aggregates_without_group_keys(empty):
    query = QueryRelation.model_validate({"source": "order_items", "distinct": False,
        "aggregates": [{"function": "count", "alias": "count"},
                       {"function": "sum", "column": ref("quantity", "order_items"), "alias": "quantity"}],
        "columns": [{"column": ref("count"), "alias": "count"}, {"column": ref("quantity"), "alias": "quantity"}]})
    _, spec = bound(query)
    data = rows()
    if empty:
        data["order_items"] = []
    report = verify(spec, data)
    assert report.passed, report.model_dump()
    assert report.result == [{"count": 0 if empty else 4, "quantity": None if empty else 15}]


def test_arbitrary_source_names_and_nullable_distinct():
    source = Source(id="catalog", kind="csv", file="catalog.csv",
        input_schema=Schema(columns=[Column(name="title", type="text", nullable=True)]))
    query = QueryRelation.model_validate({"source": "catalog", "distinct": True,
        "columns": [{"column": ref("title", "catalog"), "alias": "name"}]})
    _, spec = bound(query, [source], "Выведи уникальные названия из catalog.")
    report = verify(spec, {"catalog": [{"title": None}, {"title": None}, {"title": "A"}]})
    assert report.passed and report.result == [{"name": None}, {"name": "A"}]


def test_left_join_preserves_unmatched_entities_and_nulls():
    query = paid_query().model_dump(mode="python")
    query["joins"][0]["how"] = "left"
    query["columns"] = [{"column": ref("order_id", "orders"), "alias": "order_id"},
                        {"column": ref("product", "order_items"), "alias": "product"}]
    _, spec = bound(QueryRelation.model_validate(query))
    report = verify(spec)
    assert report.passed, report.model_dump()
    assert {"order_id": 4, "product": None} in report.result


@pytest.mark.parametrize("change", ["source", "column", "join_type", "calculation", "sql", "duplicate_alias"])
def test_invalid_or_executable_query_inputs_are_rejected(change):
    query = paid_query().model_dump(mode="python")
    if change == "source":
        query["source"] = "unknown"
    elif change == "column":
        query["columns"][0]["column"]["column"] = "unknown"
    elif change == "join_type":
        query["joins"][0]["right_column"] = "product"
    elif change == "calculation":
        query["calculations"] = [{"alias": "bad", "operator": "eval", "left": ref("quantity", "order_items"),
                                  "right": ref("unit_price", "order_items")}]
    elif change == "sql":
        query["sql"] = "DROP TABLE orders"
    else:
        query["columns"] *= 2
    with pytest.raises((ValueError, ValidationError)):
        q = QueryRelation.model_validate(query)
        validate_query(q, demo_pipeline().sources)


def test_contract_confirmation_is_invalidated_by_a_requirement_or_query_edit():
    req, spec = bound()
    query = req.query.model_copy(update={"distinct": True})
    changed = req.model_copy(update={"query": query})
    old = prepare_review(req)
    with pytest.raises(ValueError):
        decide_review(changed, ContractDecision(revision=old.revision, accept=True))
    contract = spec.contracts[0].model_copy(update={"relation": query})
    mutated = PipelineSpec.model_validate(spec.model_dump(mode="python") | {"contracts": [contract]})
    assert verify(mutated).status == "not_executed"


def test_query_rebuild_is_allowlisted_and_preserves_approved_contract():
    req, spec = bound()
    operations = [op.model_copy(update={"equals": "cancelled"}) if isinstance(op, Filter) else op for op in spec.operations]
    wrong = PipelineSpec.model_validate(spec.model_dump(mode="python") | {"operations": operations})
    report = verify(wrong)
    proposal = RepairProposal(based_on_check_id="query_result", requirement_ids=["requested_result"],
        explanation="Rebuild the approved query", patch=RebuildQueryRepair(kind="rebuild_query", requirement_id="requested_result"))
    repaired = apply_repair(wrong, ConfirmedRequirements(specification=req, confirmed_by="benchmark_curator"), report, proposal, 1)
    assert repaired.contracts == wrong.contracts and repaired.target == wrong.target
    assert verify(repaired).passed


def test_analyst_generic_query_and_architect_workflow_preserve_confirmation_boundary():
    query = paid_query()
    draft = {"requirements": [{"id": "requested_result", "text": TEXT, "evidence": TEXT}],
             "clarifications": [], "interpretations": [], "query": query.model_dump(mode="json")}
    class Model(ScriptedMockProvider):
        def complete(self, request, config):
            if request.agent == "architect":
                from agents.provider import CompletionResponse
                return CompletionResponse(json.dumps(request.user_payload["draft_plan"]), config.model, 12, 8)
            return super().complete(request, config)
    config = ProviderConfig(provider="openai_compatible", model="test-model", api_key="test-key",
                            endpoint="http://127.0.0.1:11434/v1/chat/completions")
    workflow = AgentWorkflow(config, Model({"analyst": [json.dumps(draft)]}))
    pending = workflow.analyze("generic", TEXT, demo_pipeline().sources)
    assert pending.status == "awaiting_confirmation", pending.errors
    assert pending.provider_stats.requests == 1
    req = pending.requirements
    review = prepare_review(req)
    assert {r.kind for r in review.rules} >= {"filter", "join", "select", "distinct"}
    designed = workflow.design(ConfirmedRequirements(specification=req, confirmed_by="benchmark_curator"),
        previous=pending, review=decide_review(req, ContractDecision(revision=review.revision, accept=True)))
    assert designed.status == "ready", designed.errors


def test_unsupported_conditions_cannot_be_silently_removed():
    for extra in ("Отсортируй по названию.", "Оставь первые 5.", "Статус paid или cancelled."):
        req = reviewed(text=TEXT + " " + extra)
        result = normalize_requirements(req, [])
        assert result.clarifications
        with pytest.raises(ValueError):
            decide_review(result, ContractDecision(revision=prepare_review(result).revision, accept=True))


def test_decimal_calculation_chain_matches_declared_scale():
    source = Source(id="values_table", kind="csv", file="values_table.csv",
        input_schema=Schema(columns=[Column(name="a", type="decimal"), Column(name="b", type="decimal")]))
    calculations = []
    for index in range(12):
        calculations.append({"alias": f"value_{index}", "operator": "multiply",
            "left": ref("a", "values_table") if index == 0 else ref(f"value_{index - 1}"),
            "right": ref("b", "values_table")})
    query = QueryRelation.model_validate({"source": "values_table", "distinct": False,
        "calculations": calculations, "columns": [{"column": ref("value_11"), "alias": "value"}]})
    _, spec = bound(query, [source], "Последовательно умножь a на b двенадцать раз.")
    report = verify(spec, {"values_table": [{"a": Decimal("0.11"), "b": Decimal("0.12")}]})
    assert report.passed and report.result == [{"value": Decimal("0")}]


def test_numeric_equality_and_null_join_keys():
    sources = demo_pipeline().sources
    sources[0] = sources[0].model_copy(update={"input_schema": Schema(columns=[
        c.model_copy(update={"nullable": True}) if c.name == "order_id" else c
        for c in sources[0].input_schema.columns], grain=[])})
    query = paid_query().model_dump(mode="python")
    query["filters"].append({"column": ref("unit_price", "order_items"), "operator": "eq", "value": "10.00"})
    _, spec = bound(QueryRelation.model_validate(query), sources)
    data = rows()
    data["orders"].append({"order_id": None, "customer_id": 99, "status": "paid"})
    report = verify(spec, data)
    assert report.passed and report.result == [{"product": "Keyboard"}]


def test_planner_handles_identifiers_used_by_requirements():
    requirements = [Requirement(id=identifier, text="A confirmed query")
                    for identifier in ("query_output", "query_target", "query_step_0", "query_result")]
    spec = build_query_pipeline(paid_query(), demo_pipeline().sources, requirements)
    assert spec.result not in {r.id for r in requirements}


def test_datetime_literal_is_normalized_to_source_utc_semantics():
    from datetime import datetime
    source = Source(id="events", kind="csv", file="events.csv",
        input_schema=Schema(columns=[Column(name="at", type="datetime")]))
    query = QueryRelation.model_validate({"source": "events", "distinct": False,
        "filters": [{"column": ref("at", "events"), "operator": "eq", "value": "2026-01-01T10:00:00+03:00"}],
        "columns": [{"column": ref("at", "events"), "alias": "event_at"}]})
    _, spec = bound(query, [source], "Выведи событие в указанный момент времени.")
    report = verify(spec, {"events": [{"at": datetime(2026, 1, 1, 7)}, {"at": datetime(2026, 1, 1, 10)}]})
    assert report.passed and report.result == [{"event_at": datetime(2026, 1, 1, 7)}]


def test_quoted_sql_like_value_is_only_a_literal_and_inputs_are_preserved():
    query = paid_query().model_dump(mode="python")
    query["filters"].append({"column": ref("product", "order_items"), "operator": "eq",
                             "value": "x'; DROP TABLE orders; --"})
    _, spec = bound(QueryRelation.model_validate(query))
    data = rows()
    preserved = deepcopy(data)
    report = verify(spec, data)
    assert report.passed and report.result == []
    assert data == preserved


def test_supported_literal_named_or_does_not_trigger_an_unsupported_operator():
    query = paid_query().model_dump(mode="python")
    query["filters"][0]["value"] = "OR"
    req = reviewed(QueryRelation.model_validate(query), text="Выведи товары заказов со статусом 'OR'.")
    assert not normalize_requirements(req, []).clarifications


@pytest.mark.parametrize("mode", ["qwen", "deepseek", "hybrid"])
def test_generic_query_through_http_confirmation_verify_and_repair(tmp_path, monkeypatch, mode):
    import importlib
    from fastapi.testclient import TestClient
    from agents.provider import CompletionResponse
    from tests.test_web_flow import wait_status
    from webapi.app import create_app
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    for key, value in {"LLM_PROVIDER": "openai_compatible", "LLM_MODEL": "test-qwen",
        "LLM_ENDPOINT": "http://127.0.0.1:11434/v1/chat/completions", "LLM_API_KEY": "local-test",
        "LLM_MAX_TOTAL_TOKENS": "200000", "DEEPSEEK_API_KEY": "cloud-test",
        "DEEPSEEK_MODEL": "deepseek-v4.1-flash", "DEEPSEEK_ENDPOINT": "https://ai.ultraapi.workers.dev/v1/chat/completions"}.items():
        monkeypatch.setenv(key, value)

    class Model:
        def complete(self, request, config):
            if request.agent == "analyst":
                result = {"requirements": [{"id": "requested_result", "text": TEXT, "evidence": TEXT}],
                          "clarifications": [], "query": paid_query().model_dump(mode="json")}
            elif request.agent == "architect":
                result = deepcopy(request.user_payload["draft_plan"])
                for op in result["operations"]:
                    if op["kind"] == "filter":
                        op["equals"] = "cancelled"
            elif request.agent == "developer":
                result = {"feasible": True, "implementation_notes": [], "clarifications": []}
            else:
                result = {"based_on_check_id": "query_result", "requirement_ids": ["requested_result"],
                          "explanation": "Restore approved query", "patch": {"kind": "rebuild_query", "requirement_id": "requested_result"}}
            return CompletionResponse(json.dumps(result), config.model, 12, 8)

    monkeypatch.setattr(importlib.import_module("webapi.app"), "provider_from_config", lambda _: Model())
    with TestClient(create_app(tmp_path)) as client:
        project = client.post("/api/projects", json={"name": "Generic selections"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        response = client.post(f"/api/projects/{project}/runs", json={"task_text": TEXT,
            "source_ids": ["orders", "order_items"], "provider_mode": "real", "llm_mode": mode,
            "defer_verification": True})
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        pending = wait_status(client, run_id, {"awaiting_confirmation", "failed"})
        assert pending["status"] == "awaiting_confirmation", pending
        assert pending["contract_review"]["oracle"] == "query_result"
        assert pending["requirements"]["query"]["columns"][0]["alias"] == "product"
        assert client.get(f"/api/runs/{run_id}/sql").status_code == 404
        confirmed = client.post(f"/api/runs/{run_id}/confirm", headers={"X-Run-Version": str(pending["run_version"])},
            json={"revision": pending["contract_review"]["revision"], "accept": True})
        assert confirmed.status_code == 202, confirmed.text
        ready = wait_status(client, run_id, {"ready_for_verification", "failed", "verification_incomplete"})
        assert ready["status"] == "ready_for_verification", ready
        client.post(f"/api/runs/{run_id}/verify", headers={"X-Run-Version": str(ready["run_version"])})
        failed = wait_status(client, run_id, {"verification_failed", "failed"})
        assert failed["status"] == "verification_failed"
        client.post(f"/api/runs/{run_id}/repair", headers={"X-Run-Version": str(failed["run_version"])})
        done = wait_status(client, run_id, {"completed", "failed", "repair_refused"})
        assert done["status"] == "completed", done
        detail = client.get(f"/api/runs/{run_id}/detail").json()
        assert [attempt["report"]["status"] for attempt in detail["attempts"]] == ["violation", "passed"]
        assert detail["versions"][0]["specification"]["contracts"] == detail["versions"][-1]["specification"]["contracts"]
        if mode != "qwen":
            calls = client.get(f"/api/runs/{run_id}/llm-calls").json()
            external = [c["user_payload"] for c in calls if c["provider"] == "deepseek"]
            assert "observed" not in json.dumps(external) and '"rows"' not in json.dumps(external)
