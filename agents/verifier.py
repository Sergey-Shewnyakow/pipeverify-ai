"""Agent 4: diagnostic explanation and tightly constrained repair proposals."""

from __future__ import annotations

import json

from pydantic import ValidationError

from backend.models import (
    CrossStageContract, Derive, Filter, Group, Join, PipelineSpec,
    RevenueRelation, StockRelation,
)
from backend.spec_validation import recompute_operation_schemas
from backend.verification import VerificationReport

from .models import (
    ConfirmedRequirements, InsertFilterRepair, RepairProposal, SetFilterValueRepair,
    SetGroupKeyRepair, SetJoinKeyRepair, SetSubtractOrderRepair,
)
from .provider import CompletionRequest, MeteredProvider, ProviderError


class RepairRejected(ValueError):
    """A model proposal is unsupported or is not justified by confirmed evidence."""


class VerificationAgent:
    def __init__(self, provider: MeteredProvider):
        self.provider = provider

    def propose(self, confirmed: ConfirmedRequirements, specification: PipelineSpec,
                report: VerificationReport) -> RepairProposal:
        contracts = {contract.id: contract for contract in specification.contracts
                     if isinstance(contract, CrossStageContract)}
        eligible = []
        for check in report.checks:
            contract = contracts.get(check.contract_id or "")
            actionable = contract and check.id in {
                f"{contract.id}:{suffix}" for suffix in
                ("paid_filter", "join_keys", "group_keys", "sign", "categories")
            }
            if (check.status == "violation" and contract and
                    contract.provenance.confirmed and actionable):
                eligible.append(check)
        if not eligible:
            raise RepairRejected("no violation is linked to a confirmed cross-stage contract")
        # Do not disclose result rows, SQL execution output, or observed customer data to a provider.
        violations = [{
            "id": check.id, "status": check.status,
            "detail": check.detail[:200],
            "contract_id": check.contract_id, "task_ids": check.task_ids,
            "requirement_ids": check.requirement_ids,
        } for check in eligible]
        payload = {
            "confirmed_requirements": [item.model_dump(mode="json")
                                       for item in confirmed.specification.requirements],
            "pipeline_spec": specification.model_dump(mode="json"),
            "violations": violations,
            "allowed_patch_kinds": ["insert_filter", "set_join_key", "set_group_key",
                                    "set_subtract_order", "set_filter_value"],
            "instruction": "Return a typed proposal or ask for clarification. Never change contracts.",
        }
        schema = json.dumps(RepairProposal.model_json_schema(), ensure_ascii=False)
        response = self.provider.complete(CompletionRequest(
            agent="verifier",
            system_prompt=("You are a diagnostic assistant. Return only JSON matching this schema. "
                           "Propose only an operation-level patch justified by a confirmed contract. "
                           "The diagnostic detail states where an operation is missing; a "
                           "filter after a join does not satisfy a required filter before it. "
                           "Use based_on_check_id exactly as listed in violations, not a parent "
                           "contract id. If diagnosis is ambiguous, ask for clarification. "
                           "Do not claim success. "
                           "Schema: " + schema),
            user_payload=payload,
        ))
        try:
            proposal = RepairProposal.model_validate_json(response.content)
        except ValidationError:
            raise
        allowed = {item.id for item in confirmed.specification.requirements}
        if not set(proposal.requirement_ids) <= allowed:
            raise RepairRejected("proposal references an unconfirmed requirement")
        if not any(check.id == proposal.based_on_check_id for check in eligible):
            raise RepairRejected("proposal is not based on an eligible violation")
        return proposal


