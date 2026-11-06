"""One explicit local LLM diagnostic probe; never used by the production API."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.demo import demo_pipeline
from backend.verification_engine import VerificationEngine

from agents.developer import PipelineDeveloper
from agents.models import ConfirmedRequirements, ExtractedRequirement, RequirementsSpec
from agents.provider import MeteredProvider, ProviderConfig, provider_from_config
from agents.verifier import VerificationAgent


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe real verifier on a controlled missing filter")
    parser.add_argument("--output", type=Path, default=Path("runs/local_verifier_probe.json"))
    parser.add_argument("--with-developer", action="store_true",
                        help="also ask the real developer to assess the deterministic SQL")
    args = parser.parse_args()
    config = ProviderConfig.from_env()
    if config.provider == "mock":
        parser.error("configure a real local or remote LLM provider")
    spec = demo_pipeline(include_paid_filter=False)
    statement = " ".join(item.text for item in spec.requirements)
    confirmed = ConfirmedRequirements(
        specification=RequirementsSpec(
            request_id="local_verifier_probe", original_text=statement,
            sources=spec.sources,
            requirements=[ExtractedRequirement(id=item.id, text=item.text, evidence=item.text)
                          for item in spec.requirements],
            clarifications=[],
        ),
        confirmed_by="user",
    )
    engine = VerificationEngine()
    first = engine.verify(spec, Path("examples"))
    measured = MeteredProvider(provider_from_config(config), config)
    result: dict = {
        "probe": "controlled_missing_filter", "initial_status": first.status,
        "initial_violations": [
            {"check_id": item.id, "contract_id": item.contract_id,
             "task_ids": item.task_ids}
            for item in first.checks if item.status == "violation"
        ],
    }
    if args.with_developer:
        try:
            compiled = PipelineDeveloper(measured).compile(spec)
            result["developer"] = {
                "status": compiled.status, "stage_ids": list(compiled.stage_sql),
                "notes": compiled.implementation_notes,
                "clarifications": compiled.clarifications,
            }
        except Exception as error:
            result["developer_error"] = {
                "type": type(error).__name__, "message": str(error)[:300],
            }
    try:
        proposal = VerificationAgent(measured).propose(confirmed, spec, first)
        result["proposal"] = proposal.model_dump(mode="json")
        repaired = PipelineDeveloper().repair(spec, confirmed, first, proposal, 1)
        final = engine.verify(repaired, Path("examples"))
        result.update(final_status=final.status, final_result=final.result,
                      final_violations=[item.id for item in final.checks
                                        if item.status == "violation"])
    except Exception as error:
        result["error"] = {"type": type(error).__name__, "message": str(error)[:300]}
    result["provider_stats"] = measured.stats.model_dump(mode="json")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
    print(json.dumps({key: result.get(key) for key in
                      ("developer", "developer_error", "initial_status", "final_status",
                       "final_result", "error", "provider_stats")},
                     ensure_ascii=False, default=str))
    return 0 if result.get("final_status") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
