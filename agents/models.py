"""Typed agent inputs, outputs, execution states, and safe diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.models import CustomerMetricRelation, PipelineSpec, Requirement, ResultThreshold, RevenueRelation, Source, StockRelation, QueryRelation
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


class AnalystAnswer(StrictAgentModel):
    question_id: str = Field(min_length=1)
    question: str = Field(min_length=1)
    answer: str = Field(min_length=1, max_length=2000)


BusinessRuleId = Literal["paid_only", "line_value", "customer_total", "order_join",
                         "movement_categories", "stock_balance", "all_products",
                         "customer_order_count", "customer_average_order", "metric_threshold"]


class RuleInterpretation(StrictAgentModel):
    requirement_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    rule_ids: list[BusinessRuleId] = Field(min_length=1, max_length=10)
    unresolved: list[str] = Field(default_factory=list)
    threshold: ResultThreshold | None = None

    @model_validator(mode="after")
    def threshold_parameters(self):
        if ("metric_threshold" in self.rule_ids) != (self.threshold is not None):
            raise ValueError("metric_threshold requires exactly one typed threshold")
        return self


class RequirementsDraft(StrictAgentModel):
    requirements: list[ExtractedRequirement]
    clarifications: list[Clarification]
    interpretations: list[RuleInterpretation] = Field(default_factory=list)
    query: QueryRelation | None = Field(default=None, exclude_if=lambda value: value is None)


class RequirementsSpec(StrictAgentModel):
    request_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    original_text: str = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)
    requirements: list[ExtractedRequirement]
    clarifications: list[Clarification]
    query: QueryRelation | None = Field(default=None, exclude_if=lambda value: value is None)
    clarification_answers: list[AnalystAnswer] = Field(default_factory=list, max_length=30,
        exclude_if=lambda value: not value)

    def user_statements(self) -> list[str]:
        return [self.original_text, *[item.answer for item in self.clarification_answers]]

    @model_validator(mode="after")
    def evidence_and_ids(self) -> RequirementsSpec:
        ids = [item.id for item in self.requirements + self.clarifications]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate requirement or clarification ID")
        if not ids:
            raise ValueError("at least one requirement or clarification is needed")
        for item in self.requirements:
            if not any(item.evidence in statement for statement in self.user_statements()):
                raise ValueError(f"{item.id}: evidence is not quoted from user text")
        source_ids = [source.id for source in self.sources]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("duplicate source ID")
        if self.query is not None:
            from backend.query_semantics import validate_query
            validate_query(self.query, self.sources)
            if not self.clarifications:
                sentences = [s.strip() for statement in self.user_statements()
                             for s in re.split(r"(?<=[.!?])\s+", statement) if s.strip()]
                if any(not any(r.evidence in sentence or sentence in r.evidence for r in self.requirements)
                       for sentence in sentences):
                    raise ValueError("query requirements omit a sentence of the user's task")
        return self


class ReviewRule(StrictAgentModel):
    kind: Literal["filter", "join", "formula", "group", "select", "distinct"]
    expression: str
    requirement_ids: list[str]
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ContractDecision(StrictAgentModel):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    accept: bool = Field(strict=True)


class ContractReview(StrictAgentModel):
    revision: str
    oracle: Literal["paid_revenue", "stock_balance", "customer_metric", "query_result"] | None
    parameters: CustomerMetricRelation | RevenueRelation | StockRelation | QueryRelation | None
    rules: list[ReviewRule]
    applicability: str
    gaps: list[str]
    decision: ContractDecision | None = None
    decided_at: datetime | None = None
    binding_error: str | None = None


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
    provider: str | None = None
    fallback_reason: str | None = None
    usage_estimated: bool = False
    duration_ms: float = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    cost_usd: Decimal | None = Field(default=None, ge=0)
    error_code: str | None = None


class ProviderStats(StrictAgentModel):
    active_seconds: float = Field(default=0, ge=0)
    requests: int = 0
    errors: int = 0
    duration_ms: float = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal | None = Field(default=None, ge=0)
    calls: list[ProviderCall] = Field(default_factory=list)
    fallback_routes: dict[str, str] = Field(default_factory=dict)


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


class SetMultiplyRepair(StrictAgentModel):
    kind: Literal["set_multiply"]
    calculation_id: str
    columns: tuple[str, str]
    requirement_id: str


class SetAggregateRepair(StrictAgentModel):
    kind: Literal["set_aggregate"]
    group_id: str
    function: Literal["sum", "count", "avg"]
    column: str
    requirement_id: str


class SetResultThresholdRepair(StrictAgentModel):
    kind: Literal["set_result_threshold"]
    comparison_id: str
    threshold: ResultThreshold
    requirement_id: str


class InsertResultThresholdRepair(StrictAgentModel):
    kind: Literal["insert_result_threshold"]
    requirement_id: str


class RemoveResultThresholdRepair(StrictAgentModel):
    kind: Literal["remove_result_threshold"]
    comparison_id: str
    requirement_id: str


class SetOrderGrainRepair(StrictAgentModel):
    kind: Literal["set_order_grain"]
    group_id: str
    requirement_id: str
    column: str | None = None


class RebuildQueryRepair(StrictAgentModel):
    kind: Literal["rebuild_query"]
    requirement_id: str


RepairPatch = Annotated[
    InsertFilterRepair | SetJoinKeyRepair | SetGroupKeyRepair |
    SetSubtractOrderRepair | SetFilterValueRepair | SetMultiplyRepair |
    SetAggregateRepair | SetResultThresholdRepair | InsertResultThresholdRepair | RemoveResultThresholdRepair |
    SetOrderGrainRepair | RebuildQueryRepair,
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


class ReportEvidence(StrictAgentModel):
    fingerprint: str | None = None
    report: VerificationReport


class CycleAttempt(StrictAgentModel):
    fingerprint: str | None = None
    earlier_reports: list[ReportEvidence] = Field(default_factory=list)
    attempt: int = Field(ge=0)
    version: int = Field(ge=0)
    developer: DeveloperResult
    report: VerificationReport | None = None
    repair: RepairProposal | None = None
    errors: list[AgentError] = Field(default_factory=list)
    counterexamples: list[Counterexample] = Field(default_factory=list)
    violated_contract_ids: list[str] = Field(default_factory=list)
    status: Literal["compiled", "passed", "violation", "incomplete", "failed", "repair_refused"]


class RunPause(StrictAgentModel):
    id: str
    role: Literal["analyst", "architect", "developer", "verifier", "orchestrator"]
    return_stage: Literal["analysis", "design", "compile", "verify", "repair"]
    requirements_revision: str
    specification_version: int | None
    expected_answer: Literal["revised_task", "question_answers", "contract_decision", "verify", "repair"]
    questions: list[Clarification] = Field(min_length=1)


class ClarificationReply(StrictAgentModel):
    pause_id: str
    answers: dict[str, Annotated[str, Field(min_length=1, max_length=2000)]] = Field(default_factory=dict)
    revised_task: str | None = Field(default=None, min_length=1, max_length=2000)


class ClarificationExchange(StrictAgentModel):
    pause: RunPause
    reply: ClarificationReply


class OrchestrationResult(StrictAgentModel):
    remaining_repairs: int | None = None
    pause: RunPause | None = None
    exchanges: list[ClarificationExchange] = Field(default_factory=list)
    prior_branches: list[OrchestrationResult] = Field(default_factory=list)
    confirmed_by: Literal["user", "benchmark_curator"] | None = None
    contract_review: ContractReview | None = None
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