def apply_repair(specification: PipelineSpec, confirmed: ConfirmedRequirements,
                 report: VerificationReport, proposal: RepairProposal,
                 repair_number: int) -> PipelineSpec:
    """Apply an allowlisted typed patch and prove that contracts remain byte-equivalent."""
    check = next((item for item in report.checks
                  if item.id == proposal.based_on_check_id and item.status == "violation"), None)
    if check is None or not check.contract_id:
        raise RepairRejected("repair is not tied to a current contract violation")
    contract = next((item for item in specification.contracts
                     if item.id == check.contract_id and isinstance(item, CrossStageContract)), None)
    if contract is None or not contract.provenance.confirmed:
        raise RepairRejected("repair contract is not independently confirmed")
    confirmed_ids = {item.id for item in confirmed.specification.requirements}
    if (not set(proposal.requirement_ids) <= confirmed_ids
            or not set(proposal.requirement_ids) <= set(contract.requirement_ids)):
        raise RepairRejected("repair relies on a requirement not confirmed for this contract")
    patch = proposal.patch
    if patch is None:
        raise RepairRejected("clarification is required; no patch can be applied")
    if patch.requirement_id not in proposal.requirement_ids:
        raise RepairRejected("patch requirement is not listed in proposal evidence")

    operations = list(specification.operations)
    by_id = {operation.id: operation for operation in operations}
    if isinstance(patch, InsertFilterRepair):
        relation = contract.relation
        if (not isinstance(relation, RevenueRelation)
                or check.id != f"{contract.id}:paid_filter"
                or patch.column != relation.status_column
                or patch.equals != relation.paid_status
                or patch.requirement_id not in contract.requirement_ids):
            raise RepairRejected("filter patch does not match the confirmed paid-order rule")
        join = by_id.get(patch.join_id)
        if not isinstance(join, Join) or join.id not in check.task_ids:
            raise RepairRejected("filter patch does not target the diagnosed join")
        if any(operation.id == f"repair_paid_filter_{repair_number}" for operation in operations):
            raise RepairRejected("repair operation ID already exists")
        upstream_schema = next((operation.output_schema for operation in operations
                                if operation.id == join.inputs[0]), None)
        if upstream_schema is None:
            source = next((source for source in specification.sources
                           if source.id == join.inputs[0]), None)
            upstream_schema = source.input_schema if source else None
        if upstream_schema is None or patch.column not in upstream_schema.by_name():
            raise RepairRejected("filter column is unavailable before the diagnosed join")
        filter_id = f"repair_paid_filter_{repair_number}"
        filter_op = Filter(id=filter_id, inputs=[join.inputs[0]], output_schema=upstream_schema,
                           requirement_ids=[patch.requirement_id], column=patch.column,
                           equals=patch.equals)
        operations.append(filter_op)
        operations = [item.model_copy(update={"inputs": [filter_id, item.inputs[1]]})
                      if item.id == join.id else item for item in operations]
    elif isinstance(patch, SetJoinKeyRepair):
        relation = contract.relation
        expected_key = (relation.order_key if isinstance(relation, RevenueRelation)
                        else relation.product_key)
        if (check.id != f"{contract.id}:join_keys"
                or patch.column != expected_key
                or patch.requirement_id not in contract.requirement_ids):
            raise RepairRejected("join-key patch does not match confirmed contract")
        join = by_id.get(patch.join_id)
        if not isinstance(join, Join) or join.id not in check.task_ids:
            raise RepairRejected("join-key patch does not target the diagnosed join")
        def schema_for(node_id: str):
            source = next((source for source in specification.sources if source.id == node_id), None)
            if source:
                return source.input_schema
            operation = by_id.get(node_id)
            return operation.output_schema if operation else None
        left_schema, right_schema = schema_for(join.inputs[0]), schema_for(join.inputs[1])
        if (left_schema is None or right_schema is None
                or patch.column not in left_schema.by_name()
                or patch.column not in right_schema.by_name()
                or left_schema.by_name()[patch.column].type != right_schema.by_name()[patch.column].type):
            raise RepairRejected("confirmed join key is not present with compatible types on both inputs")
        operations = [item.model_copy(update={"left_on": patch.column, "right_on": patch.column})
                      if item.id == join.id else item for item in operations]
    elif isinstance(patch, SetGroupKeyRepair):
        relation = contract.relation
        group = by_id.get(patch.group_id)
        if (not isinstance(relation, StockRelation)
                or check.id != f"{contract.id}:group_keys"
                or patch.column != relation.product_key
                or patch.requirement_id not in contract.requirement_ids
                or not isinstance(group, Group) or group.id not in check.task_ids
                or len(group.by) != 1):
            raise RepairRejected("group patch does not match confirmed stock grain")
        old_key = group.by[0]
        if old_key == patch.column:
            raise RepairRejected("group key is already correct")
        affected_joins = [item for item in operations if isinstance(item, Join)
                          and item.inputs[1] == group.id and item.right_on == old_key]
        if len(affected_joins) != 1:
            raise RepairRejected("group repair requires one directly dependent join")
        operations = [
            item.model_copy(update={"by": [patch.column]}) if item.id == group.id else
            item.model_copy(update={"right_on": patch.column})
            if item.id == affected_joins[0].id else item
            for item in operations
        ]
    elif isinstance(patch, SetSubtractOrderRepair):
        relation = contract.relation
        calculation = by_id.get(patch.calculation_id)
        if (not isinstance(relation, StockRelation)
                or check.id != f"{contract.id}:sign"
                or patch.positive_column != relation.receipt_total_column
                or patch.negative_column != relation.shipment_total_column
                or patch.requirement_id not in contract.requirement_ids
                or not isinstance(calculation, Derive)
                or calculation.id not in check.task_ids
                or calculation.name != relation.result_balance_column):
            raise RepairRejected("subtraction patch does not match confirmed stock formula")
        operations = [item.model_copy(update={
            "subtract": (patch.positive_column, patch.negative_column),
            "null_as_zero": True,
        }) if item.id == calculation.id else item for item in operations]
    elif isinstance(patch, SetFilterValueRepair):
        relation = contract.relation
        selected = by_id.get(patch.filter_id)
        if (not isinstance(relation, StockRelation)
                or check.id != f"{contract.id}:categories"
                or patch.column != relation.type_column
                or patch.equals != relation.shipment_value
                or patch.requirement_id not in contract.requirement_ids
                or not isinstance(selected, Filter)
                or selected.id not in check.task_ids
                or selected.column != relation.type_column
                or selected.equals == relation.shipment_value):
            raise RepairRejected("category patch does not match confirmed movement types")
        operations = [item.model_copy(update={"equals": patch.equals})
                      if item.id == selected.id else item for item in operations]
    else:  # pragma: no cover - exhaustive discriminator guard
        raise RepairRejected("unsupported repair type")

    original_contracts = [item.model_dump(mode="json") for item in specification.contracts]
    document = specification.model_dump(mode="python")
    if isinstance(patch, SetGroupKeyRepair):
        provisional = specification.model_copy(update={"operations": operations})
        try:
            operations = recompute_operation_schemas(provisional)
        except (KeyError, ValueError) as error:
            raise RepairRejected(f"cannot infer repaired schemas: {error}") from error
    document["operations"] = operations
    document["dependencies"] = []  # Rebuild dependencies from typed operation inputs.
    try:
        repaired = PipelineSpec.model_validate(document)
    except (ValidationError, ValueError) as error:
        raise RepairRejected(f"patched specification failed validation: {error}") from error
    if [item.model_dump(mode="json") for item in repaired.contracts] != original_contracts:
        raise RepairRejected("repair modified or weakened a contract")
    if (repaired.requirements != specification.requirements
            or repaired.target != specification.target
            or repaired.sources != specification.sources):
        raise RepairRejected("repair changed sources, requirements or target")
    return repaired
