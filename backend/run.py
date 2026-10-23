"""Compatibility entry point for the deterministic verification engine."""

from __future__ import annotations

from pathlib import Path

from .models import PipelineSpec
from .verification import VerificationReport
from .verification_engine import VerificationEngine


def run_pipeline(
    pipeline: PipelineSpec,
    data_dir: Path,
    timeout_seconds: float = 10.0,
) -> VerificationReport:
    return VerificationEngine().verify(pipeline, data_dir, timeout_seconds)
