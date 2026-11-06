"""Prepare a real-LLM verifier replay from an already user-confirmed run.

No model is called here. Source CSVs are copied, and the deterministic verifier
must reproduce a confirmed cross-stage violation before the run is exposed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from shutil import copyfile

from agents.developer import PipelineDeveloper
from agents.models import (
    Counterexample, CycleAttempt, OrchestrationResult, PipelineVersion,
    ProviderStats, TraceEvent,
)
from backend.models import CrossStageContract, Requirement, Source
from backend.verification_engine import VerificationEngine
from webapi.storage import Store


def seed(source_run_id: str, *, root: Path, name: str) -> tuple[str, str]:
    store = Store(root)
    original = store.get_run(source_run_id)
    if original is None or not original["result_json"] or original["mode"] != "llm":
        raise ValueError("source run must be a completed real-model planning attempt")
    if not any(item["event"] == "requirements_confirmed"
               for item in store.list_activity(source_run_id)):
        raise ValueError("source requirements were not confirmed by the user")
    history = OrchestrationResult.model_validate_json(original["result_json"])
    if history.requirements is None or not history.versions:
        raise ValueError("source run has no confirmed requirements or PipelineSpec")
    spec = history.versions[0].specification
    expected = [Requirement(id=item.id, text=item.text)
                for item in history.requirements.requirements]
    if spec.requirements != expected or spec.sources != history.requirements.sources:
        raise ValueError("source specification differs from confirmed requirements")
    confirmed_contracts = {item.id for item in spec.contracts
                           if isinstance(item, CrossStageContract)
                           and item.provenance.confirmed}
    if not confirmed_contracts:
        raise ValueError("source specification has no confirmed cross-stage contract")
    original_dir = store.project_dir(original["project_id"])
    original_report = VerificationEngine().verify(spec, original_dir)
    if not any(item.status == "violation" and item.contract_id in confirmed_contracts
               for item in original_report.checks):
        raise ValueError("source fault is not reproducible")
    source_items = store.list_sources(original["project_id"])
    if {item.id: item for item in spec.sources} != {
        item["id"]: Source.model_validate(item["source"]) for item in source_items
    }:
        raise ValueError("stored CSV metadata differs from the specification")

    project = store.create_project(name)
    project_dir = store.project_dir(project["id"])
    for item in source_items:
        copyfile(original_dir / item["file"], project_dir / item["file"])
        store.add_source(project["id"], Source.model_validate(item["source"]),
                         item["row_count"], bool(item["is_demo"]))
    report = VerificationEngine().verify(spec, project_dir)
    violations = [item for item in report.checks if item.status == "violation"
                  and item.contract_id in confirmed_contracts]
    if not violations:
        raise ValueError("copied data did not reproduce the confirmed violation")
    compiled = PipelineDeveloper().compile(spec, assess_with_model=False)
    if compiled.status != "compiled":
        raise ValueError("source PipelineSpec no longer compiles")

    run = store.create_run(project["id"], original["task_text"],
                           json.loads(original["source_ids_json"]),
                           "llm", "misplaced_paid_filter", 1)
    trace = [
        TraceEvent(sequence=1, agent="orchestrator", event="diagnostic_replay_prepared",
                   detail=f"Imported user-confirmed PipelineSpec from {source_run_id}"),
        TraceEvent(sequence=2, agent="orchestrator", event="verification_finished",
                   detail=f"version 0: {report.status}"),
    ]
    attempt = CycleAttempt(
        attempt=0, version=0, developer=compiled, report=report, status="violation",
        violated_contract_ids=sorted({item.contract_id for item in violations
                                      if item.contract_id}),
        counterexamples=[Counterexample(
            check_id=item.id, contract_id=item.contract_id, task_ids=item.task_ids,
            message=item.detail, expected=item.expected, observed=item.observed,
        ) for item in violations],
    )
    result = OrchestrationResult(
        status="verification_failed", request_id=run["id"],
        requirements=history.requirements,
        versions=[PipelineVersion(version=0,
                                  reason=f"Controlled replay of confirmed run {source_run_id}",
                                  specification=spec)],
        attempts=[attempt], trace=trace, provider_stats=ProviderStats(),
    )
    store.update_run(run["id"], status="verification_failed", phase="finished",
                     trace_json=json.dumps([item.model_dump(mode="json") for item in trace]),
                     result_json=result.model_dump_json())
    for item in trace:
        store.append_activity(run["id"], item.agent, item.event, item.detail,
                              occurred_at=item.occurred_at.isoformat())
    return project["id"], run["id"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run", required=True)
    parser.add_argument("--root", type=Path, default=Path("local_data"))
    parser.add_argument("--name", default="Verification Agent — управляемая ошибка")
    args = parser.parse_args()
    project_id, run_id = seed(args.source_run, root=args.root, name=args.name)
    print(f"project_id={project_id}")
    print(f"run_id={run_id}")
    print(f"http://127.0.0.1:5173/projects/{project_id}/builder?run={run_id}")


if __name__ == "__main__":
    main()
