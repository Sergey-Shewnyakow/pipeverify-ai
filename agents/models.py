"""Typed agent inputs, outputs, execution states, and safe diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.models import PipelineSpec, Requirement, Source
from backend.verification import VerificationReport


class StrictAgentModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExtractedRequirement(StrictAgentModel):
    id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    text: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class Clarification(StrictAgentModel):
    id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    question: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class RequirementsDraft(StrictAgentModel):
    requirements: list[ExtractedRequirement]
    clarifications: list[Clarification]


class RequirementsSpec(StrictAgentModel):
    request_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    original_text: str = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)
    requirements: list[ExtractedRequirement]
    clarifications: list[Clarification]

    @model_validator(mode="after")
    def evidence_and_ids(self) -> RequirementsSpec:
        ids = [item.id for item in self.requirements + self.clarifications]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate requirement or clarification ID")
        if not ids:
            raise ValueError("at least one requirement or clarification is needed")
        for item in self.requirements:
            if item.evidence not in self.original_text:
                raise ValueError(f"{item.id}: evidence is not quoted from user text")
        source_ids = [source.id for source in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("duplicate source ID")
        return self


class ConfirmedRequirements(StrictAgentModel):
    specification: RequirementsSpec
    confirmed_by: Literal["user", "benchmark_curator"]

    @model_validator(mode="after")
    def no_open_questions(self) -> ConfirmedRequirements:
        if self.specification.clarifications:
            raise ValueError("requirements have unresolved clarifications")
        return self


class ArchitectureDecision(StrictAgentModel):
    decision: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    requirement_ids: list[str] = Field(min_length=1)


class ArchitectureProposal(StrictAgentModel):
    pipeline: PipelineSpec
    decisions: list[ArchitectureDecision] = Field(min_length=1)

    def validate_against(self, confirmed: ConfirmedRequirements) -> None:
        expected_sources = confirmed.specification.sources
        if self.pipeline.sources != expected_sources:
            raise ValueError("pipeline sources differ from confirmed metadata")
        expected_requirements = [Requirement(id=item.id, text=item.text)
                                 for item in confirmed.specification.requirements]
        if self.pipeline.requirements != expected_requirements:
            raise ValueError("pipeline requirements differ from confirmed requirements")
        allowed = {item.id for item in expected_requirements}
        if any(not set(decision.requirement_ids) <= allowed for decision in self.decisions):
            raise ValueError("architecture decision references unknown requirement")
        if any(contract.provenance.status == "confirmed" for contract in self.pipeline.contracts):
            raise ValueError("agent-generated contracts require independent confirmation")


class AgentError(StrictAgentModel):
    agent: Literal["analyst", "architect", "developer", "verifier", "workflow"]
    code: str
    message: str
    details: list[dict[str, str]] = Field(default_factory=list)


class TraceEvent(StrictAgentModel):
    sequence: int
    agent: Literal["analyst", "architect", "developer", "verifier", "orchestrator", "workflow"]
    event: str
    detail: str
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ProviderCall(StrictAgentModel):
    agent: str
    model: str
    duration_ms: float = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    cost_usd: Decimal | None = Field(default=None, ge=0)
    error_code: str | None = None


class ProviderStats(StrictAgentModel):
    requests: int = 0
    errors: int = 0
    duration_ms: float = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal | None = Field(default=None, ge=0)
    calls: list[ProviderCall] = Field(default_factory=list)


class AgentRun(StrictAgentModel):
    status: Literal["needs_clarification", "awaiting_confirmation", "ready", "failed"]
    requirements: RequirementsSpec | None = None
    proposal: ArchitectureProposal | None = None
    errors: list[AgentError] = Field(default_factory=list)
    trace: list[TraceEvent] = Field(default_factory=list)
    provider_stats: ProviderStats = Field(default_factory=ProviderStats)


class InsertFilterRepair(StrictAgentModel):
    kind: Literal["insert_filter"]
    join_id: str
    column: str
    equals: str | int
    requirement_id: str


class SetJoinKeyRepair(StrictAgentModel):
    kind: Literal["set_join_key"]
    join_id: str
    column: str
    requirement_id: str


class SetGroupKeyRepair(StrictAgentModel):
    kind: Literal["set_group_key"]
    group_id: str
    column: str
    requirement_id: str


class SetSubtractOrderRepair(StrictAgentModel):
    kind: Literal["set_subtract_order"]
    calculation_id: str
    positive_column: str
    negative_column: str
    requirement_id: str


class SetFilterValueRepair(StrictAgentModel):
    kind: Literal["set_filter_value"]
    filter_id: str
    column: str
    equals: str
    requirement_id: str


RepairPatch = Annotated[
    InsertFilterRepair | SetJoinKeyRepair | SetGroupKeyRepair |
    SetSubtractOrderRepair | SetFilterValueRepair,
    Field(discriminator="kind"),
]


class RepairProposal(StrictAgentModel):
    based_on_check_id: str
    requirement_ids: list[str] = Field(min_length=1)
    explanation: str = Field(min_length=1)
    patch: RepairPatch | None = None
    clarifications: list[Clarification] = Field(default_factory=list)

    @model_validator(mode="after")
    def one_action(self) -> RepairProposal:
        if (self.patch is None) == (not self.clarifications):
            raise ValueError("provide exactly one of a repair patch or clarifications")
        return self


class DeveloperResult(StrictAgentModel):
    status: Literal["compiled", "failed", "needs_clarification"]
    pipeline_id: str
    sql: str | None = None
    stage_sql: dict[str, str] = Field(default_factory=dict)
    errors: list[AgentError] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)
    implementation_notes: list[str] = Field(default_factory=list)


class DeveloperAssessment(StrictAgentModel):
    """Model advice cannot supply executable code or override compiler output."""
    feasible: bool
    implementation_notes: list[str] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_reason_for_pause(self) -> DeveloperAssessment:
        if not self.feasible and not self.clarifications:
            raise ValueError("an infeasible implementation needs a clarification")
        if self.feasible and self.clarifications:
            raise ValueError("a feasible implementation cannot have unresolved clarifications")
        return self


class AgentMetric(StrictAgentModel):
    agent: Literal["analyst", "architect", "developer", "verifier"]
    duration_ms: float = Field(ge=0)
    requests: int = Field(ge=0)
    errors: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_usd: Decimal | None = Field(default=None, ge=0)


class PipelineVersion(StrictAgentModel):
    version: int = Field(ge=0)
    reason: str
    specification: PipelineSpec


class Counterexample(StrictAgentModel):
    check_id: str
    contract_id: str | None = None
    task_ids: list[str] = Field(default_factory=list)
    message: str
    expected: Any = None
    observed: Any = None


class CycleAttempt(StrictAgentModel):
    attempt: int = Field(ge=0)
    version: int = Field(ge=0)
    developer: DeveloperResult
    report: VerificationReport | None = None
    repair: RepairProposal | None = None
    errors: list[AgentError] = Field(default_factory=list)
    counterexamples: list[Counterexample] = Field(default_factory=list)
    violated_contract_ids: list[str] = Field(default_factory=list)
    status: Literal["compiled", "passed", "violation", "incomplete", "failed", "repair_refused"]


class OrchestrationResult(StrictAgentModel):
    status: Literal[
        "needs_clarification", "awaiting_confirmation", "ready_for_verification",
        "verification_failed", "completed", "repair_refused",
        "repair_limit_exceeded", "verification_incomplete", "failed",
    ]
    request_id: str
    requirements: RequirementsSpec | None = None
    architecture: ArchitectureProposal | None = None
    versions: list[PipelineVersion] = Field(default_factory=list)
    attempts: list[CycleAttempt] = Field(default_factory=list)
    errors: list[AgentError] = Field(default_factory=list)
    trace: list[TraceEvent] = Field(default_factory=list)
    metrics: list[AgentMetric] = Field(default_factory=list)
    provider_stats: ProviderStats = Field(default_factory=ProviderStats)
    failure_kind: Literal["model_error", "response_error", "pipeline_error"] | None = None
    repair_outcome: Literal["success", "partial", "unrepairable", "needs_clarification"] | None = None
