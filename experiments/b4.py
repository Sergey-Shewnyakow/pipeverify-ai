"""Reproducible B4 policy and bounded repair entry point for curated cases."""

from __future__ import annotations

import json
from pathlib import Path

from agents.models import ConfirmedRequirements, ExtractedRequirement, RequirementsSpec
from agents.provider import CompletionRequest, CompletionResponse, ProviderConfig
from agents.repair_cycle import BoundedRepairCycle
from backend.models import Derive, Filter, Group, Join, PipelineSpec, RevenueRelation, StockRelation


class DiagnosticPolicyProvider:
    """Deterministic model substitute: reads diagnostics and IR, never scenario labels."""

    def complete(self, request: CompletionRequest,
                 config: ProviderConfig) -> CompletionResponse:
        if request.agent != "verifier":
            raise ValueError("B4 policy only supplies verification diagnoses")
        spec = PipelineSpec.model_validate(request.user_payload["pipeline_spec"])
        violations = request.user_payload["violations"]
        checks = {item["id"]: item for item in violations}
        contracts = {contract.id: contract for contract in spec.contracts}
        operations = {operation.id: operation for operation in spec.operations}

        def proposal(check_id: str, patch: dict, requirement_id: str) -> dict:
            return {"based_on_check_id": check_id,
                    "requirement_ids": [requirement_id],
                    "explanation": f"Restore the typed operation diagnosed by {check_id}",
                    "patch": patch}

        answer = None
        for suffix in ("paid_filter", "group_keys", "join_keys", "sign", "categories"):
            match = next((item for key, item in checks.items()
                          if key.endswith(":" + suffix)), None)
            if match is None:
                continue
            contract = contracts.get(match["contract_id"])
            if contract is None or not contract.provenance.confirmed:
                continue
            relation = contract.relation
            tasks = set(match["task_ids"])
            if suffix == "paid_filter" and isinstance(relation, RevenueRelation):
                join = next((op for op in spec.operations if isinstance(op, Join)
                             and op.id in tasks), None)
                if join:
                    answer = proposal(match["id"], {
                        "kind": "insert_filter", "join_id": join.id,
                        "column": relation.status_column, "equals": relation.paid_status,
                        "requirement_id": "paid_only"}, "paid_only")
            elif suffix == "group_keys" and isinstance(relation, StockRelation):
                group = next((op for op in spec.operations if isinstance(op, Group)
                              and op.id in tasks and op.by != [relation.product_key]), None)
                if group:
                    answer = proposal(match["id"], {
                        "kind": "set_group_key", "group_id": group.id,
                        "column": relation.product_key,
                        "requirement_id": "stock_formula"}, "stock_formula")
            elif suffix == "join_keys":
                key = (relation.order_key if isinstance(relation, RevenueRelation)
                       else relation.product_key)
                join = next((op for op in spec.operations if isinstance(op, Join)
                             and op.id in tasks and (op.left_on != key or op.right_on != key)), None)
                if join:
                    requirement_id = ("paid_only" if isinstance(relation, RevenueRelation)
                                      else "product_grain")
                    answer = proposal(match["id"], {
                        "kind": "set_join_key", "join_id": join.id,
                        "column": key, "requirement_id": requirement_id}, requirement_id)
            elif suffix == "sign" and isinstance(relation, StockRelation):
                calculation = next((op for op in spec.operations if isinstance(op, Derive)
                                    and op.id in tasks and op.name == relation.result_balance_column), None)
                if calculation:
                    answer = proposal(match["id"], {
                        "kind": "set_subtract_order", "calculation_id": calculation.id,
                        "positive_column": relation.receipt_total_column,
                        "negative_column": relation.shipment_total_column,
                        "requirement_id": "stock_formula"}, "stock_formula")
            elif suffix == "categories" and isinstance(relation, StockRelation):
                shipment_groups = [op for op in spec.operations if isinstance(op, Group)
                                   and any(agg.alias == relation.shipment_total_column
                                           for agg in op.aggregates)]
                selected = next((operations.get(group.inputs[0]) for group in shipment_groups), None)
                if (isinstance(selected, Filter) and selected.id in tasks
                        and selected.equals != relation.shipment_value):
                    answer = proposal(match["id"], {
                        "kind": "set_filter_value", "filter_id": selected.id,
                        "column": relation.type_column,
                        "equals": relation.shipment_value,
                        "requirement_id": "movement_types"}, "movement_types")
            if answer is not None:
                break
        if answer is None:
            first = violations[0]
            allowed = first.get("requirement_ids") or [item.id for item in spec.requirements]
            answer = {
                "based_on_check_id": first["id"], "requirement_ids": [allowed[0]],
                "explanation": "No uniquely justified allowlisted patch is available.",
                "clarifications": [{"id": "repair_scope",
                                    "question": "Which transformation should be changed?",
                                    "reason": "The confirmed diagnostics do not identify a safe typed patch."}],
            }
        return CompletionResponse(content=json.dumps(answer, ensure_ascii=False),
                                  model=config.model, prompt_tokens=0, completion_tokens=0)


def benchmark_confirmation(spec: PipelineSpec) -> ConfirmedRequirements:
    """Curator confirmation for prelabelled synthetic cases, never a user claim."""
    text = "\n".join(item.text for item in spec.requirements)
    return ConfirmedRequirements(
        specification=RequirementsSpec(
            request_id=spec.id, original_text=text, sources=spec.sources,
            requirements=[ExtractedRequirement(id=item.id, text=item.text,
                                               evidence=item.text)
                          for item in spec.requirements],
            clarifications=[],
        ), confirmed_by="benchmark_curator",
    )


def run_b4(spec: PipelineSpec, data_dir: Path, *, timeout_seconds: float = 10.0,
           max_repair_attempts: int = 3):
    cycle = BoundedRepairCycle(
        DiagnosticPolicyProvider(), ProviderConfig(provider="mock", model="b4-policy-v1"),
        max_repair_attempts=max_repair_attempts,
    )
    return cycle.run(spec, benchmark_confirmation(spec), data_dir,
                     timeout_seconds=timeout_seconds)
