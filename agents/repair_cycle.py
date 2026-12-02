"""Run a confirmed PipelineSpec through bounded, evidence-preserving repair."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from backend.models import PipelineSpec
from backend.verification_engine import VerificationEngine

from .models import ConfirmedRequirements, OrchestrationResult, ProviderCall
from .orchestrator import PipelineOrchestrator
from .provider import LLMProvider, ProviderConfig


class BoundedRepairCycle:
    """The model diagnoses; the developer applies allowlisted IR patches; the engine decides."""

    def __init__(self, provider: LLMProvider, config: ProviderConfig,
                 *, max_repair_attempts: int = 3,
                 assess_initial_with_model: bool = True,
                 engine: VerificationEngine | None = None,
                 on_call_started: Callable[[str, str], None] | None = None,
                 on_call_finished: Callable[[ProviderCall], None] | None = None):
        self.orchestrator = PipelineOrchestrator(config, provider, max_repair_attempts=max_repair_attempts,
                                                 verification_engine=engine, on_call_started=on_call_started,
                                                 on_call_finished=on_call_finished)
        self.assess_initial_with_model = assess_initial_with_model

    def run(self, spec: PipelineSpec, confirmed: ConfirmedRequirements,
            data_dir: Path, *, timeout_seconds: float = 10.0,
            request_id: str | None = None) -> OrchestrationResult:
        return self.orchestrator.run_confirmed(spec, confirmed, data_dir, timeout_seconds=timeout_seconds,
                                               request_id=request_id,
                                               assess_initial_with_model=self.assess_initial_with_model)
