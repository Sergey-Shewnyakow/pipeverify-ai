"""Agent 3: deterministic compiler boundary for supported PipelineSpec operations."""

from __future__ import annotations

import json
from pydantic import ValidationError

from backend.compiler import CompilationError, compile_pipeline
from backend.models import PipelineSpec

from .models import (
    AgentError, ConfirmedRequirements, DeveloperAssessment, DeveloperResult,
    RepairProposal,
)
from .provider import CompletionRequest, MeteredProvider
from backend.verification import VerificationReport


class PipelineDeveloper:
    """Compile validated IR only; this component never evaluates generated code."""

    def __init__(self, provider: MeteredProvider | None = None):
        self.provider = provider

    def compile(self, specification: PipelineSpec, *, assess_with_model: bool = True,
                clarification: list[dict] | None = None) -> DeveloperResult:
        try:
            checked = PipelineSpec.from_json(specification.to_json())
            sql = compile_pipeline(checked)
            stage_sql = {operation.id: compile_pipeline(checked, operation.id)
                         for operation in checked.operations}
        except (ValidationError, CompilationError, ValueError) as error:
            return DeveloperResult(
                status="failed", pipeline_id=getattr(specification, "id", "unknown"),
                errors=[AgentError(agent="developer", code="compile_failed",
                                   message=str(error))],
            )
        notes = []
        if (assess_with_model and self.provider is not None
                and self.provider.config.provider != "mock"):
            response = self.provider.complete(CompletionRequest(
                agent="developer",
                system_prompt=(
                    "You are the Pipeline Developer. The validated IR has already been compiled "
                    "by a deterministic compiler. Assess whether implementation needs a user "
                    "clarification. Return only JSON for DeveloperAssessment. If feasible, "
                    "return implementation_notes=[]; execution and contracts have not been "
                    "checked here. Do not generate SQL, Python, contracts or a verification "
                    "verdict. Schema: "
                    + json.dumps(DeveloperAssessment.model_json_schema(), ensure_ascii=False)
                ),
                user_payload={**({"clarification_answers": clarification} if clarification else {}),
                              "pipeline_spec": checked.model_dump(mode="json"),
                              "compiled_stage_ids": list(stage_sql)},
            ))
            assessment = DeveloperAssessment.model_validate_json(response.content)
            if not assessment.feasible:
                return DeveloperResult(status="needs_clarification", pipeline_id=checked.id,
                                       clarifications=assessment.clarifications,
                                       implementation_notes=assessment.implementation_notes)
            # Model commentary cannot become a correctness claim in the artifact.
            notes = []
        return DeveloperResult(status="compiled", pipeline_id=checked.id,
                               sql=sql, stage_sql=stage_sql, implementation_notes=notes)

    def repair(self, specification: PipelineSpec, confirmed: ConfirmedRequirements,
               report: VerificationReport, task: RepairProposal,
               repair_number: int) -> PipelineSpec:
        """Apply a bounded typed task; the verifier's diagnosis is not executable code."""
        from .verifier import apply_repair
        return apply_repair(specification, confirmed, report, task, repair_number)
