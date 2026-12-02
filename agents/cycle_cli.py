"""Run the bounded end-to-end demonstration cycle without an API key by default."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from backend.demo import demo_pipeline

from .orchestrator import PipelineOrchestrator
from .models import ClarificationReply, ContractDecision, OrchestrationResult, ProviderStats
from .provider import DemoMockProvider, ProviderConfig


def _save_output(path, result):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(result.model_dump_json(indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the PipeVerify AI agent cycle")
    parser.add_argument("--resume", action="store_true", help="continue an interrupted command for this output")
    parser.add_argument("--confirm", action="store_true",
                        help="confirm the fixed demonstration requirements")
    parser.add_argument("--contract-revision", help="approve the displayed contract revision from the pending output file")
    parser.add_argument("--clarification-reply", type=Path,
                        help="resume the saved pause with a JSON reply containing its pause_id")
    parser.add_argument("--max-repair-attempts", type=int, choices=range(4), default=None,
                        help="maximum deterministic repair cycles (default: 3)")
    parser.add_argument("--data-dir", type=Path, default=Path("examples"))
    parser.add_argument("--output", type=Path, default=Path("runs/revenue_demo.json"),
                        help="save complete specifications, SQL and reports as JSON")
    parser.add_argument("--inject-fault", choices=["missing_filter", "wrong_join"],
                        help="inject a fixed mock-only fault to demonstrate Agent 4 repair")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # OS-backed SQLite locks release on process exit. The separate journal commits each stage.
    prefix = str(args.output)
    with closing(sqlite3.connect(prefix + ".lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            parser.error("another CLI command owns this output")
        with closing(sqlite3.connect(prefix + ".checkpoint.sqlite3")) as journal:
            result = _execute(args, parser, journal)
    checks = result.attempts[-1].report.checks if result.attempts and result.attempts[-1].report else []
    print(json.dumps({
        "status": result.status,
        "attempts": len(result.attempts),
        "versions": len(result.versions),
        "result": result.attempts[-1].report.result
        if result.attempts and result.attempts[-1].report else None,
        "passed_checks": sum(check.status == "passed" for check in checks),
        "failed_checks": sum(check.status == "violation" for check in checks),
        "artifact": str(args.output),
        "pause": result.pause.model_dump(mode="json") if result.pause else None,
        "contract_review": result.contract_review.model_dump(mode="json") if result.contract_review else None,
    }, ensure_ascii=False, indent=2, default=str))
    return 0 if result.status in {"awaiting_confirmation", "needs_clarification", "completed"} else 1


def _execute(args, parser, journal):
    journal.execute("CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, record TEXT NOT NULL)")
    row = journal.execute("SELECT record FROM checkpoint WHERE id=1").fetchone()
    saved = json.loads(row[0]) if row else None
    config = ProviderConfig.from_env()
    if args.resume:
        if not saved or not saved["stage"] or args.confirm or args.clarification_reply or args.contract_revision:
            parser.error("--resume needs an interrupted command for this --output")
        record = saved
    else:
        if saved and saved["stage"]:
            parser.error("use --resume to continue the interrupted command")
        if args.inject_fault and config.provider != "mock":
            parser.error("--inject-fault requires mock mode")
        previous = None
        if args.output.is_file() and (args.confirm or args.clarification_reply):
            previous = OrchestrationResult.model_validate_json(args.output.read_bytes())
        if args.contract_revision and (not args.confirm or not previous or not previous.contract_review or
                previous.contract_review.revision != args.contract_revision or previous.contract_review.gaps):
            parser.error("contract revision does not match a confirmable proposal")
        if args.confirm and previous and previous.status != "awaiting_confirmation":
            parser.error("the saved run is not awaiting confirmation")
        reply = None
        if args.clarification_reply:
            if args.confirm or not previous:
                parser.error("clarification requires a saved pause and a separate confirmation step")
            reply = ClarificationReply.model_validate_json(args.clarification_reply.read_bytes())
            from .orchestrator import validate_reply
            validate_reply(previous, reply)
        record = dict(stage="clarify" if reply else "run", state=previous.model_dump(mode="json") if previous else None,
                      confirm=args.confirm, revision=args.contract_revision, reply=reply.model_dump() if reply else None,
                      directory=str(args.data_dir.resolve()), fault=args.inject_fault, repairs=3 if args.max_repair_attempts is None else args.max_repair_attempts,
                      limits=config.budget_settings(), provider=config.provider, model=config.model,
                      usage=previous.provider_stats.model_dump(mode="json") if previous else {})
        if previous and saved:
            for key in ("limits", "repairs", "provider", "model"):
                record[key] = saved[key]
            if args.max_repair_attempts is not None:
                record["repairs"] = min(record["repairs"], args.max_repair_attempts)
            record["fault"] = args.inject_fault or saved["fault"]
    if (config.provider, config.model) != (record["provider"], record["model"]):
        parser.error("restore the original provider and model for this run")
    config = ProviderConfig.model_validate(config.model_dump() | record["limits"])

    def persist():
        with journal:
            journal.execute("INSERT OR REPLACE INTO checkpoint VALUES (1,?)", (json.dumps(record),))

    def checkpoint(state, stage):
        record.update(stage=stage, state=state.model_dump(mode="json"), usage=state.provider_stats.model_dump(mode="json"))
        persist()

    def usage(stats):
        record["usage"] = stats.model_dump(mode="json")
        persist()

    if record["stage"] == "publish":
        result = OrchestrationResult.model_validate(record["state"])
    else:
        persist()
        runner = PipelineOrchestrator(config=config, provider=DemoMockProvider(demo_fault=record["fault"])
                                      if config.provider == "mock" else None,
                                      max_repair_attempts=record["repairs"], on_checkpoint=checkpoint,
                                      on_call_finished=lambda _: usage(meter.stats))
        meter = runner.workflow.measured
        meter.reserve_call = usage
        meter.restore(ProviderStats.model_validate(record["usage"]))
        previous = OrchestrationResult.model_validate(record["state"]) if record["state"] else None
        if previous:
            previous.provider_stats = meter.stats.model_copy(deep=True)
        directory = Path(record["directory"])
        if record["stage"] == "clarify":
            result = runner.resume(previous, directory, action="clarify", reply=ClarificationReply.model_validate(record["reply"]))
        elif record["stage"] == "run":
            req = previous.requirements if previous else None
            decision = ContractDecision(revision=record["revision"], accept=True) if record["revision"] else None
            result = runner.run(previous.request_id if previous else "revenue_demo",
                                req.original_text if req else DemoMockProvider.DEMO_TEXT,
                                req.sources if req else demo_pipeline().sources, directory,
                                confirm_requirements=record["confirm"], previous_result=previous, contract_decision=decision)
        else:
            result = runner.continue_checkpoint(previous, directory, record["stage"])
        checkpoint(result, "publish")
    _save_output(args.output, result)
    record.update(stage=None, state=None, reply=None, usage=result.provider_stats.model_dump(mode="json"))
    persist()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
