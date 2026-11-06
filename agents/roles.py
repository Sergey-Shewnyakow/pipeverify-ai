"""Two model-backed roles; all output passes Pydantic and IR validation."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from backend.models import (
    Column, Name, Operation, PipelineSpec, Requirement, Schema, Source, Target,
)
from backend.spec_validation import recompute_operation_schemas

from .models import (
    AgentError, ArchitectureDecision, ArchitectureProposal, ConfirmedRequirements, RequirementsDraft,
    RequirementsSpec,
)
from .provider import CompletionRequest, MeteredProvider, ProviderError


def _details(error: ValidationError) -> list[dict[str, str]]:
    return [{"location": ".".join(str(part) for part in item["loc"]),
             "message": item["msg"], "type": item["type"]}
            for item in error.errors()[:12]]


class _ArchitecturePlan(BaseModel):
    """Small model response; all operation variants and the final IR are validated below."""

    model_config = ConfigDict(extra="forbid")
    operations: list[dict[str, Any]] = Field(min_length=1)
    target_operation_id: Name
    decisions: list[ArchitectureDecision] = Field(min_length=1)


_operation_adapter = TypeAdapter(Operation)


def _expand_plan(plan: _ArchitecturePlan,
                 confirmed: ConfirmedRequirements) -> ArchitectureProposal:
    placeholder = Schema(columns=[Column(name="_pending_schema", type="text")])
    operations = []
    for raw in plan.operations:
        if "output_schema" in raw:
            raise ValueError("operation plan must not supply an output schema")
        if raw.get("kind") == "aggregate" and isinstance(raw.get("by"), str):
            # A single group key has one unambiguous list representation.
            raw = {**raw, "by": [raw["by"]]}
        operations.append(_operation_adapter.validate_python({
            **raw, "output_schema": placeholder.model_dump(mode="json"),
        }))
    operation_ids = [item.id for item in operations]
    duplicate_operations = sorted({item for item in operation_ids
                                   if operation_ids.count(item) > 1})
    if duplicate_operations:
        raise ValueError(f"duplicate operation id: {', '.join(duplicate_operations)}")
    reserved_ids = {item.id for item in confirmed.specification.sources} | {
        item.id for item in confirmed.specification.requirements
    }
    conflicts = sorted(set(operation_ids) & reserved_ids)
    if conflicts:
        raise ValueError(f"operation id conflicts with source or requirement id: {', '.join(conflicts)}")
    request_id = re.sub(r"[^A-Za-z0-9_]", "_", confirmed.specification.request_id)
    pipeline_id = f"pipeline_{request_id}"
    used_ids = {item.id for item in operations} | {
        item.id for item in confirmed.specification.sources
    } | {item.id for item in confirmed.specification.requirements}
    target_id = "pipeline_target"
    while target_id in used_ids:
        target_id += "_output"
    target = Target(id=target_id, operation_id=plan.target_operation_id,
                    output_schema=placeholder)
    requirements = [Requirement(id=item.id, text=item.text)
                    for item in confirmed.specification.requirements]
    provisional = PipelineSpec.model_construct(
        format_version="1.0", id=pipeline_id,
        sources=confirmed.specification.sources, operations=operations,
        dependencies=[], target=target, requirements=requirements, contracts=[],
    )
    updated = recompute_operation_schemas(provisional)
    schemas = {item.id: item.output_schema for item in updated}
    if plan.target_operation_id not in schemas:
        raise ValueError("target operation does not exist")
    checked = PipelineSpec(
        format_version="1.0", id=pipeline_id,
        sources=confirmed.specification.sources, operations=updated,
        target=target.model_copy(update={"output_schema": schemas[plan.target_operation_id]}),
        requirements=requirements, contracts=[],
    )
    proposal = ArchitectureProposal(pipeline=checked, decisions=plan.decisions)
    proposal.validate_against(confirmed)
    return proposal


class RequirementsAnalyst:
    def __init__(self, provider: MeteredProvider):
        self.provider = provider

    def analyze(self, request_id: str, text: str,
                sources: list[Source]) -> RequirementsSpec:
        evidence_options = {
            f"quote_{index}": sentence.strip()
            for index, sentence in enumerate(re.split(r"(?<=[.!?])\s+", text.strip()), 1)
            if sentence.strip()
        }
        system = (
            "You are the Requirements Analyst. Return only one JSON object with keys "
            "requirements and clarifications. Every requirement has id, text and evidence; "
            "evidence must be a key from evidence_options, such as quote_1. Trusted code "
            "replaces that key with the exact user-text sentence. Choose a sentence only "
            "when it directly supports the rule; otherwise ask a clarification. "
            "Extract only explicit "
            "business rules. If inclusion rules, formula, output grain or a necessary join "
            "key are genuinely ambiguous, ask a concrete clarification. A unique shared key "
            "in validated source metadata may establish a technical join; it cannot establish "
            "a business rule. Do not invent defaults. No table rows are provided. Schema: "
            + json.dumps(RequirementsDraft.model_json_schema(), ensure_ascii=False)
        )
        payload = {"request_id": request_id, "text": text,
                   "evidence_options": evidence_options,
                   "sources": [source.model_dump(mode="json") for source in sources]}
        attempts = 1 if self.provider.config.provider == "mock" else 2
        for attempt in range(attempts):
            response = self.provider.complete(CompletionRequest(
                agent="analyst", system_prompt=system, user_payload=payload,
            ))
            try:
                draft = RequirementsDraft.model_validate_json(response.content)
                requirements = [
                    item.model_copy(update={"evidence": evidence_options[item.evidence]})
                    if item.evidence in evidence_options else item
                    for item in draft.requirements
                ]
                return RequirementsSpec(request_id=request_id, original_text=text,
                                        sources=sources, requirements=requirements,
                                        clarifications=draft.clarifications)
            except ValidationError as error:
                unquoted_evidence = any(
                    "evidence is not quoted from user text" in item["msg"]
                    for item in error.errors()
                )
                if attempt + 1 == attempts or not unquoted_evidence:
                    raise
                payload = {**payload, "validation_errors": _details(error),
                           "retry_instruction": (
                               "Your previous JSON failed validation. Return a corrected JSON "
                               "object. Set each evidence value to a key from evidence_options. "
                               "Do not copy or paraphrase the quote. Do not invent rules. If a "
                               "rule has no supporting option, omit it or ask a clarification."
                           )}
        raise AssertionError("analyst retry loop did not return or raise")


class PipelineArchitect:
    def __init__(self, provider: MeteredProvider, max_repair_attempts: int = 1):
        if max_repair_attempts < 0:
            raise ValueError("repair attempts cannot be negative")
        self.provider = provider
        self.max_repair_attempts = max_repair_attempts

    def design(self, confirmed: ConfirmedRequirements) -> tuple[ArchitectureProposal | None,
                                                                 list[AgentError]]:
        compact = self.provider.config.provider != "mock"
        if compact:
            system = (
                "You are the Pipeline Architect. Return one JSON object with exactly "
                "operations, target_operation_id, decisions. Design from the confirmed "
                "requirements and source metadata; do not select a saved example. "
                "Each operation has id, kind, inputs, requirement_ids. Read each source with "
                "kind=read and inputs=[source id]. Other inputs refer to operation ids. "
                "Allowed kind-specific fields: select(columns); filter(column,equals); "
                "join(how=inner|left,left_on,right_on); calculate(name,multiply=[a,b] "
                "or subtract=[a,b],null_as_zero); aggregate(by,aggregates=[{function:"
                "sum|count|avg,column,alias}]); cast(column,name,to_type,on_error). "
                "Join keys left_on and right_on are bare column identifiers such as order_id, "
                "never table.column. Every operation id must be unique and different from "
                "all source and requirement ids; use read_<source_id> for read operations. "
                "List the last output operation in "
                "target_operation_id. Do not output schemas, dependencies, sources, target, "
                "contracts, SQL, Python or a verification verdict: trusted code derives and "
                "validates them. Each decision needs decision, rationale, requirement_ids. "
                "Do not invent business rules. Keep the JSON concise. Outer schema: "
                + json.dumps(_ArchitecturePlan.model_json_schema(), ensure_ascii=False,
                             separators=(",", ":"))
            )
        else:
            schema = deepcopy(ArchitectureProposal.model_json_schema())
            # Existing mock fixtures return the full IR. Keep that test contract intact.
            schema["$defs"]["PipelineSpec"]["properties"]["contracts"] = {
                "type": "array", "items": {}, "description": "Return an empty list"
            }
            for name in ("ContractProvenance", "CrossStageContract", "LocalContract",
                         "Precondition", "RevenueRelation", "StockRelation"):
                schema["$defs"].pop(name, None)
            system = (
                "You are the Pipeline Architect. Return only one JSON object with pipeline and "
                "decisions. Copy confirmed sources and requirements exactly. Build PipelineSpec "
                "format_version 1.0 from the allowed read/select/filter/join/calculate/aggregate/cast "
                "operations. Declare exact schemas, NULL and grain at every stage; include valid "
                "inputs and dependencies. Explain decisions with requirement_ids. Do not add "
                "unsupported operations or arbitrary code. Set pipeline.contracts to []. "
                "Keep decisions concise. Schema: "
                + json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            )
        payload = {"confirmed_requirements": confirmed.specification.model_dump(mode="json")}
        errors: list[AgentError] = []
        for attempt in range(self.max_repair_attempts + 1):
            try:
                response = self.provider.complete(CompletionRequest(
                    agent="architect", system_prompt=system, user_payload=payload,
                ))
            except ProviderError as error:
                errors.append(AgentError(agent="architect", code=error.code,
                                         message=str(error)))
                return None, errors
            try:
                if compact:
                    proposal = _expand_plan(
                        _ArchitecturePlan.model_validate_json(response.content), confirmed,
                    )
                else:
                    proposal = ArchitectureProposal.model_validate_json(response.content)
                    proposal.validate_against(confirmed)
                return proposal, errors
            except ValidationError as error:
                code = ("invalid_json" if any(item["type"] == "json_invalid"
                                          for item in error.errors())
                        else "invalid_pipeline_spec")
                issue = AgentError(agent="architect", code=code,
                                   message="architect output failed validation", details=_details(error))
            except (ValueError, KeyError) as error:
                issue = AgentError(agent="architect", code="invalid_pipeline_spec",
                                   message=str(error))
            errors.append(issue)
            if attempt < self.max_repair_attempts:
                payload = {"confirmed_requirements": confirmed.specification.model_dump(mode="json"),
                           "validation_errors": [item.model_dump(mode="json") for item in errors]}
        return None, errors


def analyst_error(error: ValidationError) -> AgentError:
    issues = error.errors()
    code = ("invalid_json" if any(item["type"] == "json_invalid"
                                  for item in issues)
            else "invalid_requirements")
    message = ("Модель вернула некорректный JSON" if code == "invalid_json" else
               "Аналитик не смог указать точную цитату из задания"
               if any("evidence is not quoted from user text" in item["msg"]
                      for item in issues) else
               "Ответ аналитика не соответствует схеме требований")
    return AgentError(agent="analyst", code=code,
                      message=message, details=_details(error))
