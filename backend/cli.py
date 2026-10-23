"""Local command-line entry point for the reproducible demonstration."""

from __future__ import annotations

import argparse
from pathlib import Path

from .demo import demo_pipeline
from .run import run_pipeline
from .stock_demo import stock_pipeline


REFERENCE_DATA = Path(__file__).resolve().parents[1] / "examples"
STOCK_DATA = REFERENCE_DATA / "stock"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the PipeVerify AI stage 1 demonstration")
    parser.add_argument("--scenario", choices=("revenue", "stock"), default="revenue")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args()
    # The exact three joined rows are confirmed for the bundled fixture only.
    data_dir = args.data_dir or (STOCK_DATA if args.scenario == "stock" else REFERENCE_DATA)
    pipeline = (stock_pipeline() if args.scenario == "stock" else demo_pipeline(
        include_reference_row_count_contract=data_dir.resolve() == REFERENCE_DATA.resolve(),
    ))
    report = run_pipeline(pipeline, data_dir, args.timeout)
    print(report.model_dump_json(indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
