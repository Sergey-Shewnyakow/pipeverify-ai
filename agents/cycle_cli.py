"""Run the bounded end-to-end demonstration cycle without an API key by default."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backend.demo import demo_pipeline

from .orchestrator import PipelineOrchestrator
from .provider import DemoMockProvider, ProviderConfig


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the PipeVerify AI agent cycle")
    parser.add_argument("--confirm", action="store_true",
                        help="confirm the fixed demonstration requirements")
    parser.add_argument("--max-repair-attempts", type=int, default=3,
                        help="maximum deterministic repair cycles (default: 3)")
    parser.add_argument("--data-dir", type=Path, default=Path("examples"))
    parser.add_argument("--output", type=Path, default=Path("runs/revenue_demo.json"),
                        help="save complete specifications, SQL and reports as JSON")
    parser.add_argument("--inject-fault", choices=["missing_filter", "wrong_join"],
                        help="inject a fixed mock-only fault to demonstrate Agent 4 repair")
    args = parser.parse_args()
    config = ProviderConfig.from_env()
    if args.inject_fault and config.provider != "mock":
        parser.error("--inject-fault is available only with the deterministic mock provider")
    result = PipelineOrchestrator(
        config=config,
        provider=(DemoMockProvider(demo_fault=args.inject_fault)
                  if config.provider == "mock" else None),
        max_repair_attempts=args.max_repair_attempts,
    ).run("revenue_demo", "Рассчитать сумму выручки по каждому клиенту, используя только "
          "оплаченные заказы. Стоимость позиции определяется как quantity * unit_price.",
          demo_pipeline().sources, args.data_dir,
          confirm_requirements=args.confirm)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(result.model_dump_json(indent=2), encoding="utf-8")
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
    }, ensure_ascii=False, indent=2, default=str))
    return 0 if result.status in {"awaiting_confirmation", "needs_clarification", "completed"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
