"""Predeclared B0-B3 views over the same deterministic execution evidence."""

from __future__ import annotations

from backend.verification import VerificationCheck, VerificationReport


METHODS = ("B0", "B1", "B2", "B3")

BASE_KINDS = {"static", "execution", "input_schema", "output_schema"}
LOCAL_KINDS = BASE_KINDS | {"local_contract", "grain"}


def selected_checks(method: str, report: VerificationReport,
                    operation_checks: list[VerificationCheck]) -> list[VerificationCheck]:
    if method == "B0":
        kinds = BASE_KINDS
    elif method in {"B1", "B2", "B3"}:
        kinds = LOCAL_KINDS
        if method == "B3":
            kinds = kinds | {"cross_stage_contract", "cross_stage_diagnostic"}
    else:
        raise ValueError(f"unknown method: {method}")
    selected = [check for check in report.checks if check.kind in kinds]
    if method == "B2":
        selected += operation_checks
    return selected


def prediction(checks: list[VerificationCheck]) -> str:
    if any(check.status == "violation" for check in checks):
        return "fault"
    if not checks or any(check.status in {"not_applicable", "not_executed", "infrastructure_error"}
                         for check in checks):
        return "unresolved"
    return "clean"
