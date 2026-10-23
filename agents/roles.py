"""Two model-backed roles; all output passes Pydantic and IR validation."""

from __future__ import annotations

import json

from pydantic import ValidationError

from backend.models import Source

from .models import (
    AgentError, ArchitectureProposal, ConfirmedRequirements, RequirementsDraft,
    RequirementsSpec,
)
from .provider import CompletionRequest, MeteredProvider, ProviderError


def _details(error: ValidationError) -> list[dict[str, str]]:
    return [{"location": ".".join(str(part) for part in item["loc"]),
             "message": item["msg"], "type": item["type"]}
            for item in error.errors()[:12]]


class RequirementsAnalyst:
    def __init__(self, provider: MeteredProvider):
        self.provider = provider

    def analyze(self, request_id: str, text: str,
                sources: list[Source]) -> RequirementsSpec:
        system = (
            "You are the Requirements Analyst. Return only one JSON object with keys "
            "requirements and clarifications. Every requirement has id, text and evidence; "
            "evidence must be an exact substring of the user's text. Extract only explicit "
            "business rules. If inclusion rules, formula, output grain or a necessary join "
            "key are genuinely ambiguous, ask a concrete clarification. A unique shared key "
            "in validated source metadata may establish a technical join; it cannot establish "
            "a business rule. Do not invent defaults. No table rows are provided. Schema: "
            + json.dumps(RequirementsDraft.model_json_schema(), ensure_ascii=False)
        )
        response = self.provider.complete(CompletionRequest(
            agent="analyst", system_prompt=system,
            user_payload={"request_id": request_id, "text": text,
                          "sources": [source.model_dump(mode="json") for source in sources]},
        ))
        draft = RequirementsDraft.model_validate_json(response.content)
        return RequirementsSpec(request_id=request_id, original_text=text,
                                sources=sources, requirements=draft.requirements,
                                clarifications=draft.clarifications)


class PipelineArchitect:
    def __init__(self, provider: MeteredProvider, max_repair_attempts: int = 1):
        if max_repair_attempts < 0:
            raise ValueError("repair attempts cannot be negative")
        self.provider = provider
        self.max_repair_attempts = max_repair_attempts

    def design(self, confirmed: ConfirmedRequirements) -> tuple[ArchitectureProposal | None,
                                                                 list[AgentError]]:
        system = (
            "You are the Pipeline Architect. Return only one JSON object with pipeline and "
            "decisions. Copy confirmed sources and requirements exactly. Build PipelineSpec "
            "format_version 1.0 from the allowed read/select/filter/join/calculate/aggregate/cast "
            "operations. Declare exact schemas, NULL and grain at every stage; include valid "
            "inputs and dependencies. Explain decisions with requirement_ids. Do not add "
            "unsupported operations or arbitrary code. Any contract you propose must have "
            "origin=llm and status=proposed, never confirmed; omitting contracts is allowed. "
            "Schema: " + json.dumps(ArchitectureProposal.model_json_schema(), ensure_ascii=False)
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
                proposal = ArchitectureProposal.model_validate_json(response.content)
                proposal.validate_against(confirmed)
                return proposal, errors
            except ValidationError as error:
                code = ("invalid_json" if any(item["type"] == "json_invalid"
                                          for item in error.errors())
                        else "invalid_pipeline_spec")
                issue = AgentError(agent="architect", code=code,
                                   message="architect output failed validation", details=_details(error))
            except ValueError as error:
                issue = AgentError(agent="architect", code="invalid_pipeline_spec",
                                   message=str(error))
            errors.append(issue)
            if attempt < self.max_repair_attempts:
                payload = {"confirmed_requirements": confirmed.specification.model_dump(mode="json"),
                           "validation_errors": [item.model_dump(mode="json") for item in errors]}
        return None, errors


def analyst_error(error: ValidationError) -> AgentError:
    code = ("invalid_json" if any(item["type"] == "json_invalid"
                                  for item in error.errors())
            else "invalid_requirements")
    return AgentError(agent="analyst", code=code,
                      message="analyst output failed validation", details=_details(error))
