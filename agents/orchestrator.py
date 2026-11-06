"""Bounded end-to-end agent cycle with deterministic verification as the authority."""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from backend.demo import demo_pipeline
from backend.stock_demo import stock_pipeline
from backend.models import CrossStageContract, Derive, PipelineSpec, Source
from backend.verification_engine import VerificationEngine

from .developer import PipelineDeveloper
from .models import (
    AgentError, AgentMetric, AgentRun, Counterexample, CycleAttempt, OrchestrationResult,
    PipelineVersion, ProviderCall, TraceEvent,
)
from .provider import LLMProvider, ProviderConfig, ProviderError
from .roles import PipelineArchitect
from .verifier import RepairRejected, VerificationAgent
from .workflow import AgentWorkflow


class PipelineOrchestrator:
    def __init__(self, config: ProviderConfig | None = None,
                 provider: LLMProvider | None = None, *, max_repair_attempts: int = 3,
                 verification_engine: VerificationEngine | None = None,
                 developer: PipelineDeveloper | None = None,
                 contract_enricher: Callable[[PipelineSpec], PipelineSpec] | None = None,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        if not 0 <= max_repair_attempts <= 3:
            raise ValueError("max_repair_attempts must be between zero and three")
        self.max_repair_attempts = max_repair_attempts
        self.workflow = AgentWorkflow(
            config=config, provider=provider,
            on_call_started=on_call_started, on_call_finished=on_call_finished,
        )
        self.developer = developer or PipelineDeveloper(self.workflow.measured)
        self.verifier = VerificationAgent(self.workflow.measured)
        self.engine = verification_engine or VerificationEngine()
        self.contract_enricher = contract_enricher or _attach_trusted_oracle

    def run(self, request_id: str, text: str, sources: list[Source], data_dir: Path,
            *, confirm_requirements: bool = False,
            stop_after_compile: bool = False,
            timeout_seconds: float = 10.0,
            previous_result: OrchestrationResult | None = None,
            on_progress: Callable[[TraceEvent], None] | None = None) -> OrchestrationResult:
        trace: list[TraceEvent] = list(previous_result.trace) if previous_result else []
        metrics: list[AgentMetric] = list(previous_result.metrics) if previous_result else []
        errors: list[AgentError] = []
        def emit(agent: str, event: str, detail: str) -> None:
            item = _event(trace, agent, event, detail)
            trace.append(item)
            if on_progress:
                on_progress(item)

        if (previous_result is not None and previous_result.status == "needs_clarification"
                and not confirm_requirements):
            self.workflow.measured.stats = previous_result.provider_stats.model_copy(deep=True)
            before = len(self.workflow.measured.stats.calls)
            started = time.perf_counter()
            analysis = self.workflow.analyze(request_id, text, sources)
            metrics.append(_provider_metric(self.workflow, "analyst", before, started))
            for item in analysis.trace:
                emit(item.agent, item.event, item.detail)
        elif previous_result is not None:
            previous = previous_result.requirements
            if (not confirm_requirements or previous_result.status != "awaiting_confirmation"
                    or previous is None or previous.request_id != request_id
                    or previous.original_text != text or previous.sources != sources):
                raise ValueError("confirmed run does not match pending requirements and sources")
            self.workflow.measured.stats = previous_result.provider_stats.model_copy(deep=True)
            analysis = AgentRun(status="awaiting_confirmation", requirements=previous,
                                trace=trace, provider_stats=self.workflow.measured.stats)
        else:
            before = len(self.workflow.measured.stats.calls)
            started = time.perf_counter()
            analysis = self.workflow.analyze(request_id, text, sources)
            metrics.append(_provider_metric(self.workflow, "analyst", before, started))
            trace.extend(analysis.trace)
            if on_progress:
                for item in analysis.trace:
                    on_progress(item)
        if analysis.status == "needs_clarification":
            return self._result("needs_clarification", request_id, analysis.requirements,
                                trace, metrics, errors, [])
        if analysis.status != "awaiting_confirmation" or analysis.requirements is None:
            return self._result("failed", request_id, analysis.requirements, trace,
                                metrics, analysis.errors, [])
        if not confirm_requirements:
            return self._result("awaiting_confirmation", request_id, analysis.requirements,
                                trace, metrics, [], [])

        from .models import ConfirmedRequirements
        confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
        before = len(self.workflow.measured.stats.calls)
        started = time.perf_counter()
        architecture_run = self.workflow.design(confirmed, previous=analysis)
        metrics.append(_provider_metric(self.workflow, "architect", before, started))
        new_events = architecture_run.trace[len(analysis.trace):]
        trace.extend(new_events)
        if on_progress:
            for item in new_events:
                on_progress(item)
        if architecture_run.status != "ready" or architecture_run.proposal is None:
            return self._result("failed", request_id, analysis.requirements, trace,
                                metrics, architecture_run.errors, [], architecture_run.proposal)

        architecture = architecture_run.proposal
        current = self.contract_enricher(architecture.pipeline)
        versions = [PipelineVersion(version=0, reason="initial architecture",
                                     specification=current)]
        attempts: list[CycleAttempt] = []
        applied_repairs = 0
        while True:
            version = versions[-1]
            emit("developer", "started", f"compile version {version.version}")
            before = len(self.workflow.measured.stats.calls)
            start = time.perf_counter()
            try:
                compiled = self.developer.compile(version.specification,
                                                  assess_with_model=version.version == 0)
            except (ProviderError, ValidationError) as error:
                code = error.code if isinstance(error, ProviderError) else "invalid_developer_response"
                issue = AgentError(agent="developer", code=code,
                                   message=str(error) if isinstance(error, ProviderError)
                                   else "developer output failed typed validation")
                from .models import DeveloperResult
                compiled = DeveloperResult(status="failed", pipeline_id=version.specification.id,
                                           errors=[issue])
            metrics.append(_provider_metric(self.workflow, "developer", before, start))
            emit("developer", compiled.status, f"version {version.version}")
            if compiled.status == "needs_clarification":
                attempts.append(CycleAttempt(attempt=len(attempts), version=version.version,
                                             developer=compiled, status="incomplete"))
                return self._result("needs_clarification", request_id, analysis.requirements,
                                    trace, metrics, errors, attempts, architecture, versions)
            if compiled.status != "compiled":
                issue = compiled.errors
                errors.extend(issue)
                attempts.append(CycleAttempt(attempt=len(attempts), version=version.version,
                                             developer=compiled, errors=issue, status="failed"))
                return self._result("failed", request_id, analysis.requirements, trace,
                                    metrics, errors, attempts, architecture, versions)

            if stop_after_compile:
                attempts.append(CycleAttempt(attempt=len(attempts), version=version.version,
                                             developer=compiled, status="compiled"))
                return self._result("ready_for_verification", request_id,
                                    analysis.requirements, trace, metrics, errors,
                                    attempts, architecture, versions)

            emit("orchestrator", "verification_started", f"version {version.version}")
            report = self.engine.verify(version.specification, data_dir, timeout_seconds)
            if report.passed:
                status = "passed"
            elif any(check.status == "violation" for check in report.checks):
                status = "violation"
            else:
                status = "incomplete"
            attempts.append(CycleAttempt(attempt=len(attempts), version=version.version,
                                         developer=compiled, report=report, status=status,
                                         counterexamples=_counterexamples(report),
                                         violated_contract_ids=sorted({
                                             check.contract_id for check in report.checks
                                             if check.status == "violation" and check.contract_id})))
            emit("orchestrator", "verification_finished",
                 f"version {version.version}: {report.status}")
            if report.passed:
                return self._result("completed", request_id, analysis.requirements, trace,
                                    metrics, errors, attempts, architecture, versions)
            if status == "incomplete":
                return self._result("verification_incomplete", request_id,
                                    analysis.requirements, trace, metrics, errors,
                                    attempts, architecture, versions)
            if applied_repairs >= self.max_repair_attempts:
                return self._result("repair_limit_exceeded", request_id,
                                    analysis.requirements, trace, metrics, errors,
                                    attempts, architecture, versions)

            before = len(self.workflow.measured.stats.calls)
            started = time.perf_counter()
            emit("verifier", "started", f"diagnose version {version.version}")
            try:
                proposal = self.verifier.propose(confirmed, version.specification, report)
            except Exception as error:
                metric = _provider_metric(self.workflow, "verifier", before, started)
                metrics.append(metric)
                if isinstance(error, RepairRejected):
                    issue = AgentError(agent="verifier", code="repair_rejected", message=str(error))
                    attempts[-1] = attempts[-1].model_copy(update={
                        "status": "repair_refused", "errors": [issue]})
                    return self._result("repair_refused", request_id, analysis.requirements,
                                        trace, metrics, [issue], attempts, architecture, versions)
                from .provider import ProviderError
                if isinstance(error, ProviderError):
                    issue = AgentError(agent="verifier", code=error.code, message=str(error))
                elif isinstance(error, ValidationError):
                    issue = AgentError(agent="verifier", code="invalid_repair_proposal",
                                       message="verifier output failed typed validation")
                else:
                    issue = AgentError(agent="verifier", code="verification_agent_error",
                                       message=str(error))
                attempts[-1] = attempts[-1].model_copy(update={"errors": [issue]})
                return self._result("failed", request_id, analysis.requirements, trace,
                                    metrics, [issue], attempts, architecture, versions)
            metrics.append(_provider_metric(self.workflow, "verifier", before, started))
            emit("verifier", "proposal_received", proposal.based_on_check_id)
            attempts[-1] = attempts[-1].model_copy(update={"repair": proposal})
            if proposal.clarifications:
                return self._result("needs_clarification", request_id,
                                    analysis.requirements, trace, metrics, errors,
                                    attempts, architecture, versions)
            try:
                emit("developer", "repair_started", proposal.based_on_check_id)
                repaired = self.developer.repair(version.specification, confirmed, report,
                                                proposal, applied_repairs + 1)
            except RepairRejected as error:
                issue = AgentError(agent="verifier", code="repair_rejected", message=str(error))
                attempts[-1] = attempts[-1].model_copy(update={
                    "status": "repair_refused", "errors": [issue]})
                return self._result("repair_refused", request_id, analysis.requirements,
                                    trace, metrics, [issue], attempts, architecture, versions)
            applied_repairs += 1
            versions.append(PipelineVersion(version=len(versions),
                                            reason=f"verified repair {applied_repairs}",
                                            specification=repaired))
            emit("orchestrator", "repair_applied",
                 f"created version {versions[-1].version}")

    def _result(self, status, request_id, requirements, trace, metrics, errors,
                attempts, architecture=None, versions=None):
        return OrchestrationResult(
            status=status, request_id=request_id, requirements=requirements,
            architecture=architecture, versions=versions or [], attempts=attempts,
            errors=errors, trace=trace, metrics=metrics,
            provider_stats=self.workflow.measured.stats.model_copy(deep=True),
            failure_kind=_failure_kind(errors) if status == "failed" else None,
            repair_outcome=_repair_outcome(status, versions or [], attempts),
        )


def _counterexamples(report):
    return [Counterexample(check_id=check.id, contract_id=check.contract_id,
                           task_ids=check.task_ids, message=check.detail,
                           expected=check.expected, observed=check.observed)
            for check in report.checks if check.status == "violation"]


def _repair_outcome(status, versions, attempts):
    if status == "completed":
        return "success" if len(versions) > 1 else None
    if status == "needs_clarification":
        return "needs_clarification"
    if status in {"repair_refused", "repair_limit_exceeded", "failed", "verification_incomplete"}:
        return "partial" if len(versions) > 1 else "unrepairable"
    return None


def _attach_trusted_oracle(specification: PipelineSpec) -> PipelineSpec:
    """Attach trusted fixture contracts only for independently recognized semantics."""
    from backend.models import RevenueRelation, StockRelation
    for fixture, required, relation_type in (
        (demo_pipeline(), {"paid_only", "line_price", "customer_total"}, RevenueRelation),
        (stock_pipeline(), {"movement_types", "stock_formula", "product_grain"}, StockRelation),
    ):
        if specification.sources != fixture.sources:
            continue
        if not required <= {item.id for item in specification.requirements}:
            continue
        # Requirement IDs alone are model-controlled. Their text must match the
        # independently curated fixture rules before its confirmed oracle applies.
        reference = {item.id: item.text for item in fixture.requirements}
        actual = {item.id: item.text for item in specification.requirements}
        revenue_mock = {
            "paid_only": "Использовать только оплаченные заказы",
            "line_price": "Стоимость позиции равна quantity * unit_price",
            "customer_total": "Суммировать выручку по каждому клиенту",
        }
        if any(actual.get(key) not in ({reference[key], revenue_mock.get(key)} - {None})
               for key in required):
            continue
        contracts = [item for item in fixture.contracts
                     if isinstance(item, CrossStageContract)
                     and isinstance(item.relation, relation_type)]
        contracts = [item.model_copy(update={
            "target": specification.result,
            "related_nodes": [source.id for source in specification.sources]
                             + [specification.result],
        }) for item in contracts]
        document = specification.model_dump(mode="python")
        document["contracts"] = contracts
        try:
            return PipelineSpec.model_validate(document)
        except ValidationError:
            return specification
    # This exact rule set was confirmed by the user before design. Bind the
    # curated domain oracle to model-chosen stage/column names; never infer a
    # new business rule from an unconfirmed model response.
    revenue_fixture = demo_pipeline()
    confirmed_text = {
        "Рассчитать сумму выручки по каждому клиенту только по оплаченным заказам",
        "Оплаченный заказ имеет status = 'paid'",
        "Стоимость позиции равна quantity * unit_price",
        "Связать orders и order_items по orders.order_id = order_items.order_id",
    }
    texts = {item.text.strip().rstrip(".") for item in specification.requirements}
    if specification.sources != revenue_fixture.sources or texts != confirmed_text:
        return specification
    calculations = [item for item in specification.operations
                    if isinstance(item, Derive)
                    and item.multiply == ("quantity", "unit_price")]
    numeric = [item.name for item in specification.target.output_schema.columns
               if item.type in {"integer", "decimal"} and item.name != "customer_id"]
    if len(calculations) != 1 or len(numeric) != 1:
        return specification
    relation = next(item.relation for item in revenue_fixture.contracts
                    if isinstance(item, CrossStageContract) and item.id == "paid_revenue")
    relation = relation.model_copy(update={"line_amount_column": calculations[0].name,
                                    "result_revenue_column": numeric[0]})
    all_requirements = [item.id for item in specification.requirements]
    paid_requirement = next(item.id for item in specification.requirements
                            if "status = 'paid'" in item.text)
    related_nodes = [item.id for item in specification.sources] + [
        item.id for item in specification.operations]
    contracts = [item.model_copy(update={
        "target": specification.result,
        "related_nodes": related_nodes,
        "relation": relation,
        "requirement_ids": (all_requirements if item.id == "paid_revenue"
                            else [paid_requirement]),
        "provenance": item.provenance.model_copy(update={
            "evidence": " ".join(item.text for item in specification.requirements),
        }),
    }) for item in revenue_fixture.contracts if isinstance(item, CrossStageContract)]
    document = specification.model_dump(mode="python")
    document["contracts"] = contracts
    try:
        return PipelineSpec.model_validate(document)
    except ValidationError:
        return specification


def _failure_kind(errors: list[AgentError]):
    codes = {item.code for item in errors}
    if codes & {"invalid_json", "invalid_requirements", "invalid_pipeline_spec",
                "invalid_repair_proposal", "invalid_developer_response"}:
        return "response_error"
    if codes & {"compile_failed", "verification_agent_error", "repair_rejected"}:
        return "pipeline_error"
    return "model_error" if errors else "pipeline_error"


def _provider_metric(workflow: AgentWorkflow, agent: str, call_start: int,
                     started: float) -> AgentMetric:
    calls = workflow.measured.stats.calls[call_start:]
    cost = None if any(call.cost_usd is None for call in calls) else sum(
        (call.cost_usd or Decimal("0") for call in calls), Decimal("0"))
    return AgentMetric(
        agent=agent, duration_ms=(time.perf_counter() - started) * 1000,
        requests=len(calls), errors=sum(call.error_code is not None for call in calls),
        input_tokens=sum(call.prompt_tokens or 0 for call in calls),
        output_tokens=sum(call.completion_tokens or 0 for call in calls),
        cost_usd=cost,
    )


def _event(trace: list[TraceEvent], agent: str, event: str, detail: str) -> TraceEvent:
    return TraceEvent(sequence=len(trace) + 1, agent=agent,
                      event=event, detail=detail)
