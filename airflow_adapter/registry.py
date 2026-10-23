"""Persistent, versioned registry for exported Airflow DAGs."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .models import AirflowEvent, AirflowExportRecord, AirflowState, AirflowTestSummary


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class AirflowRegistry:
    def __init__(self, database: Path):
        self.database = database
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS airflow_dag_versions (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, pipeline_id TEXT NOT NULL,
                    version INTEGER NOT NULL, dag_id TEXT NOT NULL UNIQUE,
                    schedule TEXT, specification_json TEXT NOT NULL, source_code TEXT NOT NULL,
                    source_connection_ids_json TEXT NOT NULL, sink_connection_id TEXT NOT NULL,
                    sink_data_connection_id TEXT,
                    state TEXT NOT NULL, validation_status TEXT NOT NULL,
                    validation_error TEXT, test_run_id TEXT, test_status TEXT,
                    test_summary_json TEXT, approval_confirmed INTEGER NOT NULL DEFAULT 0,
                    deployed_path TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(project_id, pipeline_id, version)
                );
                CREATE TABLE IF NOT EXISTS airflow_dag_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, export_id TEXT NOT NULL,
                    state TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    FOREIGN KEY(export_id) REFERENCES airflow_dag_versions(id)
                );
            """)
            columns = {row["name"] for row in con.execute("PRAGMA table_info(airflow_dag_versions)")}
            if "sink_data_connection_id" not in columns:
                con.execute("ALTER TABLE airflow_dag_versions ADD COLUMN sink_data_connection_id TEXT")

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.database, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def next_version(self, project_id: str, pipeline_id: str) -> int:
        with self.connection() as con:
            row = con.execute("SELECT COALESCE(MAX(version), 0) + 1 AS version "
                              "FROM airflow_dag_versions WHERE project_id=? AND pipeline_id=?",
                              (project_id, pipeline_id)).fetchone()
        return int(row["version"])

    def create(self, *, export_id: str, project_id: str, pipeline_id: str, version: int,
               dag_id: str, schedule: str | None, specification: dict[str, Any],
               source_code: str, source_connection_ids: dict[str, str],
               sink_connection_id: str, sink_data_connection_id: str | None = None) -> AirflowExportRecord:
        now = _now()
        with self.connection() as con:
            con.execute("""INSERT INTO airflow_dag_versions
                (id, project_id, pipeline_id, version, dag_id, schedule, specification_json,
                 source_code, source_connection_ids_json, sink_connection_id, sink_data_connection_id, state,
                 validation_status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (export_id, project_id, pipeline_id, version, dag_id, schedule,
                         json.dumps(specification, ensure_ascii=False), source_code,
                         json.dumps(source_connection_ids, sort_keys=True), sink_connection_id,
                         sink_data_connection_id,
                         AirflowState.DRAFT.value, "not_started", now, now))
            self._event(con, export_id, AirflowState.DRAFT, "dag_generated", "Generated from verified PipelineSpec")
        return self.get(export_id)

    @staticmethod
    def _event(con, export_id: str, state: AirflowState, event: str, detail: str) -> None:
        con.execute("INSERT INTO airflow_dag_events (export_id, state, event, detail, occurred_at) "
                    "VALUES (?, ?, ?, ?, ?)", (export_id, state.value, event, detail[:1000], _now()))

    def get(self, export_id: str) -> AirflowExportRecord | None:
        with self.connection() as con:
            row = con.execute("SELECT * FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                return None
            events = con.execute("SELECT state, event, detail, occurred_at FROM airflow_dag_events "
                                 "WHERE export_id=? ORDER BY id", (export_id,)).fetchall()
        return self._record(dict(row), [dict(item) for item in events])

    def list(self, project_id: str) -> list[AirflowExportRecord]:
        with self.connection() as con:
            rows = con.execute("SELECT id FROM airflow_dag_versions WHERE project_id=? "
                               "ORDER BY created_at DESC", (project_id,)).fetchall()
        return [self.get(row["id"]) for row in rows]

    @staticmethod
    def _record(row: dict, events: list[dict]) -> AirflowExportRecord:
        return AirflowExportRecord(
            id=row["id"], project_id=row["project_id"], pipeline_id=row["pipeline_id"],
            version=row["version"], dag_id=row["dag_id"], state=row["state"],
            schedule=row["schedule"], specification=json.loads(row["specification_json"]),
            dag_source=row["source_code"],
            source_connection_ids=json.loads(row["source_connection_ids_json"]),
            sink_connection_id=row["sink_connection_id"],
            sink_data_connection_id=row["sink_data_connection_id"],
            validation_status=row["validation_status"], validation_error=row["validation_error"],
            test=AirflowTestSummary.model_validate_json(row["test_summary_json"])
            if row["test_summary_json"] else None,
            test_status=row["test_status"] or "not_started",
            approval_confirmed=bool(row["approval_confirmed"]), deployed_path=row["deployed_path"],
            history=[AirflowEvent.model_validate(item) for item in events],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def start_validation(self, export_id: str) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            if row["state"] != AirflowState.DRAFT.value:
                raise ValueError("Only a draft DAG can be validated")
            con.execute("UPDATE airflow_dag_versions SET validation_status='queued', validation_error=NULL, updated_at=? WHERE id=?",
                        (_now(), export_id))
            self._event(con, export_id, AirflowState.DRAFT, "validation_queued", "Waiting for isolated Airflow import")

    def finish_validation(self, export_id: str, *, success: bool, detail: str) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            if row["state"] != AirflowState.DRAFT.value:
                return
            status = "passed" if success else "failed"
            state = AirflowState.VALIDATED if success else AirflowState.DRAFT
            con.execute("UPDATE airflow_dag_versions SET state=?, validation_status=?, validation_error=?, updated_at=? WHERE id=?",
                        (state.value, status, None if success else detail[:1000], _now(), export_id))
            self._event(con, export_id, state, "airflow_import_passed" if success else "airflow_import_failed", detail)

    def start_test(self, export_id: str, run_id: str) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            if row["state"] != AirflowState.VALIDATED.value:
                raise ValueError("Only an Airflow-imported DAG can be tested")
            initial = AirflowTestSummary(dag_run_id=run_id, state="queued", updated_at=datetime.now(timezone.utc))
            con.execute("UPDATE airflow_dag_versions SET test_run_id=?, test_status='queued', "
                        "test_summary_json=?, updated_at=? WHERE id=?",
                        (run_id, initial.model_dump_json(), _now(), export_id))
            self._event(con, export_id, AirflowState.VALIDATED, "test_queued", f"Airflow run {run_id}")

    def update_test(self, export_id: str, summary: AirflowTestSummary) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            state = AirflowState(row["state"])
            completed = summary.state.lower() in {"success", "failed", "canceled", "cancelled"}
            verified = (summary.state.lower() == "success"
                        and summary.verification_status == "passed"
                        and summary.clickhouse_status == "verified")
            next_state = AirflowState.TESTED if verified else state
            test_status = "passed" if verified else "failed" if completed else summary.state.lower()
            con.execute("UPDATE airflow_dag_versions SET state=?, test_status=?, test_summary_json=?, updated_at=? WHERE id=?",
                        (next_state.value, test_status, summary.model_dump_json(), _now(), export_id))
            if verified and state != AirflowState.TESTED:
                self._event(con, export_id, next_state, "airflow_test_passed",
                            "DAG run, deterministic contracts and ClickHouse read-back passed")
            elif completed and not verified:
                self._event(con, export_id, state, "airflow_test_failed", summary.error or "DAG test did not verify the target")

    def approve(self, export_id: str) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state FROM airflow_dag_versions WHERE id=?", (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            if row["state"] != AirflowState.TESTED.value:
                raise ValueError("Only a successfully tested DAG can be approved")
            con.execute("UPDATE airflow_dag_versions SET state=?, approval_confirmed=1, updated_at=? WHERE id=?",
                        (AirflowState.APPROVED.value, _now(), export_id))
            self._event(con, export_id, AirflowState.APPROVED, "user_approved", "Explicit user confirmation received")

    def deploy(self, export_id: str, deployed_path: str) -> None:
        with self.connection() as con:
            row = con.execute("SELECT state, approval_confirmed, test_status FROM airflow_dag_versions WHERE id=?",
                              (export_id,)).fetchone()
            if row is None:
                raise KeyError(export_id)
            if (row["state"] != AirflowState.APPROVED.value or not row["approval_confirmed"]
                    or row["test_status"] != "passed"):
                raise ValueError("DAG deployment requires successful tests and explicit approval")
            con.execute("UPDATE airflow_dag_versions SET state=?, deployed_path=?, updated_at=? WHERE id=?",
                        (AirflowState.DEPLOYED.value, deployed_path, _now(), export_id))
            self._event(con, export_id, AirflowState.DEPLOYED, "dag_deployed", "Approved DAG copied to deployment directory")
