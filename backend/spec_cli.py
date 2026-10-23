"""Validate a PipelineSpec JSON file without executing its pipeline."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pydantic import ValidationError

from .models import PipelineSpec


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a PipeVerify PipelineSpec JSON file")
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        spec = PipelineSpec.from_json(args.path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValidationError) as error:
        print(json.dumps({"valid": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps({
        "valid": True,
        "format_version": spec.format_version,
        "pipeline_id": spec.id,
        "operations": len(spec.operations),
        "contracts": len(spec.contracts),
        "target": spec.target.operation_id,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
