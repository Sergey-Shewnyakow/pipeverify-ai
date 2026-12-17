"""Agent 4: diagnostic explanation and tightly constrained repair proposals."""

from __future__ import annotations

import json
from pydantic import ValidationError

from backend.models import (
    Compare, CrossStageContract, CustomerMetricRelation, Derive, Filter, Group, Join, PipelineSpec,
    RevenueRelation, StockRelation,
)
from backend.spec_validation import recompute_operation_schemas
from backend.verification import VerificationReport

from .models import (
    ConfirmedRequirements, InsertFilterRepair, RepairProposal, SetFilterValueRepair,
    SetGroupKeyRepair, SetJoinKeyRepair, SetSubtractOrderRepair,
    SetMultiplyRepair, SetAggregateRepair, SetResultThresholdRepair, InsertResultThresholdRepair,
    RemoveResultThresholdRepair,
    SetOrderGrainRepair,
)
from .provider import CompletionRequest, MeteredProvider
from .models import RebuildQueryRepair
from backend.models import QueryRelation


class RepairRejected(ValueError):
    """A model proposal is unsupported or is not justified by confirmed evidence."""


class VerificationAgent:
    def __init__(self, provider: MeteredProvider):
        self.provider = provider

    def propose(self, confirmed: ConfirmedRequirements, specification: PipelineSpec,
                report: VerificationReport, *, clarification: list[dict] | None = None,
                repair_number: int = 1) -> RepairProposal:
        contracts = {contract.id: contract for contract in specification.contracts
                     if isinstance(contract, CrossStageContract)}
        eligible = []
        for check in report.checks:
            contract = contracts.get(check.contract_id or "")
            actionable = contract and check.id in {
                f"{contract.id}:{suffix}" for suffix in
                ("paid_filter", "join_keys", "group_keys", "sign", "categories",
                 "line_amount", "aggregate_flow", "result_threshold", "order_grain")
            }
            if contract and isinstance(contract.relation, QueryRelation) and check.id == contract.id:
                actionable = True
            if (check.status == "violation" and contract and
                    contract.provenance.confirmed and actionable):
                eligible.append(check)
        if not eligible:
            raise RepairRejected("no violation is linked to a confirmed cross-stage contract")
        # Do not disclose result rows, SQL execution output, or observed customer data to a provider.
        violations = [{
            "id": check.id, "status": check.status,
            "detail": {
                "paid_filter": "Require the confirmed paid-status filter before the diagnosed join or customer count.",
                "join_keys": "Restore the confirmed join key on the diagnosed join.",
                "group_keys": "Restore the confirmed product grouping key.",
                "sign": "Subtract shipment totals from receipt totals with the confirmed NULL handling.",
                "categories": "Restore the confirmed shipment category on the diagnosed filter.",
                "line_amount": "Restore the confirmed quantity-times-price formula on the diagnosed calculation.",
                "aggregate_flow": "Restore the confirmed aggregate function and input column on the diagnosed group.",
                "order_grain": "Group line amounts by BOTH the confirmed customer column and order key before averaging, using set_order_grain.",
                "result_threshold": ("If relation.threshold is null, remove the unrequested terminal comparison "
                                     "using remove_result_threshold. Otherwise restore the confirmed numeric "
                                     "comparison after customer aggregation, or insert it if missing."),
                "query_result": "Rebuild the operation DAG from the unchanged, user-confirmed query using rebuild_query.",
            }["query_result" if isinstance(contracts[check.contract_id].relation, QueryRelation)
              else check.id.rsplit(":", 1)[-1]],
            "contract_id": check.contract_id, "task_ids": check.task_ids,
            "requirement_ids": check.requirement_ids,
        } for check in eligible]
        patch_catalog = {
            "paid_filter": ["insert_filter"], "join_keys": ["set_join_key"],
            "group_keys": ["set_group_key"], "sign": ["set_subtract_order"],
            "categories": ["set_filter_value"], "line_amount": ["set_multiply"],
            "aggregate_flow": ["set_aggregate"], "order_grain": ["set_order_grain"],
            "query_result": ["rebuild_query"],
        }
        allowed_patches = set()
        for check in eligible:
            suffix = check.id.rsplit(":", 1)[-1]
            if isinstance(contracts[check.contract_id].relation, QueryRelation):
                suffix = "query_result"
            if suffix == "result_threshold":
                relation = contracts[check.contract_id].relation
                allowed_patches.update(["remove_result_threshold"] if relation.threshold is None else
                                       ["set_result_threshold", "insert_result_threshold"])
            else:
                allowed_patches.update(patch_catalog[suffix])
        payload = {
            "confirmed_requirements": [item.model_dump(mode="json")
                                       for item in confirmed.specification.requirements],
            "pipeline_spec": specification.model_dump(mode="json"),
            "violations": violations,
            "allowed_patch_kinds": sorted(allowed_patches),
            "instruction": "Return a typed proposal or ask for clarification. Never change contracts.",
        }
        if clarification:
            payload["clarification_answers"] = clarification
        schema = json.dumps(RepairProposal.model_json_schema(), ensure_ascii=False)
        if repair_number > 1:
            self.provider.fallback_for("verifier", "local_repair_did_not_pass")
        request = CompletionRequest(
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
        )

        def validate(content):
            proposal = RepairProposal.model_validate_json(content)
            allowed = {item.id for item in confirmed.specification.requirements}
            if not set(proposal.requirement_ids) <= allowed:
                raise RepairRejected("proposal references an unconfirmed requirement")
            if not any(check.id == proposal.based_on_check_id for check in eligible):
                raise RepairRejected("proposal is not based on an eligible violation")
            if proposal.patch:
                if proposal.patch.kind not in allowed_patches:
                    raise RepairRejected("patch kind is not actionable for the current diagnosis")
                # The pure transformation validates the candidate without changing the saved version.
                apply_repair(specification, confirmed, report, proposal, repair_number)
            return proposal

        return self.provider.complete_validated(request, validate, errors=(ValidationError, RepairRejected))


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

    if isinstance(patch, RebuildQueryRepair):
        if not isinstance(contract.relation, QueryRelation) or check.id != contract.id:
            raise RepairRejected("query rebuild requires a confirmed query-result violation")
        from backend.query_planning import build_query_pipeline
        rebuilt = build_query_pipeline(contract.relation, specification.sources, specification.requirements,
            pipeline_id=specification.id, result_id=specification.result, target_id=specification.target.id)
        candidate = PipelineSpec.model_validate(specification.model_dump(mode="python") |
            {"operations": rebuilt.operations, "dependencies": []})
        if candidate.contracts != specification.contracts or candidate.target != specification.target:
            raise RepairRejected("query rebuild must preserve all contracts and the target")
        return candidate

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
        count_group = (isinstance(relation, CustomerMetricRelation) and relation.metric == "order_count"
                       and isinstance(join, Group))
        if (not isinstance(join, Join) and not count_group) or join.id not in check.task_ids:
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
        operations = [item.model_copy(update={"inputs": [filter_id, *item.inputs[1:]]})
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
    elif isinstance(patch, SetMultiplyRepair):
        relation = contract.relation
        calculation = by_id.get(patch.calculation_id)
        if (not isinstance(relation, RevenueRelation)
                or check.id != f"{contract.id}:line_amount"
                or tuple(patch.columns) != (relation.quantity_column, relation.unit_price_column)
                or not isinstance(calculation, Derive) or calculation.id not in check.task_ids
                or calculation.name != relation.line_amount_column):
            raise RepairRejected("formula patch does not match confirmed multiplication")
        operations = [item.model_copy(update={"multiply": patch.columns, "subtract": None, "null_as_zero": False})
                      if item.id == calculation.id else item for item in operations]
    elif isinstance(patch, SetAggregateRepair):
        relation = contract.relation
        group = by_id.get(patch.group_id)
        expected = ({"order_count": ("count", relation.order_key),
                     "average_order": ("avg", relation.order_amount_column),
                     "revenue": ("sum", relation.line_amount_column)}.get(relation.metric)
                    if isinstance(relation, CustomerMetricRelation) else
                    ("sum", relation.line_amount_column) if isinstance(relation, RevenueRelation) else None)
        if (expected != (patch.function, patch.column)
                or check.id != f"{contract.id}:aggregate_flow"
                or not isinstance(group, Group) or group.id not in check.task_ids
                or len(group.aggregates) != 1 or group.aggregates[0].alias != relation.result_revenue_column):
            raise RepairRejected("aggregate patch does not match confirmed customer metric")
        aggregate = group.aggregates[0].model_copy(update={"function": patch.function, "column": patch.column})
        operations = [item.model_copy(update={"aggregates": [aggregate]})
                      if item.id == group.id else item for item in operations]
    elif isinstance(patch, SetOrderGrainRepair):
        relation = contract.relation
        group = by_id.get(patch.group_id)
        if (not isinstance(relation, CustomerMetricRelation) or relation.metric != "average_order"
                or check.id != f"{contract.id}:order_grain"
                or not isinstance(group, Group) or group.id not in check.task_ids
                or len(group.aggregates) != 1
                or group.aggregates[0].function != "sum"
                or group.aggregates[0].column != relation.line_amount_column
                or group.aggregates[0].alias != relation.order_amount_column
                or patch.column not in {None, relation.order_key}
                or not set(group.by) < {relation.customer_column, relation.order_key}):
            raise RepairRejected("order-grain patch does not target a per-order amount aggregation")
        operations = [item.model_copy(update={"by": [relation.customer_column, relation.order_key]})
                      if item.id == group.id else item for item in operations]
    elif isinstance(patch, RemoveResultThresholdRepair):
        relation = contract.relation
        selected = by_id.get(patch.comparison_id)
        if (not isinstance(relation, CustomerMetricRelation) or relation.threshold is not None
                or check.id != f"{contract.id}:result_threshold"
                or not isinstance(selected, Compare) or selected.id != specification.result
                or selected.id not in check.task_ids):
            raise RepairRejected("only an unrequested terminal threshold can be removed")
        group = by_id.get(selected.inputs[0])
        consumers = [item.id for item in operations if group and group.id in item.inputs]
        if (not isinstance(group, Group) or group.by != [relation.customer_column]
                or group.output_schema != selected.output_schema or consumers != [selected.id]):
            raise RepairRejected("removing threshold requires an exclusive customer aggregate")
        operations = [group.model_copy(update={"id": selected.id}) if item.id == selected.id else item
                      for item in operations if item.id != group.id]
    elif isinstance(patch, (SetResultThresholdRepair, InsertResultThresholdRepair)):
        relation = contract.relation
        if (not isinstance(relation, CustomerMetricRelation) or relation.threshold is None
                or check.id != f"{contract.id}:result_threshold"):
            raise RepairRejected("threshold patch needs a confirmed result predicate")
        if isinstance(patch, SetResultThresholdRepair):
            selected = by_id.get(patch.comparison_id)
            if (not isinstance(selected, Compare) or selected.id != specification.result
                    or selected.id not in check.task_ids or patch.threshold != relation.threshold):
                raise RepairRejected("threshold patch does not target the diagnosed result predicate")
            operations = [item.model_copy(update={"column": relation.result_revenue_column,
                            **relation.threshold.model_dump()}) if item.id == selected.id else item
                          for item in operations]
        else:
            selected = by_id[specification.result]
            if (not isinstance(selected, Group)
                    or selected.id not in check.task_ids
                    or selected.by != [relation.customer_column]
                    or any(selected.id in item.inputs for item in operations)):
                raise RepairRejected("threshold insertion requires a terminal customer aggregate")
            new_id = f"repair_threshold_input_{repair_number}"
            used = set(by_id) | {s.id for s in specification.sources} | {r.id for r in specification.requirements}
            used |= {c.id for c in specification.contracts} | {specification.target.id}
            if new_id in used:
                raise RepairRejected("repair operation ID already exists")
            replacement = Compare(id=selected.id, inputs=[new_id],
                                  output_schema=selected.output_schema,
                                  requirement_ids=selected.requirement_ids,
                                  column=relation.result_revenue_column,
                                  **relation.threshold.model_dump())
            operations = [replacement if item.id == selected.id else item for item in operations]
            operations.append(selected.model_copy(update={"id": new_id}))
    else:  # pragma: no cover - exhaustive discriminator guard
        raise RepairRejected("unsupported repair type")

    original_contracts = [item.model_dump(mode="json") for item in specification.contracts]
    document = specification.model_dump(mode="python")
    if isinstance(patch, (SetGroupKeyRepair, SetMultiplyRepair, SetAggregateRepair,
                          SetResultThresholdRepair, InsertResultThresholdRepair, RemoveResultThresholdRepair,
                          SetOrderGrainRepair)):
        provisional = specification.model_copy(update={"operations": operations, "dependencies": []})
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
