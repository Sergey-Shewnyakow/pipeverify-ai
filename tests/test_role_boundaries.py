"""Replay architect failures and exercise typed repair and data-disclosure boundaries."""

import csv
import json
from copy import deepcopy
from pathlib import Path

import pytest

from agents.developer import PipelineDeveloper
from agents.models import ConfirmedRequirements, ContractDecision
from agents.orchestrator import PipelineOrchestrator
from agents.provider import DemoMockProvider, ScriptedMockProvider
from agents.roles import _ArchitecturePlan
from agents.workflow import AgentWorkflow
from backend.demo import demo_pipeline
from backend.verification_engine import VerificationEngine
from tests.test_agent_cycle import _responses, _run
from tests.test_agents import analyzed, compact_config, compact_plan_payload
from tests.test_live_provider_integration import _compact_architecture


class RecordingProvider(ScriptedMockProvider):
    def __init__(self, responses):
        super().__init__(responses)
        self.requests = []

    def complete(self, request, config):
        self.requests.append(request)
        return super().complete(request, config)


def test_compact_schema_describes_core_operation_fields():
    schema = _ArchitecturePlan.model_json_schema()
    variants = schema["properties"]["operations"]["items"]["discriminator"]["mapping"]
    assert set(variants) == {"read", "select", "project", "distinct", "filter", "compare", "join", "calculate", "aggregate", "cast"}
    join = schema["$defs"]["JoinPlan"]
    assert set(join["required"]) >= {"id", "inputs", "how", "left_on", "right_on"}
    assert join["properties"]["left_on"]["pattern"]
    assert join["additionalProperties"] is False
    assert join["properties"]["inputs"]["minItems"] == join["properties"]["inputs"]["maxItems"] == 2
    assert schema["$defs"]["DerivePlan"]["properties"]["inputs"]["maxItems"] == 1
    assert "output_schema" not in join["properties"]
    assert schema["$defs"]["GroupPlan"]["properties"]["by"]["type"] == "array"


def test_unattributed_notes_do_not_block_or_change_executable_plan():
    original = compact_plan_payload()
    candidate = deepcopy(original)
    candidate["decisions"].append({"decision": "Use the shared metadata key", "rationale": "Unique source key",
                                   "requirement_ids": []})
    plan = _ArchitecturePlan.model_validate(candidate)
    assert plan.model_dump(mode="json")["operations"] == _ArchitecturePlan.model_validate(original).model_dump(mode="json")["operations"]
    assert plan.decisions == _ArchitecturePlan.model_validate(original).decisions


def test_at_least_one_attributable_decision_and_strict_note_fields_still_required():
    from pydantic import ValidationError
    candidate = compact_plan_payload()
    candidate["decisions"] = [{"decision": "Read metadata", "rationale": "Technical note", "requirement_ids": []}]
    with pytest.raises(ValidationError):
        _ArchitecturePlan.model_validate(candidate)
    candidate = compact_plan_payload()
    candidate["decisions"].append({"decision": "Read metadata", "rationale": "Technical note", "requirement_ids": [], "sql": "SELECT 1"})
    with pytest.raises(ValidationError):
        _ArchitecturePlan.model_validate(candidate)


@pytest.mark.parametrize("node,updates,field,error_type", [
    ("joined_items", {"left_on": "orders.order_id"}, "left_on", "string_pattern_mismatch"),
    ("read_orders", {"id": "orders"}, "id", "value_error"),
    ("read_items", {"id": "read_orders"}, "id", "value_error"),
    ("priced_items", {"inputs": [{"id": "joined_items"}]}, "inputs.0", "string_type"),
    ("paid_orders", {"filter": {"column": "status", "equals": "paid"}}, "filter", "extra_forbidden"),
    ("joined_items", {"inputs": ["paid_orders"]}, "inputs", "too_short"),
    ("priced_items", {"inputs": ["joined_items", "read_items"]}, "inputs", "too_long"),
    ("joined_items", {"inputs": ["paid_orders", "missing"]}, "inputs", "value_error"),
    ("joined_items", {"left_on": "missing"}, "left_on", "value_error"),
    ("paid_orders", {"inputs": ["paid_orders"]}, "inputs", "value_error"),
    ("paid_orders", {"requirement_ids": ["invented"]}, "requirement_ids", "value_error"),
    ("priced_items", {"multiply": None}, "calculate", "value_error"),
    ("priced_items", {"multiply": ["quantity", 1]}, "multiply.1", "string_type"),
    ("priced_items", {"multiply": ["quantity", "1"]}, "multiply.1", "string_pattern_mismatch"),
])
def test_invalid_compact_fields_are_addressed_and_retry_is_bounded(node, updates, field, error_type):
    _, pending = analyzed()
    plan = compact_plan_payload()
    operation = next(item for item in plan["operations"] if item["id"] == node)
    operation.update(updates)
    provider = RecordingProvider({"architect": [json.dumps(plan), json.dumps(plan)]})
    workflow = AgentWorkflow(compact_config(), provider)
    confirmed = ConfirmedRequirements(specification=pending.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=pending)
    assert result.status == "failed" and result.proposal is None
    assert result.provider_stats.requests == 2
    issue = result.errors[0]
    assert issue.code == "invalid_pipeline_spec"
    assert any(detail["location"].endswith(field) and detail["type"] == error_type
               for detail in issue.details), issue
    retry = provider.requests[1].user_payload
    assert retry["previous_response"] == json.dumps(plan)
    assert retry["validation_errors"][0]["details"] == issue.details
    assert all("input" not in detail for detail in retry["validation_errors"][0]["details"])


