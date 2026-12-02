"""Explicit local-model repair acceptance for a copy of a completed browser run."""
import json
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.models import ClarificationReply, ConfirmedRequirements, OrchestrationResult
from agents.orchestrator import PipelineOrchestrator
from agents.provider import ProviderConfig
from backend.models import PipelineSpec


def main():
    command = json.loads(Path(sys.argv[1]).read_text(encoding="utf8"))
    source = json.loads(Path(command["source"]).read_text(encoding="utf8"))
    config = ProviderConfig.from_env()
    if config.provider != "openai_compatible" or not config.endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("this acceptance requires an explicitly configured local model")
    runner = PipelineOrchestrator(config=config, max_repair_attempts=1)
    if command["action"] == "controlled_repair_resume":
        previous = OrchestrationResult.model_validate(source["orchestration"])
        data_dir = Path(source["data_dir"])
        result = runner.resume(previous, data_dir, action="clarify", reply=ClarificationReply(
            pause_id=previous.pause.id, answers=command["answers"]))
        output = source | {"orchestration": result.model_dump(mode="json")}
    else:
        original = OrchestrationResult.model_validate(source["detail"])
        if original.status != "completed":
            raise ValueError("source browser run must have passed independent verification")
        spec = original.versions[-1].specification
        document = spec.model_dump(mode="python")
        fault = command.get("fault", "wrong_join")
        if fault == "wrong_threshold":
            operation = next(item for item in document["operations"] if item["kind"] == "compare")
            field, value = "operator", "lt" if operation["operator"] != "lt" else "gt"
        elif fault == "wrong_join":
            operation = next(item for item in document["operations"] if item["kind"] == "join")
            field, value = "right_on", "quantity"
        else:
            raise ValueError("unsupported controlled acceptance fault")
        change = {"operation_id": operation["id"], "field": field, "before": operation[field], "after": value}
        operation[field] = value
        document["dependencies"] = []
        candidate = PipelineSpec.model_validate(document)
        data_dir = Path("local_data/projects") / source["projectId"]
        confirmed = ConfirmedRequirements(specification=original.requirements, confirmed_by="user")
        result = runner.run_confirmed(candidate, confirmed, data_dir,
                                      request_id=f"run_{uuid4().hex}", assess_initial_with_model=False)
        output = {"origin": "controlled_mutation_of_live_model_plan", "source_run": source["runId"],
                  "data_dir": str(data_dir), "mutation": change,
                  "orchestration": result.model_dump(mode="json")}
    Path(sys.argv[2]).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps({"status": result.status, "request_id": result.request_id,
                      "reports": [attempt.report.status for attempt in result.attempts if attempt.report],
                      "questions": result.pause.model_dump(mode="json") if result.pause else None,
                      "stats": result.provider_stats.model_dump(mode="json")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
