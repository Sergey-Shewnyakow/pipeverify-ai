"""Small SQLite registry for projects, uploaded sources and run history."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from backend.models import Source
from .agent_traces import AgentTraceWriter
from .connectors import decrypt_config, encrypt_config


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "projects").mkdir(exist_ok=True)
        self.db = self.root / "pipeverify.sqlite3"
        self._last_recovery = 0.0
        with self.connection() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sources (
                    id TEXT NOT NULL, project_id TEXT NOT NULL, file TEXT NOT NULL,
                    source_json TEXT NOT NULL, row_count INTEGER NOT NULL,
                    is_demo INTEGER NOT NULL, created_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, id), UNIQUE (project_id, file),
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    task_text TEXT NOT NULL, source_ids_json TEXT NOT NULL,
                    mode TEXT NOT NULL, demo_fault TEXT,
                    max_repair_attempts INTEGER NOT NULL,
                    defer_verification INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL, phase TEXT NOT NULL,
                    trace_json TEXT NOT NULL, result_json TEXT, error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                );
                CREATE INDEX IF NOT EXISTS runs_project_date ON runs(project_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS run_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL, agent TEXT NOT NULL, event TEXT NOT NULL,
                    detail TEXT NOT NULL, model TEXT, duration_ms REAL,
                    input_tokens INTEGER, output_tokens INTEGER, cost_usd TEXT,
                    error_code TEXT, occurred_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                CREATE INDEX IF NOT EXISTS run_activity_order ON run_activity(run_id, id);
                CREATE TABLE IF NOT EXISTS data_connections (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
                    kind TEXT NOT NULL, public_json TEXT NOT NULL, encrypted_config TEXT NOT NULL,
                    created_at TEXT NOT NULL, UNIQUE(project_id, name),
                    FOREIGN KEY(project_id) REFERENCES projects(id)
                );
            """)
            columns = {row[1] for row in con.execute("PRAGMA table_info(runs)")}
            if "defer_verification" not in columns:
                con.execute("ALTER TABLE runs ADD COLUMN defer_verification INTEGER NOT NULL DEFAULT 0")
        self.recover_stale_runs()

    def recover_stale_runs(self) -> None:
        """Expire only jobs whose worker stopped refreshing its lease."""
        now = datetime.now(timezone.utc)
        running_cutoff = (now - timedelta(seconds=90)).isoformat()
        queued_cutoff = (now - timedelta(minutes=10)).isoformat()
        with self.connection() as con:
            rows = con.execute("""SELECT id FROM runs WHERE
                (status='running' AND updated_at<?) OR
                (status IN ('queued', 'cancel_requested') AND updated_at<?)""",
                (running_cutoff, queued_cutoff)).fetchall()
            for row in rows:
                con.execute("""UPDATE runs SET status='failed', phase='interrupted',
                    error='Worker stopped before completing this run', updated_at=?
                    WHERE id=?""", (_now(), row["id"]))
                con.execute("""INSERT INTO run_activity
                    (run_id, agent, event, detail, occurred_at)
                    VALUES (?, 'orchestrator', 'operation_interrupted',
                            'Worker heartbeat expired', ?)""", (row["id"], _now()))
        self._last_recovery = time.monotonic()

    def touch_run(self, run_id: str) -> None:
        with self.connection() as con:
            con.execute("UPDATE runs SET updated_at=? WHERE id=? AND status='running'",
                        (_now(), run_id))

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def project_dir(self, project_id: str) -> Path:
        return self.root / "projects" / project_id

    def create_project(self, name: str) -> dict:
        item = {"id": uuid4().hex, "name": name, "created_at": _now()}
        with self.connection() as con:
            con.execute("INSERT INTO projects VALUES (:id, :name, :created_at)", item)
        self.project_dir(item["id"]).mkdir(exist_ok=True)
        return item

    def list_projects(self) -> list[dict]:
        with self.connection() as con:
            rows = con.execute("""
                SELECT p.*, (SELECT COUNT(*) FROM sources s WHERE s.project_id=p.id) AS source_count,
                    (SELECT COUNT(*) FROM runs r WHERE r.project_id=p.id) AS run_count
                FROM projects p ORDER BY p.created_at DESC
            """).fetchall()
            return [dict(row) for row in rows]

    def get_project(self, project_id: str) -> dict | None:
        with self.connection() as con:
            row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            return dict(row) if row else None

    def create_data_connection(self, project_id: str, name: str, kind: str,
                               config: dict) -> dict:
        connection_id = f"db_{uuid4().hex}"
        public = {key: value for key, value in config.items() if key != "password"}
        public["has_password"] = bool(config.get("password"))
        item = {"id": connection_id, "project_id": project_id, "name": name,
                "kind": kind, "public_json": json.dumps(public),
                "encrypted_config": encrypt_config(config, connection_id),
                "created_at": _now()}
        with self.connection() as con:
            con.execute("""INSERT INTO data_connections
                (id, project_id, name, kind, public_json, encrypted_config, created_at)
                VALUES (:id, :project_id, :name, :kind, :public_json, :encrypted_config, :created_at)
            """, item)
        return {key: item[key] for key in ("id", "project_id", "name", "kind", "public_json", "created_at")}

    def get_data_connection(self, project_id: str, connection_id: str) -> dict | None:
        with self.connection() as con:
            row = con.execute("SELECT * FROM data_connections WHERE project_id=? AND id=?",
                              (project_id, connection_id)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["config"] = decrypt_config(item["encrypted_config"], connection_id)
        return item

    def list_data_connections(self, project_id: str) -> list[dict]:
        with self.connection() as con:
            rows = con.execute("SELECT id, project_id, name, kind, public_json, created_at "
                               "FROM data_connections WHERE project_id=? ORDER BY created_at, id",
                               (project_id,)).fetchall()
        return [dict(row) for row in rows]

    def add_source(self, project_id: str, source: Source,
                   row_count: int, is_demo: bool) -> dict:
        item = {
            "id": source.id, "project_id": project_id, "file": source.file,
            "source_json": source.model_dump_json(), "row_count": row_count,
            "is_demo": int(is_demo), "created_at": _now(),
        }
        with self.connection() as con:
            con.execute("""INSERT INTO sources
                (id, project_id, file, source_json, row_count, is_demo, created_at)
                VALUES (:id, :project_id, :file, :source_json, :row_count, :is_demo, :created_at)
            """, item)
        return self._source_public(item)

    @staticmethod
    def _source_public(item: dict) -> dict:
        return {
            "id": item["id"], "project_id": item["project_id"],
            "file": item["file"], "row_count": item["row_count"],
            "is_demo": bool(item["is_demo"]), "created_at": item["created_at"],
            "source": json.loads(item["source_json"]),
        }

    def list_sources(self, project_id: str) -> list[dict]:
        with self.connection() as con:
            rows = con.execute("SELECT * FROM sources WHERE project_id=? ORDER BY created_at, id",
                               (project_id,)).fetchall()
            return [self._source_public(dict(row)) for row in rows]

    def get_source(self, project_id: str, source_id: str) -> dict | None:
        with self.connection() as con:
            row = con.execute("SELECT * FROM sources WHERE project_id=? AND id=?",
                              (project_id, source_id)).fetchone()
            return self._source_public(dict(row)) if row else None

    def create_run(self, project_id: str, task_text: str, source_ids: list[str],
                   mode: str, demo_fault: str | None, max_repair_attempts: int,
                   defer_verification: bool = False) -> dict:
        now = _now()
        item = {
            "id": f"run_{uuid4().hex}", "project_id": project_id, "task_text": task_text,
            "source_ids_json": json.dumps(source_ids), "mode": mode,
            "demo_fault": demo_fault, "max_repair_attempts": max_repair_attempts,
            "defer_verification": int(defer_verification),
            "status": "queued", "phase": "analyst", "trace_json": "[]",
            "result_json": None, "error": None, "created_at": now, "updated_at": now,
        }
        with self.connection() as con:
            con.execute("""INSERT INTO runs
                (id, project_id, task_text, source_ids_json, mode, demo_fault,
                 max_repair_attempts, defer_verification, status, phase, trace_json, result_json,
                 error, created_at, updated_at)
                VALUES (:id, :project_id, :task_text, :source_ids_json, :mode,
                        :demo_fault, :max_repair_attempts, :defer_verification, :status, :phase,
                        :trace_json, :result_json, :error, :created_at, :updated_at)
            """, item)
        return item

    def get_run(self, run_id: str) -> dict | None:
        if time.monotonic() - self._last_recovery > 30:
            self.recover_stale_runs()
        with self.connection() as con:
            row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            return dict(row) if row else None

    def append_activity(self, run_id: str, agent: str, event: str, detail: str = "",
                        *, model: str | None = None, duration_ms: float | None = None,
                        input_tokens: int | None = None, output_tokens: int | None = None,
                        cost_usd: str | None = None, error_code: str | None = None,
                        occurred_at: str | None = None) -> dict:
        item = {
            "run_id": run_id, "agent": agent, "event": event,
            "detail": detail[:500], "model": model, "duration_ms": duration_ms,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "cost_usd": cost_usd, "error_code": error_code,
            "occurred_at": occurred_at or _now(),
        }
        with self.connection() as con:
            cursor = con.execute("""INSERT INTO run_activity
                (run_id, agent, event, detail, model, duration_ms, input_tokens,
                 output_tokens, cost_usd, error_code, occurred_at)
                VALUES (:run_id, :agent, :event, :detail, :model, :duration_ms,
                        :input_tokens, :output_tokens, :cost_usd, :error_code,
                        :occurred_at)""", item)
            item["id"] = cursor.lastrowid
        AgentTraceWriter(self.root, run_id).event(item)
        return item

    def list_activity(self, run_id: str) -> list[dict]:
        with self.connection() as con:
            rows = con.execute("SELECT * FROM run_activity WHERE run_id=? ORDER BY id",
                               (run_id,)).fetchall()
            return [dict(row) for row in rows]

    def list_runs(self, project_id: str | None = None, limit: int = 30) -> list[dict]:
        with self.connection() as con:
            if project_id:
                rows = con.execute("""SELECT r.*, p.name AS project_name FROM runs r
                    JOIN projects p ON p.id=r.project_id WHERE r.project_id=?
                    ORDER BY r.created_at DESC LIMIT ?""", (project_id, limit)).fetchall()
            else:
                rows = con.execute("""SELECT r.*, p.name AS project_name FROM runs r
                    JOIN projects p ON p.id=r.project_id ORDER BY r.created_at DESC LIMIT ?""",
                                   (limit,)).fetchall()
            return [dict(row) for row in rows]

    def update_run(self, run_id: str, *, status: str | None = None,
                   phase: str | None = None, trace_json: str | None = None,
                   result_json: str | None = None, error: str | None = None,
                   task_text: str | None = None, unless_cancelled: bool = False) -> None:
        values = {"updated_at": _now()}
        for key, value in {"status": status, "phase": phase, "trace_json": trace_json,
                           "result_json": result_json, "error": error}.items():
            if value is not None:
                values[key] = value
        if task_text is not None:
            values["task_text"] = task_text
        assignments = ", ".join(f"{key}=:{key}" for key in values)
        values["run_id"] = run_id
        with self.connection() as con:
            guard = " AND status!='cancelled'" if unless_cancelled else ""
            con.execute(f"UPDATE runs SET {assignments} WHERE id=:run_id{guard}", values)
