"""Run only Architect against already confirmed requirements; no analyst retry."""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from agents.models import ConfirmedRequirements, OrchestrationResult
from agents.provider import MeteredProvider, ProviderConfig, provider_from_config
from agents.roles import PipelineArchitect
from backend.verification_engine import VerificationEngine
from webapi.storage import Store


def _expected(data_dir: Path) -> list[dict]:
    with (data_dir / "orders.csv").open(newline="", encoding="utf-8") as file:
        paid = {row["order_id"]: int(row["customer_id"])
                for row in csv.DictReader(file) if row["status"] == "paid"}
    totals = defaultdict(lambda: Decimal("0"))
    with (data_dir / "order_items.csv").open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            customer = paid.get(row["order_id"])
            if customer is not None:
                totals[customer] += int(row["quantity"]) * Decimal(row["unit_price"])
    return [{"customer_id": key, "revenue": str(value)}
            for key, value in sorted(totals.items())]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    parser.add_argument("--output", type=Path, default=Path("runs/economy_architect.json"))
    args = parser.parse_args()
    store = Store(Path("local_data"))
    run = store.get_run(args.run_id)
    if run is None or not run["result_json"]:
        parser.error("run with confirmed requirements not found")
    previous = OrchestrationResult.model_validate_json(run["result_json"])
    if previous.requirements is None or not any(
        item["event"] == "requirements_confirmed"
        for item in store.list_activity(args.run_id)
    ):
        parser.error("requirements were not confirmed")
    confirmed = ConfirmedRequirements(specification=previous.requirements, confirmed_by="user")
    config = ProviderConfig.from_env()
    measured = MeteredProvider(provider_from_config(config), config)
    proposal, errors = PipelineArchitect(measured, max_repair_attempts=0).design(confirmed)
    result = {"status": "valid" if proposal else "failed",
              "errors": [item.model_dump(mode="json") for item in errors],
              "provider_stats": measured.stats.model_dump(mode="json")}
    if proposal:
        spec = proposal.pipeline
        result["pipeline"] = spec.model_dump(mode="json")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                               encoding="utf-8")
        try:
            report = VerificationEngine().verify(spec, store.project_dir(run["project_id"]))
            expected = _expected(store.project_dir(run["project_id"]))
            schema = spec.target.output_schema
            customer_column = ("customer_id" if "customer_id" in schema.by_name()
                               else schema.grain[0] if len(schema.grain) == 1 else None)
            numeric = [item.name for item in schema.columns
                       if item.type in {"integer", "decimal"} and item.name != customer_column]
            value_column = "revenue" if "revenue" in numeric else (
                numeric[0] if len(numeric) == 1 else None)
            observed = ({int(item[customer_column]): Decimal(str(item[value_column]))
                         for item in report.result}
                        if customer_column and value_column else None)
            wanted = {item["customer_id"]: Decimal(item["revenue"]) for item in expected}
            result.update(execution_status=report.status, result=report.result,
                          independent_expected=expected, customer_column=customer_column,
                          value_column=value_column,
                          oracle_match=report.status == "passed" and observed == wanted)
        except Exception as error:
            result["execution_error"] = {"type": type(error).__name__,
                                         "message": str(error)[:300]}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
    print(json.dumps({key: result.get(key) for key in
                      ("status", "errors", "execution_status", "result", "oracle_match",
                       "provider_stats")}, ensure_ascii=False, default=str))
    return 0 if result.get("oracle_match") else 1


if __name__ == "__main__":
    raise SystemExit(main())
