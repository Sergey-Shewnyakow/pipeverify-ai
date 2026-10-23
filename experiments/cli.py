"""CLI for a reproducible, local verification and repair comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .runner import run_experiment, save_experiment


def main() -> int:
    parser = argparse.ArgumentParser(description="Run deterministic PipeVerify AI baselines")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--replicates", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--include-stock", action="store_true",
                        help="add the independent stock ledger family")
    parser.add_argument("--include-b4", action="store_true",
                        help="run bounded deterministic-policy diagnosis and repair")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.replicates < 1 or args.timeout <= 0:
        parser.error("replicates and timeout must be positive")
    output_dir = (args.output_dir or Path(__file__).resolve().parent / "results"
                  / f"seed_{args.seed}")
    result = run_experiment(args.seed, args.replicates, args.timeout,
                            include_stock=args.include_stock, include_b4=args.include_b4)
    save_experiment(result, output_dir)
    print(json.dumps({
        "seed": args.seed, "cases": len(result["cases"]),
        "scenario_sha256": result["scenario_sha256"],
        "metrics": [row for row in result["metrics"] if row["split"] == "all"],
        "output_dir": str(output_dir),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
