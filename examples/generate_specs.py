"""Regenerate the checked-in valid and intentionally invalid JSON fixtures."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from pydantic import ValidationError

from backend.demo import demo_pipeline
from backend.stock_demo import stock_pipeline
from backend.models import PipelineSpec


ROOT = Path(__file__).resolve().parent


def write(document: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    base = demo_pipeline().model_dump(mode="json")
    write(base, ROOT / "paid_revenue.pipeline.json")
    write(stock_pipeline().model_dump(mode="json"), ROOT / "stock" / "stock_balance.pipeline.json")

    variants = {}
    version = deepcopy(base)
    version["format_version"] = "9.9"
    variants["unknown_version"] = version

    cycle = deepcopy(base)
    next(node for node in cycle["operations"] if node["id"] == "paid_orders")["inputs"] = [
        "customer_revenue"
    ]
    cycle["dependencies"] = []
    variants["cycle"] = cycle

    bad_rule = deepcopy(base)
    next(item for item in bad_rule["contracts"] if item["id"] == "paid_revenue")["rule"] = "eval"
    variants["invalid_contract"] = bad_rule

    for name, document in variants.items():
        try:
            PipelineSpec.model_validate(document)
        except ValidationError:
            write(document, ROOT / "invalid" / f"{name}.json")
        else:
            raise AssertionError(f"invalid example was accepted: {name}")


if __name__ == "__main__":
    main()
