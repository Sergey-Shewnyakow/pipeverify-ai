"""Local experiment: confirmed revenue contract on a real agent-designed DAG."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agents.developer import PipelineDeveloper
from agents.models import ConfirmedRequirements, OrchestrationResult
from agents.provider import MeteredProvider, ProviderConfig, provider_from_config
from agents.verifier import VerificationAgent
from backend.demo import demo_pipeline
from backend.models import Derive, PipelineSpec
from backend.verification_engine import VerificationEngine
from webapi.storage import Store


def _checks(report) -> list[dict]:
    return [{"id": item.id, "status": item.status,
             "contract_id": item.contract_id, "task_ids": item.task_ids}
            for item in report.checks]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    parser.add_argument("--spec-file", type=Path, default=Path("runs/economy_architect.json"))
    parser.add_argument("--output", type=Path, default=Path("runs/economy_full_cycle.json"))
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--skip-developer", action="store_true",
                        help="reuse the already tested deterministic compile")
    args = parser.parse_args()
    store = Store(Path("local_data"))
    run = store.get_run(args.run_id)
    if run is None or not run["result_json"] or not any(
        item["event"] == "requirements_confirmed" for item in store.list_activity(args.run_id)
    ):
        parser.error("confirmed requirements are required")
    previous = OrchestrationResult.model_validate_json(run["result_json"])
    confirmed = ConfirmedRequirements(specification=previous.requirements, confirmed_by="user")
    raw = json.loads(args.spec_file.read_text(encoding="utf-8"))
    spec = PipelineSpec.model_validate(raw["pipeline"])
    calculation = [item for item in spec.operations if isinstance(item, Derive)
                   and item.multiply == ("quantity", "unit_price")]
    numeric = [item.name for item in spec.target.output_schema.columns
               if item.type in {"integer", "decimal"} and item.name != "customer_id"]
    if len(calculation) != 1 or len(numeric) != 1:
        parser.error("generated calculation or revenue column is ambiguous")
    trusted = next(item for item in demo_pipeline().contracts if item.id == "paid_revenue")
    trusted = trusted.model_copy(update={
        "target": spec.target.operation_id,
        "related_nodes": [item.id for item in spec.sources] + [item.id for item in spec.operations],
        "requirement_ids": [item.id for item in confirmed.specification.requirements],
        "relation": trusted.relation.model_copy(update={
            "line_amount_column": calculation[0].name,
            "result_revenue_column": numeric[0],
        }),
        "provenance": trusted.provenance.model_copy(update={
            "evidence": confirmed.specification.original_text,
        }),
    })
    document = spec.model_dump(mode="python")
    document["contracts"] = [trusted]
    checked = PipelineSpec.model_validate(document)
    engine = VerificationEngine()
    initial = engine.verify(checked, store.project_dir(run["project_id"]))
    output = {"initial_status": initial.status, "initial_checks": _checks(initial),
              "initial_result": initial.result,
              "confirmed_contract": trusted.model_dump(mode="json")}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
    if args.repair:
        config = ProviderConfig.from_env()
        measured = MeteredProvider(provider_from_config(config), config)
        try:
            developer = PipelineDeveloper(None if args.skip_developer else measured).compile(checked)
            output["developer_status"] = developer.status
            if developer.status != "compiled":
                raise ValueError("developer requested clarification or failed")
            proposal = VerificationAgent(measured).propose(confirmed, checked, initial)
            output["proposal"] = proposal.model_dump(mode="json")
            repaired = PipelineDeveloper().repair(checked, confirmed, initial, proposal, 1)
            final = engine.verify(repaired, store.project_dir(run["project_id"]))
            output.update(final_status=final.status, final_checks=_checks(final),
                          final_result=final.result, repaired_spec=repaired.model_dump(mode="json"),
                          sql=PipelineDeveloper().compile(repaired).sql)
        except Exception as error:
            output["error"] = {"type": type(error).__name__, "message": str(error)[:300]}
        output["provider_stats"] = measured.stats.model_dump(mode="json")
        args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
    print(json.dumps({key: output.get(key) for key in
                      ("initial_status", "developer_status", "final_status", "final_result",
                       "error", "provider_stats")}, ensure_ascii=False, default=str))
    return 0 if (output.get("final_status") == "passed" if args.repair else
                 output["initial_status"] == "violation") else 1


if __name__ == "__main__":
    raise SystemExit(main())
