"""Typed API models for Airflow export lifecycle."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AirflowState(StrEnum):
    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    TESTED = "TESTED"
    APPROVED = "APPROVED"
    DEPLOYED = "DEPLOYED"


class AirflowEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: AirflowState
    event: str = Field(min_length=1, max_length=80)
    detail: str = Field(default="", max_length=1000)
    occurred_at: datetime


class AirflowTaskStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str
    state: str
    try_number: int | None = None


class AirflowTestSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dag_run_id: str
    state: str
    verification_status: str | None = None
    clickhouse_status: str | None = None
    output_rows: int | None = None
    checks_passed: int | None = None
    tasks: list[AirflowTaskStatus] = Field(default_factory=list)
    error: str | None = None
    updated_at: datetime


class AirflowExportRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    project_id: str
    pipeline_id: str
    version: int
    dag_id: str
    state: AirflowState
    schedule: str | None
    specification: dict[str, Any]
    dag_source: str
    source_connection_ids: dict[str, str]
    sink_data_connection_id: str | None = None
    sink_connection_id: str
    validation_status: str
    validation_error: str | None = None
    test: AirflowTestSummary | None = None
    test_status: str = "not_started"
    approval_confirmed: bool = False
    deployed_path: str | None = None
    history: list[AirflowEvent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
