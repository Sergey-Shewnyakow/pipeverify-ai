from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from backend.compiler import compile_pipeline
from backend.models import (
    Aggregate,
    Column,
    Group,
    Join,
    Pipeline,
    Read,
    Requirement,
    Schema,
    Select,
    Source,
    Target,
)
from backend.run import run_pipeline


def test_select_left_join_count_avg_and_ir_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "left.csv").write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    (tmp_path / "right.csv").write_text("id,score\n1,5\n1,7\n", encoding="utf-8")
    left = Schema(columns=[Column(name="id", type="integer"),
                           Column(name="amount", type="decimal")], grain=["id"])
    right = Schema(columns=[Column(name="id", type="integer"),
                            Column(name="score", type="decimal")])
    joined = Schema(columns=left.columns + [Column(name="score", type="decimal", nullable=True)])
    result = Schema(columns=[Column(name="id", type="integer"),
                             Column(name="row_count", type="integer"),
                             Column(name="avg_score", type="decimal", nullable=True)], grain=["id"])
    pipeline = Pipeline(
        format_version="1.0",
        id="operation_coverage",
        sources=[Source(id="left", file="left.csv", input_schema=left),
                 Source(id="right", file="right.csv", input_schema=right)],
        operations=[
            Read(id="read_left", inputs=["left"], output_schema=left),
            Read(id="read_right", inputs=["right"], output_schema=right),
            Select(id="selected", inputs=["read_left"], output_schema=left,
                   columns=["id", "amount"]),
            Join(id="joined", inputs=["selected", "read_right"], output_schema=joined,
                 how="left", left_on="id", right_on="id"),
            Group(id="summary", inputs=["joined"], output_schema=result, by=["id"],
                  aggregates=[Aggregate(function="count", alias="row_count"),
                              Aggregate(function="avg", column="score", alias="avg_score")]),
        ],
        target=Target(id="summary_output", operation_id="summary", output_schema=result),
        requirements=[Requirement(id="test_case", text="Exercise allowed operations")],
    )
    restored = Pipeline.model_validate_json(pipeline.model_dump_json())
    assert compile_pipeline(restored) == compile_pipeline(pipeline)
    report = run_pipeline(restored, tmp_path)
    assert not report.passed
    assert any(check.id == "execution" and check.status == "passed" for check in report.checks)
    assert any(check.id == "verification_coverage" and check.status == "not_executed"
               for check in report.checks)
    assert sorted(report.result, key=lambda row: row["id"]) == [
        {"id": 1, "row_count": 2, "avg_score": Decimal("6.00")},
        {"id": 2, "row_count": 1, "avg_score": None},
    ]
