"""LangGraph route, explicit human confirmation, errors, and trace."""

from __future__ import annotations

from typing import Callable, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from backend.models import Source

from .models import (
    AgentError, AgentRun, ArchitectureProposal, ConfirmedRequirements, ContractReview,
    ProviderCall, RequirementsSpec, TraceEvent, AnalystAnswer,
)
from .provider import (
    LLMProvider, MeteredProvider, ProviderConfig, ProviderError, provider_from_config,
)
from .roles import PipelineArchitect, RequirementsAnalyst, analyst_error


class FlowState(TypedDict, total=False):
    phase: Literal["analysis", "design"]
    request_id: str
    text: str
    sources: list[dict]
    clarification_answers: list[dict]
    confirmed: dict
    contract_review: dict | None
    requirements: dict
    proposal: dict
    status: str
    errors: list[dict]
    trace: list[dict]


def _event(state: FlowState, agent: str, event: str, detail: str) -> list[dict]:
    trace = list(state.get("trace", []))
    trace.append(TraceEvent(sequence=len(trace) + 1, agent=agent,
                            event=event, detail=detail).model_dump(mode="json"))
    return trace


class AgentWorkflow:
    def __init__(self, config: ProviderConfig | None = None,
                 provider: LLMProvider | None = None, *, max_repair_attempts: int = 1,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        self.config = config or ProviderConfig.from_env()
        self.measured = MeteredProvider(
            provider or provider_from_config(self.config), self.config,
            on_call_started=on_call_started, on_call_finished=on_call_finished,
        )
        self.analyst = RequirementsAnalyst(self.measured)
        self.architect = PipelineArchitect(self.measured, max_repair_attempts)
        builder = StateGraph(FlowState)
        builder.add_node("route", lambda state: {})
        builder.add_node("analyst", self._analyze_node)
        builder.add_node("architect", self._architect_node)
        builder.add_edge(START, "route")
        builder.add_conditional_edges("route", lambda state: state["phase"],
                                      {"analysis": "analyst", "design": "architect"})
        builder.add_edge("analyst", END)
        builder.add_edge("architect", END)
        self.graph = builder.compile()

    def _analyze_node(self, state: FlowState) -> dict:
        trace = _event(state, "analyst", "started", "requirements extraction requested")
        calls_before = len(self.measured.stats.calls)
        try:
            sources = [Source.model_validate(item) for item in state["sources"]]
            requirements = self.analyst.analyze(state["request_id"], state["text"], sources,
                clarification_answers=state.get("clarification_answers"))
        except ProviderError as error:
            issue = AgentError(agent="analyst", code=error.code, message=str(error))
        except ValidationError as error:
            issue = analyst_error(error)
        else:
            if len(self.measured.stats.calls) - calls_before > 1:
                trace.append(TraceEvent(sequence=len(trace) + 1, agent="analyst",
                                        event="validation_retry",
                                        detail="invalid structured response corrected on retry"
                                        ).model_dump(mode="json"))
            status = "needs_clarification" if requirements.clarifications else "awaiting_confirmation"
            trace.append(TraceEvent(sequence=len(trace) + 1, agent="analyst", event="completed",
                                    detail=status).model_dump(mode="json"))
            return {"requirements": requirements.model_dump(mode="json"),
                    "status": status, "trace": trace, "errors": []}
        if len(self.measured.stats.calls) - calls_before > 1:
            trace.append(TraceEvent(sequence=len(trace) + 1, agent="analyst",
                                    event="validation_retry", detail="invalid structured response persisted"
                                    ).model_dump(mode="json"))
        trace.append(TraceEvent(sequence=len(trace) + 1, agent="analyst", event="failed",
                                detail=issue.code).model_dump(mode="json"))
        return {"status": "failed", "errors": [issue.model_dump(mode="json")], "trace": trace}

    def _architect_node(self, state: FlowState) -> dict:
        trace = _event(state, "architect", "started", "pipeline design requested")
        try:
            confirmed = ConfirmedRequirements.model_validate(state["confirmed"])
            review = ContractReview.model_validate(state["contract_review"]) if state.get("contract_review") else None
            proposal, issues = self.architect.design(confirmed, review=review)
        except ProviderError as error:
            issues = [AgentError(agent="architect", code=error.code, message=str(error))]
            proposal = None
        except ValidationError:
            issues = [AgentError(agent="workflow", code="invalid_confirmation",
                                 message="requirements confirmation invalid")]
            proposal = None
        for issue in issues:
            trace.append(TraceEvent(sequence=len(trace) + 1, agent="architect",
                                    event="validation_error", detail=issue.code).model_dump(mode="json"))
        status = "ready" if proposal is not None else "failed"
        trace.append(TraceEvent(sequence=len(trace) + 1, agent="architect", event="completed"
                                if proposal is not None else "failed", detail=status).model_dump(mode="json"))
        return {"proposal": proposal.model_dump(mode="json") if proposal else None,
                "status": status,
                "errors": [issue.model_dump(mode="json") for issue in issues],
                "trace": trace}

    def analyze(self, request_id: str, text: str,
                sources: list[Source], *, clarification_answers: list[AnalystAnswer] | None = None) -> AgentRun:
        # Source is a strict schema-only type; table records are not an accepted field.
        try:
            checked = [Source.model_validate(item) for item in sources]
        except ValidationError:
            return AgentRun(status="failed",
                            errors=[AgentError(agent="workflow", code="invalid_metadata",
                                               message="source metadata must contain schemas only")],
                            provider_stats=self.measured.stats.model_copy(deep=True))
        final = self.graph.invoke({
            "phase": "analysis", "request_id": request_id, "text": text,
            "sources": [source.model_dump(mode="json") for source in checked],
            "clarification_answers": [AnalystAnswer.model_validate(item).model_dump(mode="json")
                                      for item in (clarification_answers or [])],
            "trace": [], "errors": [],
        })
        return AgentRun(
            status=final["status"],
            requirements=RequirementsSpec.model_validate(final["requirements"])
            if final.get("requirements") else None,
            errors=[AgentError.model_validate(item) for item in final.get("errors", [])],
            trace=[TraceEvent.model_validate(item) for item in final.get("trace", [])],
            provider_stats=self.measured.stats.model_copy(deep=True),
        )

    def design(self, confirmed: ConfirmedRequirements,
               previous: AgentRun | None = None, *, review: ContractReview | None = None) -> AgentRun:
        if previous is not None and (previous.status != "awaiting_confirmation"
                                     or previous.requirements != confirmed.specification):
            return AgentRun(status="failed", requirements=previous.requirements,
                            errors=[AgentError(agent="workflow", code="confirmation_mismatch",
                                               message="confirmation does not match pending requirements")],
                            trace=previous.trace,
                            provider_stats=self.measured.stats.model_copy(deep=True))
        final = self.graph.invoke({
            "phase": "design", "confirmed": confirmed.model_dump(mode="json"),
            "contract_review": review.model_dump(mode="json") if review else None,
            "trace": [item.model_dump(mode="json") for item in previous.trace] if previous else [],
            "errors": [],
        })
        return AgentRun(
            status=final["status"], requirements=confirmed.specification,
            proposal=ArchitectureProposal.model_validate(final["proposal"])
            if final.get("proposal") else None,
            errors=[AgentError.model_validate(item) for item in final.get("errors", [])],
            trace=[TraceEvent.model_validate(item) for item in final.get("trace", [])],
            provider_stats=self.measured.stats.model_copy(deep=True),
        )
