"""Dry-run the seeded verifier project with a scripted typed repair, no LLM call."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agents.models import ConfirmedRequirements, OrchestrationResult
from agents.provider import ProviderConfig, ScriptedMockProvider
from agents.repair_cycle import BoundedRepairCycle
from backend.models import Join
from webapi.storage import Store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id")
    parser.add_argument("--root", type=Path, default=Path("local_data"))
    args = parser.parse_args()
    store = Store(args.root)
    row = store.get_run(args.run_id)
    if row is None or not row["result_json"]:
        parser.error("run is missing")
    previous = OrchestrationResult.model_validate_json(row["result_json"])
    if previous.status != "verification_failed" or previous.requirements is None:
        parser.error("run must have a confirmed verification failure")
    spec = previous.versions[0].specification
    join = next((item for item in spec.operations if isinstance(item, Join)), None)
    paid_rule = next((item for item in previous.requirements.requirements
                      if "status = 'paid'" in item.text), None)
    if join is None or paid_rule is None:
        parser.error("supported revenue join and paid requirement are required")
    proposal = {
        "based_on_check_id": "paid_revenue:paid_filter",
        "requirement_ids": [paid_rule.id],
        "explanation": "Apply the confirmed paid filter before the join.",
        "patch": {"kind": "insert_filter", "join_id": join.id,
                  "column": "status", "equals": "paid",
                  "requirement_id": paid_rule.id},
    }
    config = ProviderConfig(
        provider="openai_compatible", model="scripted-dry-run",
        endpoint="http://127.0.0.1:11434/v1/chat/completions", api_key="local-test",
    )
    result = BoundedRepairCycle(
        ScriptedMockProvider({"verifier": [json.dumps(proposal)]}), config,
        max_repair_attempts=1, assess_initial_with_model=False,
    ).run(spec, ConfirmedRequirements(specification=previous.requirements,
                                      confirmed_by="user"),
          store.project_dir(row["project_id"]), request_id=row["id"])
    print(json.dumps({
        "initial": previous.attempts[0].report.status,
        "dry_run_status": result.status,
        "final_report": result.attempts[-1].report.status,
        "scripted_model_calls": [item.agent for item in result.provider_stats.calls],
    }))
    return 0 if result.status == "completed" and result.attempts[-1].report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
