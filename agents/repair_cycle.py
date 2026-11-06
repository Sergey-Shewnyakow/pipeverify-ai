"""Run a confirmed PipelineSpec through bounded, evidence-preserving repair."""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from backend.models import PipelineSpec, Requirement
from backend.verification_engine import VerificationEngine

from .developer import PipelineDeveloper
from .models import (
    AgentError, AgentMetric, ConfirmedRequirements, Counterexample, CycleAttempt,
    DeveloperResult, OrchestrationResult, PipelineVersion, ProviderCall, TraceEvent,
)
from .provider import LLMProvider, MeteredProvider, ProviderConfig, ProviderError
from .verifier import RepairRejected, VerificationAgent


class BoundedRepairCycle:
    """The model diagnoses; the developer applies allowlisted IR patches; the engine decides."""

    def __init__(self, provider: LLMProvider, config: ProviderConfig,
                 *, max_repair_attempts: int = 3,
                 assess_initial_with_model: bool = True,
                 engine: VerificationEngine | None = None,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        if not 0 <= max_repair_attempts <= 3:
            raise ValueError("repair cycle permits zero to three automatic repairs")
        self.max_repair_attempts = max_repair_attempts
        self.assess_initial_with_model = assess_initial_with_model
        self.measured = MeteredProvider(
            provider, config, on_call_started=on_call_started,
            on_call_finished=on_call_finished,
        )
        self.developer = PipelineDeveloper(self.measured)
        self.verifier = VerificationAgent(self.measured)
        self.engine = engine or VerificationEngine()

    def run(self, spec: PipelineSpec, confirmed: ConfirmedRequirements,
            data_dir: Path, *, timeout_seconds: float = 10.0,
            request_id: str | None = None) -> OrchestrationResult:
        spec = PipelineSpec.from_json(spec.to_json())
        expected = [Requirement(id=item.id, text=item.text)
                    for item in confirmed.specification.requirements]
        if spec.sources != confirmed.specification.sources or spec.requirements != expected:
            raise ValueError("confirmed requirements and source metadata do not match the pipeline")
        versions = [PipelineVersion(version=0, reason="original confirmed pipeline",
                                    specification=spec)]
        attempts: list[CycleAttempt] = []
        metrics: list[AgentMetric] = []
        trace: list[TraceEvent] = []

        def event(agent: str, kind: str, detail: str) -> None:
            trace.append(TraceEvent(sequence=len(trace) + 1, agent=agent,
                                    event=kind, detail=detail))

        def finish(status: str, errors: list[AgentError] | None = None) -> OrchestrationResult:
            repaired = len(versions) > 1
            outcome = (
                "success" if status == "completed" and repaired else
                "needs_clarification" if status == "needs_clarification" else
                "partial" if repaired and status != "completed" else
                "unrepairable" if status != "completed" else None
            )
            return OrchestrationResult(
                status=status, request_id=request_id or spec.id,
                requirements=confirmed.specification, versions=versions,
                attempts=attempts, errors=errors or [], trace=trace, metrics=metrics,
                provider_stats=self.measured.stats.model_copy(deep=True),
                repair_outcome=outcome,
                failure_kind=("model_error" if errors and any(
                    item.code in {"api_error", "transport_error", "request_limit"}
                    for item in errors) else "response_error" if errors and any(
                    item.code == "invalid_repair_proposal" for item in errors)
                    else "pipeline_error" if status == "failed" else None),
            )

        for repair_number in range(self.max_repair_attempts + 1):
            current = versions[-1]
            event("developer", "started", f"compile version {current.version}")
            start = time.perf_counter()
            call_start = len(self.measured.stats.calls)
            try:
                compiled = self.developer.compile(
                    current.specification,
                    assess_with_model=current.version == 0 and self.assess_initial_with_model,
                )
            except (ProviderError, ValidationError) as error:
                code = error.code if isinstance(error, ProviderError) else "invalid_developer_response"
                compiled = DeveloperResult(status="failed", pipeline_id=current.specification.id,
                                           errors=[AgentError(agent="developer", code=code,
                                                              message="developer assessment failed")])
            metrics.append(_metric("developer", self.measured, call_start, start))
            if compiled.status == "needs_clarification":
                attempts.append(CycleAttempt(attempt=len(attempts), version=current.version,
                                             developer=compiled, status="incomplete"))
                return finish("needs_clarification")
            if compiled.status != "compiled":
                attempts.append(CycleAttempt(attempt=len(attempts), version=current.version,
                                             developer=compiled, status="failed",
                                             errors=compiled.errors))
                return finish("failed", compiled.errors)

            event("orchestrator", "verification_started", f"version {current.version}")
            report = self.engine.verify(current.specification, data_dir, timeout_seconds)
            violations = [check for check in report.checks if check.status == "violation"]
            state = "passed" if report.passed else "violation" if violations else "incomplete"
            attempts.append(CycleAttempt(
                attempt=len(attempts), version=current.version, developer=compiled,
                report=report, status=state,
                violated_contract_ids=sorted({check.contract_id for check in violations
                                              if check.contract_id}),
                counterexamples=[Counterexample(
                    check_id=check.id, contract_id=check.contract_id,
                    task_ids=check.task_ids, message=check.detail,
                    expected=check.expected, observed=check.observed,
                ) for check in violations],
            ))
            event("orchestrator", "verification_finished", f"version {current.version}: {report.status}")
            if report.passed:
                return finish("completed")
            if state == "incomplete":
                return finish("verification_incomplete")
            if repair_number >= self.max_repair_attempts:
                return finish("repair_limit_exceeded")

            call_start = len(self.measured.stats.calls)
            start = time.perf_counter()
            event("verifier", "started", f"diagnose version {current.version}")
            try:
                proposal = self.verifier.propose(confirmed, current.specification, report)
            except (RepairRejected, ProviderError, ValidationError) as error:
                metrics.append(_metric("verifier", self.measured, call_start, start))
                code = ("repair_rejected" if isinstance(error, RepairRejected) else
                        error.code if isinstance(error, ProviderError) else "invalid_repair_proposal")
                issue = AgentError(agent="verifier", code=code,
                                   message=str(error) if isinstance(error, RepairRejected)
                                   else "diagnosis unavailable or invalid")
                attempts[-1] = attempts[-1].model_copy(update={"status": "repair_refused",
                                                         "errors": [issue]})
                return finish("repair_refused", [issue])
            metrics.append(_metric("verifier", self.measured, call_start, start))
            attempts[-1] = attempts[-1].model_copy(update={"repair": proposal})
            event("verifier", "proposal_received", proposal.based_on_check_id)
            if proposal.clarifications:
                return finish("needs_clarification")
            try:
                event("developer", "repair_started", proposal.based_on_check_id)
                repaired = self.developer.repair(current.specification, confirmed, report,
                                                proposal, repair_number + 1)
            except RepairRejected as error:
                issue = AgentError(agent="developer", code="repair_rejected", message=str(error))
                attempts[-1] = attempts[-1].model_copy(update={"status": "repair_refused",
                                                         "errors": [issue]})
                return finish("repair_refused", [issue])
            versions.append(PipelineVersion(version=len(versions),
                                            reason=f"typed repair from {proposal.based_on_check_id}",
                                            specification=repaired))
            event("developer", "repair_applied", f"version {versions[-1].version}")
        raise AssertionError("bounded repair loop exhausted unexpectedly")


def _metric(agent: str, metered: MeteredProvider, start_index: int,
            started: float) -> AgentMetric:
    calls = metered.stats.calls[start_index:]
    cost = None if any(call.cost_usd is None for call in calls) else sum(
        (call.cost_usd or Decimal("0") for call in calls), Decimal("0"))
    return AgentMetric(
        agent=agent, duration_ms=(time.perf_counter() - started) * 1000,
        requests=len(calls), errors=sum(call.error_code is not None for call in calls),
        input_tokens=sum(call.prompt_tokens or 0 for call in calls),
        output_tokens=sum(call.completion_tokens or 0 for call in calls),
        cost_usd=cost,
    )
