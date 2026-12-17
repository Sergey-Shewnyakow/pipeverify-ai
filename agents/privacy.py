"""Validate the task/metadata boundary before a DeepSeek request leaves the process."""
from __future__ import annotations

from dataclasses import replace

from backend.models import PipelineSpec, Source
from .models import RequirementsSpec, AnalystAnswer


def external_request(request):
    from .provider import ProviderError

    allowed = {
        "analyst": {"request_id", "text", "sources", "evidence_options", "candidate_rules", "clarification_answers"},
        "architect": {"confirmed_requirements", "approved_contract", "draft_plan"},
        "developer": {"pipeline_spec", "compiled_stage_ids", "clarification_answers"},
        "verifier": {"confirmed_requirements", "pipeline_spec", "violations",
                     "allowed_patch_kinds", "instruction", "clarification_answers"},
    }
    # Local validation feedback can embed arbitrary model text or Pydantic input values.
    # Rebuild a cloud retry from the original validated task context instead.
    local_feedback = {"previous_response", "validation_errors", "retry_instruction"}
    payload = {key: value for key, value in request.user_payload.items() if key not in local_feedback}
    if set(payload) - allowed[request.agent]:
        raise ProviderError("external_payload_rejected", "external request contains unsupported context")

    forbidden = {"rows", "sample_rows", "data", "result_rows", "observed", "expected",
                 "password", "api_key", "authorization", "connection_string"}

    def check(value):
        if isinstance(value, dict):
            if any(str(key).lower() in forbidden for key in value):
                raise ProviderError("external_payload_rejected", "table contents or credentials cannot be sent")
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)

    check(payload)
    if "sources" in payload:
        payload["sources"] = [Source.model_validate(item).model_dump(mode="json") for item in payload["sources"]]
    if request.agent == "analyst" and "clarification_answers" in payload:
        payload["clarification_answers"] = [AnalystAnswer.model_validate(item).model_dump(mode="json")
                                             for item in payload["clarification_answers"]]
    if "pipeline_spec" in payload:
        payload["pipeline_spec"] = PipelineSpec.model_validate(payload["pipeline_spec"]).model_dump(mode="json")
    if request.agent == "architect" and "confirmed_requirements" in payload:
        payload["confirmed_requirements"] = RequirementsSpec.model_validate(
            payload["confirmed_requirements"]).model_dump(mode="json")
    return replace(request, user_payload=payload)
