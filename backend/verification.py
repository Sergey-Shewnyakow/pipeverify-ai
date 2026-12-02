"""CSV validation and contract checks independent of generated SQL."""

from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import CrossStageContract, LocalContract, Pipeline, RevenueRelation, Source


MAX_SOURCE_BYTES = 1_000_000
MAX_SOURCE_ROWS = 10_000


class InputError(ValueError):
    pass


VerificationStatus = Literal[
    "passed", "violation", "not_applicable", "not_executed", "infrastructure_error"
]


def combined_status(statuses: set[VerificationStatus]) -> VerificationStatus:
    for status in ("violation", "infrastructure_error", "not_executed", "not_applicable"):
        if status in statuses:
            return status
    return "passed" if statuses else "not_executed"


class VerificationCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    status: VerificationStatus
    kind: str
    detail: str
    contract_id: str | None = None
    task_ids: list[str] = Field(default_factory=list)
    requirement_ids: list[str] = Field(default_factory=list)
    expected: Any = None
    observed: Any = None


class VerificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pipeline_id: str
    format_version: str | None = None
    status: VerificationStatus
    result: list[dict[str, Any]]
    checks: list[VerificationCheck]
    sql: str | None = None
    stage_row_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    @classmethod
    def from_checks(cls, *, pipeline_id: str, format_version: str | None,
                    result: list[dict[str, Any]], checks: list[VerificationCheck],
                    sql: str | None = None,
                    stage_row_counts: dict[str, int] | None = None,
                    informational_contracts: set[str] | None = None) -> VerificationReport:
        statuses = {check.status for check in checks
                    if not informational_contracts or check.contract_id not in informational_contracts}
        return cls(pipeline_id=pipeline_id, format_version=format_version,
                   status=combined_status(statuses), result=result, checks=checks, sql=sql,
                   stage_row_counts=stage_row_counts or {})


# Compatibility names for code that imported the earlier stage-1 report types.
Check = VerificationCheck
Report = VerificationReport


def _convert(raw: str, data_type: str, nullable: bool, place: str) -> Any:
    if raw == "":
        if nullable:
            return None
        raise InputError(f"{place}: missing value")
    if data_type == "text":
        return raw
    if data_type == "integer":
        if not re.fullmatch(r"[+-]?[0-9]+", raw):
            raise InputError(f"{place}: expected integer")
        return int(raw)
    if data_type == "date":
        try:
            return date.fromisoformat(raw)
        except ValueError as error:
            raise InputError(f"{place}: expected ISO date") from error
    if data_type == "datetime":
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
        except ValueError as error:
            raise InputError(f"{place}: expected ISO datetime") from error
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise InputError(f"{place}: expected decimal") from error
    if not value.is_finite() or value.as_tuple().exponent < -2:
        raise InputError(f"{place}: expected finite decimal with at most 2 places")
    return value


def read_source(source: Source, data_dir: Path) -> list[dict[str, Any]]:
    if source.kind != "csv" or source.file is None:
        raise InputError(f"{source.id}: an external table connector is required")
    root = data_dir.resolve()
    path = (root / source.file).resolve()
    if path.parent != root:
        raise InputError(f"{source.id}: source path escapes data directory")
    if not path.is_file():
        raise InputError(f"{source.id}: missing file {source.file}")
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise InputError(f"{source.id}: file exceeds {MAX_SOURCE_BYTES} bytes")
    columns = source.input_schema.columns
    expected = [column.name for column in columns]
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        if reader.fieldnames != expected:
            raise InputError(f"{source.id}: expected CSV columns {expected}, got {reader.fieldnames}")
        rows = []
        try:
            for number, raw in enumerate(reader, start=2):
                if len(rows) >= MAX_SOURCE_ROWS:
                    raise InputError(f"{source.id}: row limit exceeded")
                if None in raw or any(value is None for value in raw.values()):
                    raise InputError(f"{source.id}: malformed row {number}")
                rows.append({
                    column.name: _convert(raw[column.name], column.type, column.nullable,
                                          f"{source.id}:{number}:{column.name}")
                    for column in columns
                })
        except csv.Error as error:
            raise InputError(f"{source.id}: CSV parse error: {error}") from error
    return rows


