"""Bounded end-to-end agent cycle with deterministic verification as the authority."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Callable, Literal

from pydantic import ValidationError

from backend.models import PipelineSpec, Requirement, Source
from backend.verification import MAX_SOURCE_BYTES
from backend.verification_engine import VerificationEngine

from .developer import PipelineDeveloper
from .models import (
    AgentError, AgentMetric, AgentRun, Clarification, ClarificationExchange, RunPause, ClarificationReply,
    ConfirmedRequirements, Counterexample, CycleAttempt, DeveloperResult, OrchestrationResult,
    PipelineVersion, ProviderCall, ReportEvidence, TraceEvent, AnalystAnswer,
)
from .provider import LLMProvider, ProviderConfig, ProviderError
from .contract_review import bind_review, decide_review, prepare_review
from .models import ContractDecision
from .verifier import RepairRejected, VerificationAgent
from .workflow import AgentWorkflow
from .roles import validation_details


class PipelineOrchestrator:
    def __init__(self, config: ProviderConfig | None = None,
                 provider: LLMProvider | None = None, *, max_repair_attempts: int = 3,
                 verification_engine: VerificationEngine | None = None,
                 developer: PipelineDeveloper | None = None,
                 contract_enricher: Callable[[PipelineSpec], PipelineSpec] | None = None,
                 on_checkpoint: Callable | None = None,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        if not 0 <= max_repair_attempts <= 3:
            raise ValueError("repair cycle permits zero to three automatic repairs")
        self.max_repair_attempts = max_repair_attempts
        self.workflow = AgentWorkflow(
            config=config, provider=provider,
            on_call_started=on_call_started, on_call_finished=on_call_finished,
        )
        self.developer = developer or PipelineDeveloper(self.workflow.measured)
        self.verifier = VerificationAgent(self.workflow.measured)
        self.engine = verification_engine or VerificationEngine()
        self.contract_enricher = contract_enricher
        self.on_checkpoint = on_checkpoint

    def run(self, request_id: str, text: str, sources: list[Source], data_dir: Path,
            *, confirm_requirements: bool = False,
            contract_decision: ContractDecision | None = None,
            stop_after_compile: bool = False,
            timeout_seconds: float = 10.0,
            previous_result: OrchestrationResult | None = None,
            clarification_answers: list[AnalystAnswer] | None = None,
            on_progress: Callable[[TraceEvent], None] | None = None) -> OrchestrationResult:
        trace: list[TraceEvent] = list(previous_result.trace) if previous_result else []
        metrics: list[AgentMetric] = list(previous_result.metrics) if previous_result else []
        errors: list[AgentError] = []
        def emit(agent: str, event: str, detail: str) -> None:
            item = _event(trace, agent, event, detail)
            trace.append(item)
            if on_progress:
                on_progress(item)

        if previous_result is not None:
            previous = previous_result.requirements
            if (not confirm_requirements or previous_result.status != "awaiting_confirmation"
                    or previous is None or previous.request_id != request_id
                    or previous.original_text != text or previous.sources != sources):
                raise ValueError("confirmed run does not match pending requirements and sources")
            self.workflow.measured.restore(previous_result.provider_stats)
            analysis = AgentRun(status="awaiting_confirmation", requirements=previous,
                                trace=trace, provider_stats=self.workflow.measured.stats)
        else:
            before = len(self.workflow.measured.stats.calls)
            started = time.perf_counter()
            analysis = self.workflow.analyze(request_id, text, sources, clarification_answers=clarification_answers)
            metrics.append(_provider_metric(self.workflow, "analyst", before, started))
            trace.extend(analysis.trace)
            if on_progress:
                for item in analysis.trace:
                    on_progress(item)
        if analysis.status == "needs_clarification":
            result = self._result("needs_clarification", request_id, analysis.requirements,
                                  trace, metrics, errors, [])
            if analysis.requirements:
                result.contract_review = prepare_review(analysis.requirements)
            result.pause = run_pause(result)
            return result
        if analysis.status != "awaiting_confirmation" or analysis.requirements is None:
            return self._result("failed", request_id, analysis.requirements, trace,
                                metrics, analysis.errors, [])
        review = prepare_review(analysis.requirements)
        if contract_decision:
            review = decide_review(analysis.requirements, contract_decision)
        elif confirm_requirements and previous_result and previous_result.contract_review and previous_result.contract_review.decision:
            saved = previous_result.contract_review
            review = decide_review(analysis.requirements, saved.decision).model_copy(
                update={"decided_at": saved.decided_at})

        def finish(*args):
            result = self._result(*args)
            result.remaining_repairs = max(0, self.max_repair_attempts - repairs_used(previous_result)) if previous_result else self.max_repair_attempts
            result.contract_review = review
            if previous_result:
                result.exchanges = list(previous_result.exchanges)
                result.prior_branches = list(previous_result.prior_branches)
            result.pause = run_pause(result)
            return result

        if not confirm_requirements:
            return finish("awaiting_confirmation", request_id, analysis.requirements,
                                trace, metrics, [], [])

        confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
        before = len(self.workflow.measured.stats.calls)
        started = time.perf_counter()
        architecture_run = self.workflow.design(confirmed, previous=analysis, review=review)
        metrics.append(_provider_metric(self.workflow, "architect", before, started))
        new_events = architecture_run.trace[len(analysis.trace):]
        trace.extend(new_events)
        if on_progress:
            for item in new_events:
                on_progress(item)
        if architecture_run.status != "ready" or architecture_run.proposal is None:
            return finish("failed", request_id, analysis.requirements, trace,
                                metrics, architecture_run.errors, [], architecture_run.proposal)

        architecture = architecture_run.proposal
        current, binding_error = bind_review(architecture.pipeline, analysis.requirements, review)
        if binding_error:
            review = review.model_copy(update={"binding_error": binding_error})
            emit("orchestrator", "contract_binding_failed", binding_error)
        if self.contract_enricher and review.decision and review.decision.accept and not binding_error:
            current = self.contract_enricher(current)
        versions = [PipelineVersion(version=0, reason="initial architecture",
                                     specification=current)]
        state = finish("ready_for_verification", request_id, analysis.requirements, trace,
                       metrics, errors, [], architecture, versions)
        state.confirmed_by = confirmed.confirmed_by
        return self._advance(state, confirmed, data_dir, "compile", timeout_seconds,
                             stop_after_compile=stop_after_compile, on_progress=on_progress)

    def run_confirmed(self, spec: PipelineSpec, confirmed: ConfirmedRequirements,
                      data_dir: Path, *, request_id: str | None = None, timeout_seconds: float = 10,
                      assess_initial_with_model: bool = True) -> OrchestrationResult:
        spec = PipelineSpec.from_json(spec.to_json())
        req = confirmed.specification
        if spec.sources != req.sources or spec.requirements != [Requirement(id=r.id, text=r.text) for r in req.requirements]:
            raise ValueError("confirmed requirements and source metadata do not match the pipeline")
        state = OrchestrationResult(status="ready_for_verification", request_id=request_id or spec.id,
                                    requirements=req, confirmed_by=confirmed.confirmed_by,
                                    versions=[PipelineVersion(version=0, reason="original confirmed pipeline",
                                                              specification=spec)])
        return self._advance(state, confirmed, data_dir, "compile", timeout_seconds,
                             assess_initial=assess_initial_with_model)

    def resume(self, previous: OrchestrationResult, data_dir: Path, *,
               action: Literal["verify", "repair", "clarify"], reply: ClarificationReply | None = None,
               staged: bool = False, timeout_seconds: float = 10,
               on_progress: Callable[[TraceEvent], None] | None = None) -> OrchestrationResult:
        required = {"verify": "ready_for_verification", "repair": "verification_failed",
                    "clarify": "needs_clarification"}
        revising_incomplete = (action == "clarify" and previous.status == "verification_incomplete"
                               and run_pause(previous) is not None)
        retry_binding = action == "verify" and can_retry_binding(previous)
        if (previous.status != required[action] and not revising_incomplete and not retry_binding) or not previous.requirements:
            raise ValueError("Command does not match the saved checkpoint")
        state = previous.model_copy(deep=True)
        self.workflow.measured.restore(state.provider_stats)
        if action == "verify" and state.contract_review and state.contract_review.binding_error:
            current = state.versions[-1]
            rebound, error = bind_review(current.specification, state.requirements, state.contract_review)
            if rebound != current.specification and state.attempts and state.attempts[-1].report:
                attempt = state.attempts[-1]
                attempt.earlier_reports.append(ReportEvidence(report=attempt.report, fingerprint=attempt.fingerprint))
            state.versions[-1] = current.model_copy(update={"specification": rebound})
            state.contract_review = state.contract_review.model_copy(update={"binding_error": error})
        stage = action
        answers = None
        if action == "clarify":
            pause = validate_reply(state, reply)
            exchange = ClarificationExchange(pause=pause, reply=reply)
            state.exchanges.append(exchange)
            if reply.revised_task or pause.role == "analyst":
                # Analyst answers change requirements and always return to human confirmation.
                analyst_answers = [] if reply.revised_task else [
                    *state.requirements.clarification_answers,
                    *[AnalystAnswer(question_id=q.id, question=q.question, answer=reply.answers[q.id].strip())
                      for q in pause.questions]]
                trace = list(state.trace)

                def forward(item: TraceEvent) -> None:
                    item = item.model_copy(update={"sequence": len(trace) + 1})
                    trace.append(item)
                    if on_progress:
                        on_progress(item)

                forward(_event(trace, "orchestrator", "clarification_answered", pause.id))
                task = reply.revised_task.strip() if reply.revised_task else state.requirements.original_text
                result = self.run(state.request_id, task, state.requirements.sources,
                                  data_dir, on_progress=forward, clarification_answers=analyst_answers)
                result.prior_branches = [*previous.prior_branches, previous.model_copy(update={"prior_branches": []})]
                result.exchanges = state.exchanges
                result.metrics = state.metrics + result.metrics
                result.trace = trace
                result.remaining_repairs = max(0, self.max_repair_attempts - repairs_used(result))
                result.pause = run_pause(result)
                return result
            stage = pause.return_stage
            branch_start = max((i + 1 for i, item in enumerate(state.exchanges) if item.reply.revised_task), default=0)
            answers = [{"question_id": q.id, "question": q.question, "answer": item.reply.answers[q.id]}
                       for item in state.exchanges[branch_start:] if item.pause.role == pause.role
                       and item.pause.requirements_revision == pause.requirements_revision
                       and item.pause.specification_version == pause.specification_version
                       and item.reply.answers for q in item.pause.questions]
            state.pause = None
            event = _event(state.trace, pause.role, "clarification_answered", pause.id)
            state.trace.append(event)
            if on_progress:
                on_progress(event)
        confirmed = ConfirmedRequirements(specification=state.requirements,
                                          confirmed_by=state.confirmed_by or "user")
        return self._advance(state, confirmed, data_dir, stage, timeout_seconds,
                             stop_after_compile=staged and stage == "compile",
                             stop_after_verify=action == "verify", clarification=answers,
                             on_progress=on_progress)

    def continue_checkpoint(self, previous, directory, stage, *, staged=False, on_progress=None):
        if stage not in {"compile", "verify", "repair", "apply"} or not previous.versions:
            raise ValueError("Invalid saved continuation")
        state = previous.model_copy(deep=True)
        self.workflow.measured.restore(state.provider_stats)
        confirmed = ConfirmedRequirements(specification=state.requirements, confirmed_by=state.confirmed_by or "user")
        return self._advance(state, confirmed, directory, stage, 10.0,
                             stop_after_compile=staged and stage == "compile" and state.versions[-1].version == 0,
                             on_progress=on_progress)

    def _advance(self, state, confirmed, data_dir, stage, timeout_seconds, *,
                 stop_after_compile=False, stop_after_verify=False, assess_initial=True,
                 clarification=None, on_progress=None):
        """One compile/verify/repair route for automatic, stepped and benchmark runs."""
        def emit(agent, event, detail):
            item = _event(state.trace, agent, event, detail)
            state.trace.append(item)
            if on_progress:
                on_progress(item)

        def checkpoint(next_stage):
            state.remaining_repairs = max(0, self.max_repair_attempts - repairs_used(state))
            if self.on_checkpoint:
                state.provider_stats = self.workflow.measured.snapshot()
                self.on_checkpoint(state, next_stage)

        def finish(status):
            state.status = status
            state.remaining_repairs = max(0, self.max_repair_attempts - repairs_used(state))
            state.provider_stats = self.workflow.measured.snapshot()
            state.repair_outcome = _repair_outcome(status, state.versions, state.attempts)
            state.failure_kind = _failure_kind(state.errors) if status == "failed" else None
            state.pause = run_pause(state)
            return state

        refreshed = False
        while True:
            version = state.versions[-1]
            spec = version.specification
            if stage == "compile":
                if not clarification:
                    checkpoint("compile")
                emit("developer", "started", f"compile version {version.version}")
                before = len(self.workflow.measured.stats.calls)
                start = time.perf_counter()
                try:
                    compiled = self.developer.compile(spec, assess_with_model=assess_initial and version.version == 0,
                                                      **({"clarification": clarification} if clarification else {}))
                except (ProviderError, ValidationError) as error:
                    code = error.code if isinstance(error, ProviderError) else "invalid_developer_response"
                    compiled = DeveloperResult(status="failed", pipeline_id=spec.id, errors=[
                        AgentError(agent="developer", code=code, message=str(error),
                                   details=validation_details(error) if isinstance(error, ValidationError) else [])])
                state.metrics.append(_provider_metric(self.workflow, "developer", before, start))
                emit("developer", compiled.status, f"version {version.version}")
                if state.attempts and state.attempts[-1].version == version.version:
                    state.attempts.pop()  # Replace the paused assessment for this version.
                attempt = CycleAttempt(attempt=len(state.attempts), version=version.version, developer=compiled,
                                       status="compiled", errors=compiled.errors)
                state.attempts.append(attempt)
                if compiled.status == "needs_clarification":
                    attempt.status = "incomplete"
                    return finish("needs_clarification")
                if compiled.status == "failed":
                    attempt.status = "failed"
                    state.errors = compiled.errors
                    return finish("failed")
                if stop_after_compile:
                    return finish("ready_for_verification")
                state.status = "ready_for_verification"
                checkpoint("verify")
                stage = "verify"
                clarification = None

            attempt = state.attempts[-1]
            if stage in {"repair", "apply"}:
                current = evidence_fingerprint(spec, data_dir)
                if current is None or current != attempt.fingerprint:
                    if refreshed:
                        return finish("verification_incomplete")
                    refreshed = True
                    # Keep the original evidence, even when an edited CSV now passes.
                    if attempt.report:
                        attempt.earlier_reports.append(ReportEvidence(report=attempt.report, fingerprint=attempt.fingerprint))
                    attempt.repair = None
                    stage = "verify"
                    clarification = None
            if stage == "verify":
                emit("orchestrator", "verification_started", f"version {version.version}")
                # The engine reads exactly the bytes hashed for this report.
                with tempfile.TemporaryDirectory() as root:
                    frozen = Path(root)
                    attempt.fingerprint = evidence_fingerprint(spec, data_dir, snapshot=frozen)
                    report = self.engine.verify(spec, frozen if attempt.fingerprint else data_dir, timeout_seconds)
                attempt.report = report
                attempt.counterexamples = _counterexamples(report)
                attempt.violated_contract_ids = sorted({c.contract_id for c in attempt.counterexamples if c.contract_id})
                attempt.status = "passed" if report.passed else "violation" if attempt.counterexamples else "incomplete"
                emit("orchestrator", "verification_finished", f"version {version.version}: {report.status}")
                if report.passed:
                    return finish("completed")
                if attempt.status == "incomplete":
                    return finish("verification_incomplete")
                if stop_after_verify:
                    return finish("verification_failed")
                state.status = "verification_failed"
                checkpoint("repair")
                stage = "repair"
                continue

            report = attempt.report
            if not report or report.status != "violation" or attempt.version != version.version:
                raise ValueError("Repair requires the saved violation for this specification version")
            if repairs_used(state) >= self.max_repair_attempts:
                return finish("repair_limit_exceeded")
            if stage == "apply":
                proposal = attempt.repair
                if not proposal or not proposal.patch:
                    raise ValueError("Missing saved typed repair proposal")
            else:
                before = len(self.workflow.measured.stats.calls)
                start = time.perf_counter()
                emit("verifier", "started", f"diagnose version {version.version}")
                try:
                    proposal = self.verifier.propose(confirmed, spec, report,
                                                     repair_number=version.version + 1,
                                                     **({"clarification": clarification} if clarification else {}))
                except (RepairRejected, ProviderError, ValidationError) as error:
                    code = ("repair_rejected" if isinstance(error, RepairRejected) else
                            error.code if isinstance(error, ProviderError) else "invalid_repair_proposal")
                    issue = AgentError(agent="verifier", code=code, message=str(error),
                                       details=validation_details(error) if isinstance(error, ValidationError) else [])
                    state.errors = attempt.errors = [issue]
                    if isinstance(error, RepairRejected):
                        attempt.status = "repair_refused"
                    return finish("repair_refused" if isinstance(error, RepairRejected) else "failed")
                finally:
                    state.metrics.append(_provider_metric(self.workflow, "verifier", before, start))
                attempt.repair = proposal
                emit("verifier", "proposal_received", proposal.based_on_check_id)
                if proposal.clarifications:
                    return finish("needs_clarification")
                checkpoint("apply")
                stage = "apply"
                continue
            try:
                emit("developer", "repair_started", proposal.based_on_check_id)
                repaired = self.developer.repair(spec, confirmed, report, proposal, version.version + 1)
            except RepairRejected as error:
                issue = AgentError(agent="developer", code="repair_rejected", message=str(error))
                state.errors = attempt.errors = [issue]
                attempt.status = "repair_refused"
                return finish("repair_refused")
            state.versions.append(PipelineVersion(version=version.version + 1,
                                                  reason=f"typed repair from {proposal.based_on_check_id}",
                                                  specification=repaired))
            emit("orchestrator", "repair_applied", f"created version {version.version + 1}")
            stage = "compile"
            refreshed = False
            clarification = None

    def _result(self, status, request_id, requirements, trace, metrics, errors,
                attempts, architecture=None, versions=None):
        return OrchestrationResult(
            status=status, request_id=request_id, requirements=requirements,
            architecture=architecture, versions=versions or [], attempts=attempts,
            errors=errors, trace=trace, metrics=metrics,
            provider_stats=self.workflow.measured.snapshot(),
            failure_kind=_failure_kind(errors) if status == "failed" else None,
            repair_outcome=_repair_outcome(status, versions or [], attempts),
        )


def can_retry_binding(state: OrchestrationResult) -> bool:
    review = state.contract_review
    return bool(state.status == "verification_incomplete" and state.requirements and state.versions
                and review and review.binding_error and not review.gaps
                and review.decision and review.decision.accept)


def repairs_used(state):
    return max(0, len(state.versions) - 1) + sum(max(0, len(b.versions) - 1) for b in state.prior_branches)


def evidence_fingerprint(spec, directory, *, snapshot=None):
    """Identify the full typed specification and its bounded CSV inputs."""
    digest = hashlib.sha256(json.dumps({"specification": spec.model_dump(mode="json"),
                                       "verifier_revision": VerificationEngine.revision}, sort_keys=True,
                                       separators=(",", ":")).encode())
    directory = Path(directory).resolve()
    for source in spec.sources:
        if source.kind != "csv" or not source.file:
            return None
        path = (directory / source.file).resolve()
        if path.parent != directory:
            return None
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_SOURCE_BYTES + 1)
        except OSError:
            return None
        if len(data) > MAX_SOURCE_BYTES:
            return None
        digest.update(hashlib.sha256(data).digest())
        if snapshot is not None:
            (snapshot / Path(source.file).name).write_bytes(data)
    return digest.hexdigest()


def run_pause(state: OrchestrationResult) -> RunPause | None:
    """Use the same derivation for new checkpoints and older stored runs."""
    if not state.requirements:
        return None
    attempt = state.attempts[-1] if state.attempts else None
    if state.status == "verification_incomplete" and state.contract_review and state.contract_review.gaps:
        role, stage, expected = "analyst", "analysis", "revised_task"
        questions = [Clarification(id="contract_rules", question="Уточните правила независимой проверки.",
                                   reason=" ".join(state.contract_review.gaps))]
    elif state.status == "needs_clarification":
        if attempt and attempt.repair and attempt.repair.clarifications:
            role, stage, questions = "verifier", "repair", attempt.repair.clarifications
        elif attempt and attempt.developer.clarifications:
            role, stage, questions = "developer", "compile", attempt.developer.clarifications
        else:
            role, stage, questions = "analyst", "analysis", state.requirements.clarifications
        expected = "question_answers"
    else:
        commands = {
            "awaiting_confirmation": ("architect", "design", "contract_decision",
                                      "Подтвердить требования и решить, применять ли контракт?"),
            "ready_for_verification": ("orchestrator", "verify", "verify", "Запустить независимую проверку?"),
            "verification_failed": ("verifier", "repair", "repair", "Передать нарушение на исправление?"),
        }
        if state.status not in commands:
            return None
        role, stage, expected, prompt = commands[state.status]
        questions = [Clarification(id=expected, question=prompt, reason="Ожидается решение пользователя.")]
    if not questions:
        return None
    revision = (state.contract_review.revision if state.contract_review else prepare_review(state.requirements).revision)
    version = state.versions[-1].version if state.versions else None
    key = [state.request_id, revision, version, role, len(state.exchanges), len(state.trace),
           [q.model_dump() for q in questions]]
    token = hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return RunPause(id=token, role=role, return_stage=stage, questions=questions,
                              requirements_revision=revision, specification_version=version,
                              expected_answer=expected)


def validate_reply(state: OrchestrationResult, reply: ClarificationReply | None) -> RunPause:
    pause = state.pause or run_pause(state)
    if state.status not in {"needs_clarification", "verification_incomplete"} or not pause or not reply or reply.pause_id != pause.id:
        raise ValueError("Уточнение относится к другой паузе запуска.")
    if reply.revised_task is not None:
        if not reply.revised_task.strip() or reply.answers:
            raise ValueError("Укажите полное обновлённое задание отдельно от технических ответов.")
    elif ((pause.expected_answer != "question_answers" and pause.role != "analyst")
          or set(reply.answers) != {q.id for q in pause.questions}
          or any(not answer.strip() for answer in reply.answers.values())):
        raise ValueError("Требуется ответ на каждый вопрос текущей паузы.")
    return pause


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