@pytest.mark.parametrize("response,code,error_type", [
    ("not JSON", "invalid_json", "json_invalid"),
    (json.dumps({**compact_plan_payload(), "operations": [{"kind": "python"}]}),
     "invalid_pipeline_spec", "union_tag_invalid"),
])
def test_invalid_json_and_unknown_operation_are_distinct(response, code, error_type):
    _, pending = analyzed()
    workflow = AgentWorkflow(compact_config(), ScriptedMockProvider({"architect": [response]}),
                             max_repair_attempts=0)
    result = workflow.design(ConfirmedRequirements(specification=pending.requirements, confirmed_by="user"))
    assert result.errors[0].code == code
    assert result.errors[0].details[0]["type"] == error_type
    assert result.provider_stats.requests == 1


@pytest.mark.parametrize("updates", [{"equals": "cancelled"}, {"join_id": "read_orders"}])
def test_semantically_invalid_patch_is_rejected_before_developer(updates, monkeypatch):
    provider = _responses(omit_filter=True)
    proposal = json.loads(provider.responses["verifier"][0])
    proposal["patch"].update(updates)
    provider.responses["verifier"] = [json.dumps(proposal)]

    def forbidden(*args, **kwargs):
        pytest.fail("invalid proposal reached the developer")

    monkeypatch.setattr(PipelineDeveloper, "repair", forbidden)
    result = _run(provider)
    assert result.status == "repair_refused"
    assert result.errors[0].code == "repair_rejected"
    assert result.attempts[0].repair is None
    assert len(result.versions) == 1 and result.attempts[0].report.status == "violation"
    assert result.versions[0].specification.operations == demo_pipeline(include_paid_filter=False).operations


def test_unknown_patch_fields_are_reported_without_mutating_the_pipeline():
    provider = _responses(omit_filter=True)
    proposal = json.loads(provider.responses["verifier"][0])
    proposal["patch"]["contracts"] = []
    provider.responses["verifier"] = [json.dumps(proposal)]
    result = _run(provider)
    assert result.status == "failed" and result.failure_kind == "response_error"
    assert result.errors[0].code == "invalid_repair_proposal"
    assert result.errors[0].details[0]["location"].endswith("contracts")
    assert len(result.versions) == 1 and result.attempts[0].repair is None


@pytest.mark.parametrize("fault", ["missing_filter", "wrong_join"])
def test_all_roles_and_validation_retry_exclude_table_rows(tmp_path, fault):
    canary = "PRIVATE_ROW_CANARY_6bdf0516"
    for source in demo_pipeline().sources:
        with (Path("examples") / source.file).open(encoding="utf8", newline="") as handle:
            rows = list(csv.reader(handle))
        if source.id == "order_items":
            rows[1][rows[0].index("product")] = canary
        with (tmp_path / source.file).open("w", encoding="utf8", newline="") as handle:
            csv.writer(handle).writerows(rows)

    class PrivateDiagnosticsEngine(VerificationEngine):
        def verify(self, *args):
            report = super().verify(*args)
            for check in report.checks:
                if check.status == "violation":
                    check.detail = canary
                    check.observed = {"product": canary}
                    check.expected = canary
            return report

    responses = _responses(omit_filter=fault == "missing_filter", wrong_join=fault == "wrong_join").responses
    architecture = json.loads(responses["architect"][0])
    valid = _compact_architecture(architecture["pipeline"], architecture["decisions"])
    invalid = deepcopy(valid)
    next(op for op in invalid["operations"] if op["kind"] == "join")["left_on"] = "orders.order_id"
    responses["architect"] = [json.dumps(invalid), json.dumps(valid)]
    responses["developer"] = ['{"feasible":true,"implementation_notes":[],"clarifications":[]}']
    provider = RecordingProvider(responses)
    runner = PipelineOrchestrator(compact_config(), provider, verification_engine=PrivateDiagnosticsEngine())
    args = ("private_rows", DemoMockProvider.DEMO_TEXT, demo_pipeline().sources, tmp_path)
    pending = runner.run(*args)
    result = runner.run(*args, confirm_requirements=True, previous_result=pending,
                        contract_decision=ContractDecision(revision=pending.contract_review.revision, accept=True))
    assert result.status == "completed", result.errors
    assert [attempt.report.status for attempt in result.attempts] == ["violation", "passed"]
    assert canary in result.attempts[0].report.model_dump_json()
    assert [request.agent for request in provider.requests] == [
        "analyst", "architect", "architect", "developer", "verifier"]
    assert provider.requests[1].user_payload["approved_contract"]["oracle"] == "paid_revenue"
    for request in provider.requests:
        serialized = request.system_prompt + json.dumps(request.user_payload)
        assert canary not in serialized
        assert '"observed"' not in serialized and '"result"' not in serialized
    verifier = provider.requests[-1].user_payload
    assert "diagnosed join" in verifier["violations"][0]["detail"]
    assert result.versions[0].specification.contracts == result.versions[1].specification.contracts
    assert result.versions[0].specification.requirements == result.versions[1].specification.requirements
    assert result.versions[0].specification.target == result.versions[1].specification.target