def validate_source_rows(source: Source, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate connector-returned rows against IR without importing a DB driver."""
    if len(rows) > MAX_SOURCE_ROWS:
        raise InputError(f"{source.id}: row limit exceeded")
    expected = {column.name for column in source.input_schema.columns}
    normalized = []
    for row_number, row in enumerate(rows, start=1):
        if set(row) != expected:
            raise InputError(f"{source.id}: row {row_number} has unexpected columns")
        clean = {}
        for column in source.input_schema.columns:
            value = row[column.name]
            if value is None:
                if not column.nullable:
                    raise InputError(f"{source.id}: row {row_number} {column.name} is NULL")
            elif column.type == "integer":
                if type(value) is not int:
                    raise InputError(f"{source.id}: row {row_number} {column.name} is not integer")
            elif column.type == "decimal":
                if not isinstance(value, Decimal) or not value.is_finite():
                    raise InputError(f"{source.id}: row {row_number} {column.name} is not decimal")
            elif column.type == "text":
                if not isinstance(value, str):
                    raise InputError(f"{source.id}: row {row_number} {column.name} is not text")
            elif column.type == "date":
                if type(value) is not date:
                    raise InputError(f"{source.id}: row {row_number} {column.name} is not date")
            elif column.type == "datetime":
                if not isinstance(value, datetime):
                    raise InputError(f"{source.id}: row {row_number} {column.name} is not datetime")
            clean[column.name] = value
        normalized.append(clean)
    return normalized


def local_check(contract: LocalContract, rows: list[dict[str, Any]]) -> VerificationCheck:
    base = dict(kind="local_contract", contract_id=contract.id,
                task_ids=contract.related_nodes,
                requirement_ids=contract.requirement_ids)
    if not contract.provenance.confirmed:
        return VerificationCheck(id=contract.id, status="not_executed",
                                 detail="contract not confirmed", **base)
    if contract.rule == "row_count":
        count = len(rows)
        ok = ((contract.min_rows is None or count >= contract.min_rows)
              and (contract.max_rows is None or count <= contract.max_rows))
        return VerificationCheck(id=contract.id, status="passed" if ok else "violation",
                                 detail="row count within bounds" if ok else "row count outside bounds",
                                 expected={"min": contract.min_rows, "max": contract.max_rows},
                                 observed=count, **base)
    assert contract.column is not None
    if rows and contract.column not in rows[0]:
        return VerificationCheck(id=contract.id, status="violation",
                                 detail="contract column absent", **base)
    values = [row[contract.column] for row in rows]
    if contract.rule == "unique":
        duplicates = [value for value, count in Counter(values).items() if count > 1]
        ok = not duplicates
        observed = {"duplicates": duplicates}
    elif contract.rule == "non_null":
        null_count = sum(value is None for value in values)
        ok = null_count == 0
        observed = {"null_count": null_count}
    elif contract.rule == "allowed_values":
        invalid = sorted({str(value) for value in values if str(value) not in contract.values})
        ok = not invalid
        observed = {"invalid_values": invalid}
    else:
        return VerificationCheck(id=contract.id, status="not_executed",
                                 detail="unsupported local rule", **base)
    return VerificationCheck(id=contract.id, status="passed" if ok else "violation",
                             detail="local contract satisfied" if ok else "local contract violated",
                             expected={"rule": contract.rule, "column": contract.column},
                             observed=observed, **base)


def paid_revenue_oracle(sources: dict[str, list[dict[str, Any]]],
                        relation: RevenueRelation) -> list[dict[str, Any]]:
    """Compute the requirement directly from source rows, without SQL or IR operations."""
    orders = {
        row[relation.order_key]: row[relation.customer_column]
        for row in sources[relation.orders_source]
        if row[relation.status_column] == relation.paid_status
    }
    totals: defaultdict[int, Decimal] = defaultdict(lambda: Decimal("0"))
    for item in sources[relation.items_source]:
        customer_id = orders.get(item[relation.order_key])
        if customer_id is not None:
            totals[customer_id] += (item[relation.quantity_column]
                                    * item[relation.unit_price_column])
    return [{relation.result_customer_column: customer,
             relation.result_revenue_column: amount}
            for customer, amount in sorted(totals.items())]


def cross_stage_check(
    contract: CrossStageContract,
    sources: dict[str, list[dict[str, Any]]],
    result: list[dict[str, Any]],
    pipeline: Pipeline,
) -> VerificationCheck:
    base = dict(kind="cross_stage_contract", contract_id=contract.id,
                task_ids=contract.related_nodes,
                requirement_ids=contract.requirement_ids)
    if not contract.provenance.confirmed:
        return VerificationCheck(id=contract.id, status="not_executed",
                                 detail="contract not confirmed", **base)
    if contract.rule != "paid_revenue" or contract.target != pipeline.result:
        return VerificationCheck(id=contract.id, status="not_executed",
                                 detail="unsupported cross-stage contract", **base)
    try:
        relation = contract.relation
        expected = paid_revenue_oracle(sources, relation)
        actual = sorted(result, key=lambda row: row[relation.result_customer_column])
    except (KeyError, TypeError, ValueError) as error:
        return VerificationCheck(id=contract.id, status="infrastructure_error",
                                 detail=f"cannot evaluate: {error}", **base)
    try:
        matches = (len(actual) == len(expected)
                   and all(set(left) == set(right)
                           and left[relation.result_customer_column] == right[relation.result_customer_column]
                           and abs(left[relation.result_revenue_column]
                                   - right[relation.result_revenue_column]) <= contract.tolerance
                           for left, right in zip(actual, expected)))
    except (KeyError, TypeError, ArithmeticError):
        matches = False
    if matches:
        return VerificationCheck(id=contract.id, status="passed",
                                 detail="result matches independent paid-order calculation",
                                 expected=expected, observed=actual, **base)
    return VerificationCheck(id=contract.id, status="violation",
                             detail="result differs from independent paid-order calculation",
                             expected=expected, observed=actual, **base)
