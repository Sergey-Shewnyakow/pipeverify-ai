"""Schema-only demonstration of analyst, confirmation, and architect."""

from __future__ import annotations

import argparse
import json

from backend.demo import demo_pipeline

from .models import ConfirmedRequirements
from .provider import DemoMockProvider, ProviderConfig
from .workflow import AgentWorkflow


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the two-agent PipeVerify AI demonstration")
    parser.add_argument("--confirm", action="store_true",
                        help="confirm the displayed requirements and run the architect")
    args = parser.parse_args()
    config = ProviderConfig.from_env()
    workflow = AgentWorkflow(config)
    sources = demo_pipeline().sources
    analysis = workflow.analyze("revenue_demo", DemoMockProvider.DEMO_TEXT, sources)
    if not args.confirm or analysis.status != "awaiting_confirmation":
        print(analysis.model_dump_json(indent=2))
        return 0 if analysis.status != "failed" else 1
    confirmed = ConfirmedRequirements(specification=analysis.requirements, confirmed_by="user")
    result = workflow.design(confirmed, previous=analysis)
    print(result.model_dump_json(indent=2))
    return 0 if result.status == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
